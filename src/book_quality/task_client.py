"""Private book service transport. No credentials in URLs or child commands."""

import socket
import subprocess
import time
import threading
import os
import requests
from .task_auth import token


class RemoteError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"整书服务 HTTP {code}")


class Client:
    def __init__(self, mode="auto"):
        self.mode = mode
        self.proc = None
        self.http = requests.Session()
        self.http.trust_env = False
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            if self.proc:
                self.proc.terminate()
                self.proc.wait(timeout=5)
                self.proc = None
            self.http.close()

    def open(self):
        if self.proc and self.proc.poll() is None:
            return
        if not token():
            raise RuntimeError("未配置整书凭据")
        for host in {
            "auto": ["pc-gpu", "pc-gpu-away"],
            "lan": ["pc-gpu"],
            "away": ["pc-gpu-away"],
        }[self.mode]:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            self.url = f"http://127.0.0.1:{port}"
            self.proc = subprocess.Popen(
                [
                    "ssh",
                    "-N",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=5",
                    "-o",
                    "ServerAliveInterval=15",
                    "-o",
                    "ServerAliveCountMax=2",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-L",
                    f"127.0.0.1:{port}:127.0.0.1:18960",
                    host,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if os.name == "nt":
                from .tunnel_job import bind

                try:
                    bind(self.proc)
                except OSError:
                    self.close()
                    raise
            deadline = time.monotonic() + 9
            while self.proc.poll() is None and time.monotonic() < deadline:
                try:
                    if (
                        self.http.get(
                            self.url + "/health", timeout=2, allow_redirects=False
                        ).json()
                        == {"api": "ok"}
                        and self.proc.poll() is None
                    ):
                        self.host = host
                        return
                except (requests.RequestException, ValueError):
                    pass
                time.sleep(0.25)
            self.close()
        raise RuntimeError("SSH 未连接，等待重连")

    def call(self, path, method="GET", out=None, **kwargs):
        with self.lock:
            self.open()
            headers = kwargs.pop("headers", {})
            headers["Authorization"] = "Bearer " + token()
            try:
                with self.http.request(
                    method,
                    self.url + path,
                    headers=headers,
                    timeout=(8, 120),
                    allow_redirects=False,
                    stream=out is not None,
                    **kwargs,
                ) as res:
                    if res.status_code not in (200, 202):
                        raise RemoteError(res.status_code)
                    if out is None:
                        return res.json()
                    for chunk in res.iter_content(1024**2):
                        out.write(chunk)
            except requests.RequestException:
                self.close()
                raise RuntimeError("连接中断，等待重连") from None

    def upload(self, stream, key):
        return self.call(
            "/tasks",
            "POST",
            data=stream,
            headers={"Content-Type": "application/pdf", "Idempotency-Key": key},
        )["id"]
