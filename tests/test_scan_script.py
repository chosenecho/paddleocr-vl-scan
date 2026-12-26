"""Exercise the single-file client in a fresh interpreter with no site packages."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from zipfile import ZipFile


class SingleFile(unittest.TestCase):
    def run_scan(self, corrupt):
        pdf = b"%PDF-1.7\nlocal HTTP fixture"
        with BytesIO() as buf:
            with ZipFile(buf, "w") as z:
                z.writestr("document.md", "测试")
                z.writestr("pages.json", "[]")
                z.writestr("quality.md", "")
            archive = buf.getvalue()
        checksum = sha256(archive).hexdigest()
        key = secrets.token_hex(24)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "测试 文档.pdf"
            source.write_bytes(pdf)
            dest = source.with_suffix(".ocr.zip")

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    calls.append((self.command, self.path))
                    if self.headers.get("Authorization") != "Bearer " + key:
                        return self.send_error(401)
                    status = 200
                    if self.command == "POST" and self.path == "/tasks":
                        if (
                            self.headers.get("Content-Type") != "application/pdf"
                            or not self.headers.get("Idempotency-Key")
                            or self.rfile.read(int(self.headers["Content-Length"]))
                            != pdf
                        ):
                            return self.send_error(400)
                        status = 202
                        body = {"id": "local"}
                    elif self.path == "/tasks/local":
                        body = dict(
                            id="local",
                            state="ready",
                            done=1,
                            pages=1,
                            size=len(archive),
                            checksum=checksum,
                            expires=None,
                            error=None,
                            failedPage=None,
                            reviewPages=0,
                        )
                    elif self.path == "/tasks/local/result":
                        body = b"X" + archive[1:] if corrupt else archive
                    elif self.path == "/tasks/local/ack?checksum=" + checksum:
                        if not dest.exists() or dest.read_bytes() != archive:
                            return self.send_error(409)
                        body = {"ok": True}
                    else:
                        return self.send_error(404)
                    self.send_response(status)
                    self.send_header(
                        "Content-Type",
                        "application/zip"
                        if isinstance(body, bytes)
                        else "application/json",
                    )
                    self.end_headers()
                    self.wfile.write(
                        body if isinstance(body, bytes) else json.dumps(body).encode()
                    )

                do_POST = do_GET

            with HTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
                thread.start()
                try:
                    script = Path(__file__).resolve().parents[1] / "scan.py"
                    result = subprocess.run(
                        [sys.executable, "-IS", "-X", "utf8", script, source],
                        env=dict(
                            os.environ,
                            OCR_URL=f"http://127.0.0.1:{server.server_port}",
                            OCR_TOKEN=key,
                        ),
                        cwd=tmp,
                        capture_output=True,
                        timeout=15,
                    )
                finally:
                    server.shutdown()
                    thread.join()
            self.assertNotIn(key.encode(), result.stdout + result.stderr)
            expected = [
                ("POST", "/tasks"),
                ("GET", "/tasks/local"),
                ("GET", "/tasks/local/result"),
            ]
            if corrupt:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("校验失败", result.stderr.decode())
                self.assertFalse(dest.exists())
            else:
                self.assertEqual(result.returncode, 0)
                self.assertEqual(dest.read_bytes(), archive)
                expected.append(("POST", "/tasks/local/ack?checksum=" + checksum))
            self.assertEqual(calls, expected)

    def test_download_before_ack(self):
        self.run_scan(False)

    def test_corrupt_download_never_acknowledged(self):
        self.run_scan(True)
