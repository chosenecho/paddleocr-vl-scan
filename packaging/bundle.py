"""Assemble only approved build outputs and a source snapshot, then hash them."""
import argparse
import json
from hashlib import file_digest
from pathlib import Path
import posixpath
import re
import shutil
import tarfile
import tomllib
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
RELEASE = DIST / "release"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
PREFIX = f"scan-{VERSION}"
ZIP_FILES = (
    "LICENSE", "README.md", "scan.py", "docs/WHOLE_BOOK.md",
    "docs/DISTRIBUTION.md",
)
FORBIDDEN = re.compile(rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|gh[pousr]_[a-zA-Z0-9]{30,}|"
                       rb"github_pat_[a-zA-Z0-9_]{40,}|(?:[A-Za-z]:[\\/]Users[\\/]|/mnt/c/Users/|/home/)[^/\\\s]+[/\\]\\?\.(?:ssh|codex)")

def check(name, data):
    path = Path(name)
    if (path.is_absolute() or ".." in path.parts or path.name in (".env", "job.json", "config.toml", "id_rsa")
            or path.suffix.lower() in {".pdf", ".db", ".sqlite", ".sqlite3", ".key", ".onnx", ".pfx"}
            or (path.suffix == ".pem" and path.name != "cacert.pem") or FORBIDDEN.search(data)):
        raise ValueError(f"Unexpected release content in {name}")


def collect(folder, pattern):
    for file in sorted(folder.glob(pattern)):
        if file.is_symlink() or not file.resolve().is_relative_to(folder.resolve()):
            raise ValueError(f"Unexpected link: {file}")
        if file.is_file():
            yield file


def sources():
    for name in (*ZIP_FILES, "pyproject.toml", "uv.lock", "Dockerfile", ".python-version"):
        yield ROOT / name
    yield from collect(ROOT / "src/book_quality", "*.py")
    for name in ("index.html", "app.js", "style.css"):
        yield ROOT / "src/book_quality/ui" / name
    for name in ("entry.py", "freeze.py", "hook-pymupdf.py", "notices.py", "smoke.py", "bundle.py"):
        yield ROOT / "packaging" / name


def add(archive, file, name):
    if file.is_symlink() or not file.resolve().is_relative_to(ROOT):
        raise ValueError(f"Unexpected file: {file}")
    check(str(name), file.read_bytes())
    info = ZipInfo.from_file(file, Path(name).as_posix())
    info.create_system = 3
    info.external_attr = (0o100755 if str(name) == "scan" else 0o100644) << 16
    archive.writestr(info, file.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=1)


def bundle(target):
    RELEASE.mkdir(parents=True, exist_ok=True)
    path = RELEASE / f"{PREFIX}-{target}.zip"
    with ZipFile(path, "w", ZIP_DEFLATED, compresslevel=1) as archive:
        write_bundle(target, archive)
    with ZipFile(path) as archive:
        if len(set(archive.namelist())) != len(archive.namelist()) or archive.testzip():
            raise ValueError(f"Invalid or duplicate ZIP entry in {path.name}")
        check_zip_docs(archive)


