"""Verify the staged Git tree in an isolated directory. Never deploy or publish."""

import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\..*)?|\.ssh|\.venv|ocr-data|output|dist|source_books|"
    r"id_(?:rsa|ed25519)|owners?\.json|workspace\.json|job\.json|config\.toml|server\.env)(?:/|$)"
    r"|\.(?:pdf|jpe?g|png|webp|tiff?|db|sqlite3?)(?:-(?:wal|shm|journal))?$"
    r"|\.(?:pem|pfx|p12|key|log|pyc|whl|exe|zip|tar|tgz|gz|onnx|safetensors|pt|pth|bin)$"
)
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|gh[pousr]_[a-zA-Z0-9]{30,}|"
    rb"github_pat_[a-zA-Z0-9_]{40,}|AKIA[A-Z0-9]{16}|"
    rb"(?i:\bBearer\s+[a-z0-9_.~+/=-]{20,}|"
    rb"\b(?:ocr_token|scan_book_token|api[_-]?key|password|secret)[\"']?\s*[:=]\s*[\"']?[a-z0-9_./+=-]{16,})"
)


def check_file(name, data):
    if PRIVATE.search(name) or b"\0" in data or SECRET.search(data):
        raise ValueError(f"Possible private file, binary or credential in {name!r}")


def check_docs(files):
    docs = {
        name: re.sub(
            r"(?ms)^(?:```|~~~).*?^(?:```|~~~)[ \t]*$",
            "",
            data.decode("utf-8-sig").replace("\r\n", "\n"),
        )
        for name, data in files.items()
        if name.endswith(".md")
    }
    anchors = {}
    for name, body in docs.items():
        ids = set()
        for title in re.findall(r"^#{1,6}\s+(.+)$", body, re.M):
            base = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
            slug, n = base, 0
            while slug in ids:
                n += 1
                slug = f"{base}-{n}"
            ids.add(slug)
        anchors[name] = ids
    for name, body in docs.items():
        for link in re.findall(r"\]\(([^)\s]+)\)", body):
            url = urlsplit(link)
            if url.scheme in {"http", "https", "mailto"}:
                continue
            path = (
                posixpath.normpath(
                    posixpath.join(posixpath.dirname(name), unquote(url.path))
                )
                if url.path
                else name
            )
            if path not in files and not any(f.startswith(path + "/") for f in files):
                raise ValueError(f"Broken link in {name}: {link}")
            if (
                url.fragment
                and path in docs
                and unquote(url.fragment) not in anchors[path]
            ):
                raise ValueError(f"Missing heading in {name}: {link}")
    print(f"Checked {len(files)} files and {len(docs)} documents", flush=True)


def snapshot(dest):
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    names = []
    for row in entries.rstrip(b"\0").split(b"\0"):
        meta, name = row.split(b"\t", 1)
        if meta.split()[0] not in {b"100644", b"100755"} or not meta.endswith(b" 0"):
            raise ValueError("Only regular files in a resolved Git index are supported")
        names.append(name.decode("utf8"))
    subprocess.run(
        ["git", "checkout-index", "--all", f"--prefix={dest.as_posix()}/"],
        cwd=ROOT,
        check=True,
    )
    files = {}
    for name in names:
        file = dest / name
        if file.stat().st_size > 5 * 1024**2:
            raise ValueError(f"Oversized source file: {name!r}")
        files[name] = file.read_bytes()
        check_file(name, files[name])
    check_docs(files)


def run(*cmd):
    print("+", *cmd, flush=True)
    subprocess.run(cmd, check=True)


def main():
    if sys.argv[1:] not in ([], ["--files-only"]):
        raise SystemExit("Usage: python tools/check.py [--files-only]")
    if subprocess.run(["git", "diff", "--quiet"], cwd=ROOT).returncode:
        raise SystemExit("Stage tracked edits before checking the Git index.")
    for name in list(os.environ):
        if name.startswith(("OCR_", "SCAN_", "PYTHON", "UV_PROJECT_")) or name in {
            "MODEL",
            "VIRTUAL_ENV",
        }:
            del os.environ[name]
    os.environ.update(
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
    )
    with tempfile.TemporaryDirectory(prefix="ocr-check-") as tmp:
        dest = Path(tmp).resolve()
        snapshot(dest)
        if sys.argv[1:]:
            return
        os.chdir(dest)
        try:
            verify(dest)
        finally:
            os.chdir(ROOT)


def verify(dest):
    py = dest / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    version = os.getenv("UV_PYTHON", "3.12.13")
    run("uv", "sync", "--locked", "--no-editable", "--python", version)
    run("node", "--check", "src/book_quality/ui/app.js")
    run("uv", "build", "--wheel")
    run(py, "packaging/bundle.py", "source")
    (wheel,) = Path("dist/release").glob("*.whl")
    run(
        "uv",
        "pip",
        "install",
        "--python",
        py,
        "--no-deps",
        "--reinstall-package",
        "scan",
        wheel,
    )
    run("uv", "pip", "check", "--python", py)
    run(py, "-m", "unittest", "discover", "-s", "tests", "-v")
    run(
        py,
        "packaging/smoke.py",
        py.with_name("scan.exe" if os.name == "nt" else "scan"),
    )


if __name__ == "__main__":
    main()
