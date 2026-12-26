"""Build from a locked build environment on the target platform."""
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if platform.machine().lower() not in ("amd64", "x86_64") or sys.platform not in ("linux", "win32"):
    raise SystemExit("Expected Windows or Linux x64")
target = "windows-x64" if sys.platform == "win32" else "linux-x64"
portable = sys.argv[1:] in (["--portable"],["--m8"])
if portable and sys.platform != "win32":
    raise SystemExit("Portable directory mode is for Windows")
out = ROOT / "dist" / (target + "-portable" if portable else target)
if sys.argv[1:] == ["--m8"]:
    out = ROOT / "dist" / "m8" / (target + "-portable")
with tempfile.TemporaryDirectory() as tmp:
    cmd = [sys.executable, "-m", "PyInstaller", "--onedir" if portable else "--onefile", "--noupx", "--noconfirm",
           "--name", "scan", "--specpath", tmp, "--workpath", tmp, "--distpath", str(out),
           "--additional-hooks-dir", str(ROOT / "packaging"), "--paths", str(ROOT / "src"), "--log-level", "WARN"]
    for name in ("index.html", "app.js", "style.css"):
        cmd += ["--add-data", f"{ROOT / 'src/book_quality/ui' / name}:book_quality/ui"]
    for name in ("compose.yml", "remote.py", "vllm_config.yml"):
        cmd += ["--add-data", f"{ROOT / 'src/book_quality/deploy' / name}:book_quality/deploy"]
    for module in ("pymupdf.layout", "pymupdf4llm", "onnxruntime", "tkinter", "setuptools", "pytest", "hypothesis"):
        cmd += ["--exclude-module", module]
    subprocess.run(cmd + [str(ROOT / "packaging/entry.py")], cwd=tmp, check=True)
