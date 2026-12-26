"""Regression checks for the local and CI source guard."""

import unittest

from tools.check import check_docs, check_file


class SourceGuard(unittest.TestCase):
    def test_private_inputs_and_redaction(self):
        for path in (
            "docs/book.PDF",
            "server/owners.json",
            ".env.dev",
            "a/remote.sqlite-wal",
            "model.safetensors",
            "a/result.ocr.zip",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                check_file(path, b"")
        secret = b"x" * 32
        for prefix in (b"OCR_TOKEN=", b"Bearer ", b"ghp_"):
            with self.assertRaises(ValueError) as error:
                check_file("example.py", prefix + secret)
            self.assertNotIn(secret.decode(), str(error.exception))

    def test_relative_links_and_fragments(self):
        files = {"docs/a.md": b"# Usage\n", "README.md": b"[link](docs/a.md#usage)"}
        check_docs(files)
        for ref in ("docs/missing.md", "docs/a.md#missing", "../outside.md"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                check_docs({**files, "README.md": f"[link]({ref})".encode()})
