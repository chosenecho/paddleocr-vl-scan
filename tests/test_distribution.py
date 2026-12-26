"""Test ZIP layouts with inert binaries, without a native build or a real release."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


class Packages(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "bundle", ROOT / "packaging/bundle.py"
        )
        self.builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.builder)
        # The packager rejects inputs outside the checkout, including symlinks.
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT))
        self.builder.DIST = Path(temp)
        self.builder.RELEASE = Path(temp) / "release"

    def test_platform_archives(self):
        b = self.builder
        for target in ("windows-x64", "windows-x64-portable", "linux-x64"):
            with self.subTest(target=target):
                folder = b.DIST / target
                if target.endswith("-portable"):
                    folder /= "scan"
                folder.mkdir(parents=True)
                binary = "scan" if target == "linux-x64" else "scan.exe"
                (folder / binary).write_bytes(b"fixture")
                notices = b.DIST / target.removesuffix("-portable") / "notices"
                notices.mkdir(exist_ok=True)
                (notices / "THIRD-PARTY.txt").write_text("fixture")
                b.bundle(target)
                with ZipFile(b.RELEASE / f"{b.PREFIX}-{target}.zip") as archive:
                    self.assertIn(binary, archive.namelist())
                    self.assertIn("docs/WHOLE_BOOK.md", archive.namelist())
                    self.assertEqual(
                        archive.read("scan.py"), (ROOT / "scan.py").read_bytes()
                    )

    def test_incomplete_wheel_rejected(self):
        b = self.builder
        with ZipFile(b.DIST / f"{b.PREFIX}-py3-none-any.whl", "w") as wheel:
            wheel.writestr("book_quality/__init__.py", b"")
        with self.assertRaisesRegex(ValueError, "Missing wheel members"):
            b.bundle("source")
