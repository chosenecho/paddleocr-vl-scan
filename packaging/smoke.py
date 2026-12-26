"""Black-box CLI smoke test with disposable state and a loopback-only gateway."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Thread

import pymupdf

IDENTITY = dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="test")


class Gateway(BaseHTTPRequestHandler):
    def reply(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        assert self.path in ("/health", "/ready")
        self.reply(dict(modelIdentity=IDENTITY, gpu_workers=1, status="ok", vlm_ok=True))

    def do_POST(self):
        assert self.path == "/layout-parsing"
        json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests += 1
        page = dict(pageIndex=0, markdown=dict(text="M8 synthetic 公式 xyz", images={}))
        self.reply(dict(result=dict(modelIdentity=IDENTITY, pageCount=1, layoutParsingResults=[page])))


def smoke(command, root, server):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "HOME", "USERPROFILE")
           if k in os.environ}
    env.update(TMP=str(root), TEMP=str(root), TMPDIR=str(root), SCAN_CONFIG_DIR=str(root / "state"),
               PYTHONUTF8="1", NO_PROXY="*")

    def call(*args):
        result = subprocess.run([*command, *args], cwd=root, env=env, capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError((args, result.returncode, result.stdout[-800:], result.stderr[-1000:]))
        return result.stdout

    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((70, 70), "Test CLI packaging")
        pdf.save(root / "sample.pdf")
    call("precheck", "sample.pdf", "--workers", "2")
    assert (root / "scan_state.db").is_file()
    call("run", "sample.pdf", "--base-url", f"http://127.0.0.1:{server.server_port}", "-o", "book")
    assert "M8 synthetic 公式" in (root / "book/document.md").read_text(encoding="utf8")
    call("resume")
    assert json.loads(call("status"))["skipped"] == 1 and server.requests == 1
    call("review")
    call("export", "--format", "jsonl", "-o", "rag")
    assert (root / "rag/rag/pages.jsonl").is_file()
    print("PASS: precheck, scan, resume, status, review, export, one OCR request")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target")
    parser.add_argument("--engine", choices=["docker", "podman"])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        server.requests = 0
        root = Path(temp).resolve()
        if args.engine:
            cmd = [args.engine, "run", "--rm", "--network=host", "--user", f"{os.getuid()}:{os.getgid()}",
                   "-v", f"{root}:/work", "-e", "SCAN_CONFIG_DIR=/work/state", args.target]
            if args.engine == "podman":
                cmd.insert(2, "--userns=keep-id")
        else:
            cmd = [str(Path(args.target).resolve())]
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            smoke(cmd, root, server)
        finally:
            server.shutdown()
