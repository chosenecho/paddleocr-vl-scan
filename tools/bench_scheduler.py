"""Loopback-only scheduler comparison. No PDF rendering or model inference."""
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import statistics
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_client import AutoDlOcrClient


@contextmanager
def fixture(delay):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(delay)
            page = dict(pageIndex=0, markdown=dict(text=request["file"]))
            model = dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="fixture")
            result = dict(layoutParsingResults=[page], modelIdentity=model, pageCount=1, elapsedSec=delay)
            body = json.dumps(dict(result=result)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.05))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def main():
    delays = [.005, .040]
    report = {"fixed": [], "adaptive": []}
    with ExitStack() as stack:
        urls = [stack.enter_context(fixture(t)) for t in delays]
        for i in range(3):
            for mode in (list(report) if i % 2 == 0 else list(reversed(report))):
                client = AutoDlOcrClient(base_urls=urls, adaptive=mode == "adaptive", timeout=5)
                client.session.trust_env = False
                start = time.perf_counter()
                for page in range(36):
                    data, _, _ = client._post_layout_parsing({"file": str(page)}, context="fixture")
                    if data["result"]["layoutParsingResults"][0]["markdown"]["text"] != str(page):
                        raise ValueError("Mismatched result")
                elapsed = time.perf_counter() - start
                client.session.close()
                report[mode].append(dict(seconds=elapsed, requests=[client.endpoint_stats[u]["pages"] for u in urls]))
    medians = {k: statistics.median(r["seconds"] for r in v) for k, v in report.items()}
    print(json.dumps(dict(delays=delays, rounds=report, medianSeconds=medians), indent=2))


if __name__ == "__main__":
    main()
