"""python scan.py "书名.pdf"  →  书名.ocr.zip（Python 3.11+）"""

import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit


def token():
    if os.getenv("OCR_TOKEN"):
        return os.environ["OCR_TOKEN"]
    if os.name == "nt" and not os.getenv("OCR_URL"):
        # 读取本机已登记的家庭算力机凭据，不把它发给自定义地址。
        import ctypes as c
        from ctypes import wintypes as w

        class Credential(c.Structure):
            _fields_ = [
                ("flags", w.DWORD), ("kind", w.DWORD), ("name", w.LPWSTR),
                ("comment", w.LPWSTR), ("stamp", w.FILETIME),
                ("size", w.DWORD), ("data", c.c_void_p),
            ]

        lib = c.WinDLL("advapi32")
        ptr = c.POINTER(Credential)()
        if lib.CredReadW("paddleocr/book-v1/pc-gpu", 1, 0, c.byref(ptr)):
            try:
                return c.string_at(ptr.contents.data, ptr.contents.size).decode()
            finally:
                lib.CredFree(ptr)
    raise ValueError("请先配置 OCR_TOKEN")


@contextmanager
def endpoint():
    if os.getenv("OCR_URL"):
        yield os.environ["OCR_URL"]
        return
    # 默认自动建立临时 SSH 转发，脚本退出时一并关闭。
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    forward = f"127.0.0.1:{port}:127.0.0.1:18960"
    with subprocess.Popen(["ssh", "-N", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                           "-o", "ExitOnForwardFailure=yes", "-L", forward, "pc-gpu"]) as ssh:
        try:
            for _ in range(60):
                if ssh.poll() is not None:
                    break
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        yield f"http://127.0.0.1:{port}"
                        return
                time.sleep(0.2)
            raise OSError("无法连接算力机 pc-gpu")
        finally:
            ssh.terminate()


def scan(pdf):
    pdf = Path(pdf)
    if not pdf.is_file() or pdf.suffix.lower() != ".pdf":
        raise ValueError(f"找不到 PDF 文件：{pdf}")
    dest = pdf.with_suffix(".ocr.zip")
    if dest.exists():
        raise FileExistsError(f"已有同名成果，请先移走：{dest}")
    auth = {"Authorization": "Bearer " + token()}
    with endpoint() as url:
        server = urlsplit(url)
        if server.scheme == "https":
            connection = http.client.HTTPSConnection
        elif server.scheme == "http" and server.hostname in ("127.0.0.1", "localhost", "::1"):
            connection = http.client.HTTPConnection
        else:
            raise ValueError("请使用 HTTPS 或本机 SSH 隧道")

        def request(method, path, body=None, headers=None, output=None):
            conn = connection(server.hostname, server.port, timeout=120)
            try:
                conn.request(method, server.path.rstrip("/") + path, body, auth | (headers or {}))
                with conn.getresponse() as response:
                    if response.status not in (200, 202):
                        raise RuntimeError(f"HTTP {response.status}：{response.read(512).decode(errors='replace')}")
                    if output is None:
                        return json.load(response)
                    shutil.copyfileobj(response, output)
            finally:
                conn.close()

        with pdf.open("rb") as f:
            task = request("POST", "/tasks", f, {
                "Content-Type": "application/pdf", "Content-Length": str(os.fstat(f.fileno()).st_size),
                "Idempotency-Key": uuid.uuid4().hex,
            })["id"]
        print("已提交", task, flush=True)
        path = "/tasks/" + task
        while True:
            row = request("GET", path)
            print(f"\r{row['state']}  {row['done']}/{row['pages']} 页   ", end="", flush=True)
            if row["state"] == "ready":
                break
            if row["state"] not in ("queued", "running"):
                raise RuntimeError(row.get("error") or row["state"])
            time.sleep(3)

        with tempfile.TemporaryDirectory(dir=pdf.parent) as folder:
            part = Path(folder) / "result.zip"
            with part.open("wb") as f:
                request("GET", path + "/result", output=f)
                f.flush()
                os.fsync(f.fileno())
            with part.open("rb") as f:
                checksum = hashlib.file_digest(f, "sha256").hexdigest()
            if part.stat().st_size != row["size"] or checksum != row["checksum"]:
                raise ValueError("下载校验失败，未确认领取")
            if os.name == "nt":
                part.rename(dest)
            else:
                os.link(part, dest)
        print("\n已保存", dest.resolve())
        request("POST", path + "/ack?checksum=" + checksum)
        return dest


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit('用法：python scan.py "书名.pdf"')
    try:
        scan(sys.argv[1])
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        sys.exit(f"\n{exc}")
