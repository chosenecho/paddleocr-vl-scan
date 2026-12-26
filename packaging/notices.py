"""Inventory the actual frozen Python modules, licenses and native libraries."""
from importlib import metadata
from pathlib import Path
import platform
import shutil
import sys

from PyInstaller.archive.readers import CArchiveReader

root = Path(__file__).resolve().parents[1]
windows = sys.platform == "win32"
target = root / "dist" / ("windows-x64" if windows else "linux-x64")
if sys.argv[1:] == ["--m8"]:
    target = root / "dist" / "m8" / "windows-x64-portable" / "scan"
binary = target / ("scan.exe" if windows else "scan")
out = target / "notices"
out.mkdir(exist_ok=True)
archive = CArchiveReader(str(binary))
members = {name.replace(chr(92), "/") for name in archive.toc}
if (target / "_internal").is_dir():
    members.update(p.relative_to(target / "_internal").as_posix()
                   for p in (target / "_internal").rglob("*") if p.is_file())
modules = {name.split(".")[0] for name in archive.open_embedded_archive("PYZ.pyz").toc}
packages = {"certifi": "certifi", "charset_normalizer": "charset-normalizer", "idna": "idna",
            "numpy": "numpy", "psutil": "psutil", "pymupdf": "pymupdf", "requests": "requests",
            "urllib3": "urllib3", "yaml": "PyYAML"}
unknown = modules - sys.stdlib_module_names - packages.keys() - {"book_quality", "_sysconfigdata__x86_64-linux-gnu"}
if unknown:
    raise SystemExit(f"Review new frozen dependencies: {unknown}")
for resource in ("remote.py", "compose.yml", "vllm_config.yml"):
    if f"book_quality/deploy/{resource}" not in members:
        raise SystemExit(f"Missing deployment resource: {resource}")
if any(n.endswith((".onnx", ".db", ".pdf", ".sqlite3", ".key")) or "layout/" in n for n in members):
    raise SystemExit("Unexpected frozen payload")
(out / "files.txt").write_text("\n".join(sorted(members)) + "\n", encoding="utf8")
shutil.copyfile(root / "LICENSE", out / "scan-MIT.txt")
lines = ["Scan project sources: MIT. Third-party components retain their respective licenses.",
         "PyMuPDF / MuPDF: GNU AGPL v3 or commercial terms from Artifex.",
         "Review corresponding-source obligations before redistribution.",
         "https://artifex.com/licensing/", "https://github.com/chosenecho/paddleocr-vl-scan",
         "See files.txt for native libraries and bundled resources.", "",
         "Python " + platform.python_version()]
for name in sorted({v for k, v in packages.items() if k in modules} | {"pyinstaller"}):
    dist = metadata.distribution(name)
    rights = dist.metadata.get("License-Expression") or dist.metadata.get("License")
    licenses = [f for f in dist.files if ".dist-info/" in str(f)
                and any(k in str(f).lower() for k in ("license", "notice", "copying"))]
    if not licenses or not rights:
        raise SystemExit("Review license for " + name)
    lines.append(f"{name} {dist.version}  {rights.splitlines()[0]}")
    for i, file in enumerate(licenses):
        shutil.copyfile(dist.locate_file(file), out / f"{name}-{i}-{file.name}.txt")
if windows:
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", out / "python.txt")
    lines.append("Microsoft runtime DLLs: check redistribution rights for the selected Windows toolchain.")
else:
    for pkg in ("libpython3.12-stdlib", "libbz2-1.0", "libssl3t64", "libexpat1", "libffi8", "libgcc-s1",
                "liblzma5", "libreadline8t64", "libsqlite3-0", "libstdc++6", "libtinfo6", "zlib1g"):
        shutil.copyfile(Path("/usr/share/doc") / pkg / "copyright", out / f"{pkg}.txt")
    for name in ("Apache-2.0", "GPL-2", "GPL-3", "LGPL-2.1", "LGPL-3"):
        shutil.copyfile(Path("/usr/share/common-licenses") / name, out / f"{name}.txt")
(out / "THIRD-PARTY.txt").write_text("\n".join(lines) + "\n", encoding="utf8")
print("\n".join(lines))
