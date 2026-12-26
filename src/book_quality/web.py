"""Same-origin local UI. No remote bind option and no filesystem routes."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import secrets
import sqlite3
import webbrowser

from contextlib import contextmanager
import os
from pathlib import Path
from book_quality.web_tasks import Workspace, home


@contextmanager
def writer_lock(root: Path):
    """The OS releases this lock on process death. Never unlink the locked inode."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".scan.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                f"Cannot acquire scan writer lock for {root}: {exc}"
            ) from exc
        yield


class Server(ThreadingHTTPServer):
    def __init__(self, port=0):
        self.workspace = Workspace()
        self.token = secrets.token_hex(32)
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.workspace.start_remote()

    def server_close(self):
        if self.workspace.remote:
            self.workspace.remote.close()
        super().server_close()

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(15)
        return sock, address


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200, mime="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src data:; frame-ancestors 'none'; "
            "object-src 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.reply({}, 403)
        static = {
            "/": ("index.html", "text/html"),
            "/app.js": ("app.js", "text/javascript"),
            "/style.css": ("style.css", "text/css"),
        }
        if self.path not in static:
            return self.reply({}, 404)
        name, mime = static[self.path]
        payload = files("book_quality").joinpath("ui", name).read_bytes()
        if self.path == "/":
            payload = payload.replace(b"__TOKEN__", self.server.token.encode())
        self.reply(payload, mime=mime)

    def do_POST(self):
        if (
            self.path != "/api"
            or self.headers.get("Host") != self.server.host
            or self.headers.get("Origin") != self.server.origin
            or self.headers.get("X-Scan-Token") != self.server.token
            or self.headers.get_content_type() != "application/json"
        ):
            return self.reply({}, 403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 1024 * 1024:
                return self.reply({}, 413)
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("请求格式错误")
            result = self.server.workspace.action(data)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            RuntimeError,
            sqlite3.Error,
        ) as exc:
            return self.reply({"error": str(exc)}, 400)
        self.reply(result)


def serve(argv):
    parser = argparse.ArgumentParser(prog="scan web")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("Invalid port")
    with writer_lock(home() / "web"), Server(args.port) as server:
        print(f"Scan  {server.origin}   Ctrl+C 退出本地服务", flush=True)
        if not args.no_browser:
            webbrowser.open(server.origin)
        server.serve_forever()
    return 0