def write_bundle(target, archive):
    folder = DIST / target
    if target == "source":
        for file in sources():
            add(archive, file, file.relative_to(ROOT))
        wheel = DIST / f"scan-{VERSION}-py3-none-any.whl"
        with ZipFile(wheel) as package:
            required = {f.relative_to(ROOT / "src").as_posix() for f in sources()
                        if f.is_relative_to(ROOT / "src")}
            if missing := required.difference(package.namelist()):
                raise ValueError(f"Missing wheel members: {sorted(missing)}")
            for name in package.namelist():
                if name in ("book_quality/", "book_quality/ui/"):
                    continue
                if not re.fullmatch(r"book_quality/[^/]+\.py|book_quality/ui/(index.html|app.js|style.css)|scan-[^/]+\.dist-info/.*", name):
                    raise ValueError(f"Unexpected wheel member {name}")
                check(name, package.read(name))
        shutil.copyfile(wheel, RELEASE / wheel.name)
        return
    if target == "windows-x64-portable":
        folder /= "scan"
        if not (folder / "scan.exe").is_file():
            raise FileNotFoundError("Missing portable executable")
        for file in collect(folder, "**/*"):
            add(archive, file, file.relative_to(folder))
    else:
        binary = "scan" if target == "linux-x64" else "scan.exe"
        add(archive, folder / binary, binary)
    notices = DIST / target.removesuffix("-portable") / "notices"
    if not (notices / "THIRD-PARTY.txt").is_file():
        raise ValueError("Missing license inventory")
    for file in collect(notices, "*.txt"):
        add(archive, file, Path("notices") / file.name)
    for name in ZIP_FILES:
        add(archive, ROOT / name, name)


def check_zip_docs(archive):
    """Keep the standalone entry point and local documentation usable offline."""
    names = set(archive.namelist())
    missing = set(ZIP_FILES) - names
    if missing:
        raise ValueError(f"{archive.filename}: missing {sorted(missing)}")
    for name in ZIP_FILES:
        if not name.endswith(".md"):
            continue
        text = archive.read(name).decode("utf-8")
        for link in re.findall(r"\]\(([^)]+)\)", text):
            path = link.partition("#")[0]
            if not path or re.match(r"^[\w+.-]+:", path):
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
            if target not in names:
                raise ValueError(f"{archive.filename}: broken link in {name}: {link}")


def checksum():
    expected = {f"{PREFIX}-{t}.zip" for t in TARGETS} | {f"scan-{VERSION}-py3-none-any.whl",
                                                          "scan-linux-x64.docker.tar"}
    if {p.name for p in RELEASE.iterdir()} - {"SHA256SUMS"} != expected:
        raise ValueError("Missing or unexpected artifacts in dist/release")
    lines = []
    for name in sorted(expected):
        path = RELEASE / name
        if name.endswith(".tar"):
            with tarfile.open(path) as tar:
                image, = json.load(tar.extractfile("manifest.json"))
                config = json.load(tar.extractfile(image["Config"]))["config"]
                if config["User"] != "10001:10001" or config["Entrypoint"] != ["/usr/local/bin/scan"]:
                    raise ValueError("Unexpected container runtime")
                required = {"usr/local/bin/scan", "usr/share/doc/scan/THIRD-PARTY.txt"}
                for layer in image["Layers"]:
                    with tarfile.open(fileobj=tar.extractfile(layer), mode="r|*") as contents:
                        for member in contents:
                            entry = member.name.removeprefix("./")
                            if not member.isfile():
                                continue
                            required.discard(entry)
                            if (entry.startswith(("work/", "state/", "root/.ssh/", "home/scan/.ssh/"))
                                    or entry.endswith((".pdf", ".sqlite3", ".key", ".onnx", "/id_rsa"))):
                                raise ValueError(f"Unexpected image payload: {entry}")
                            if entry.startswith(("usr/local/bin/", "usr/share/doc/scan/")):
                                check(entry, contents.extractfile(member).read())
                if required:
                    raise ValueError(f"Missing image files: {required}")
        else:
            with ZipFile(path) as archive:
                if path.suffix == ".zip":
                    check_zip_docs(archive)
                for member in archive.namelist():
                    check(member, archive.read(member))
        with path.open("rb") as f:
            lines.append(f"{file_digest(f, 'sha256').hexdigest()}  {name}\n")
    (RELEASE / "SHA256SUMS").write_text("".join(lines), encoding="ascii", newline="\n")


TARGETS = ("windows-x64", "windows-x64-portable", "linux-x64", "source")
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=(*TARGETS, "checksums"))
    action = parser.parse_args().target
    if action == "checksums":
        checksum()
    else:
        bundle(action)
