from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
import pymupdf
import requests

from book_quality.scheduling import BatchWindow, NodePool
from main import scan_metrics
from ocr_client import AutoDlOcrClient
from preupload import _render_range
from splitter import PYMUPDF_LOCK
from test_properties import identity
from test_routing import LONG, SHORT
from test_scan_workflow import _make_pdf


class SchedulingTests(unittest.TestCase):
    @given(st.integers(1, 16), st.lists(st.booleans(), min_size=1, max_size=60))
    @settings(deadline=None)
    def test_capacity_always_bounded(self, limit, events):
        pool = NodePool(["gpu"], limit, 1)
        for ok in events:
            node = pool.acquire(set())
            pool.release(node, ok=ok, pages=1, elapsed=1, congested=not ok)
            self.assertTrue(1 <= pool.stats[node]["limit"] <= limit)
            self.assertEqual(pool.stats[node]["active"], 0)

    def test_health_recovery_and_non_transient_errors(self):
        pool = NodePool(["a", "b"], 6, 5)
        with patch("book_quality.scheduling.time.monotonic", return_value=50):
            a = pool.acquire(set())
            pool.release(a, ok=False, pages=1, elapsed=.1, congested=True, retry_after=10)
            self.assertEqual(pool.stats[a]["limit"], 3)
            self.assertEqual(pool.until[a], 60)
            b = pool.acquire(set())
            self.assertNotEqual(b, a)
            pool.release(b, ok=False, pages=1, elapsed=.1)
            self.assertEqual(pool.stats[b]["limit"], 6)
            self.assertEqual(pool.until[b], 0)
        with patch("book_quality.scheduling.time.monotonic", return_value=61):
            for _ in range(24):
                self.assertEqual(pool.acquire({b}), a)
                pool.release(a, ok=True, pages=3, elapsed=.1)
            self.assertEqual(pool.stats[a]["limit"], 6)

    def test_prefer_fast_node_and_probe_slow_node(self):
        pool = NodePool(["fast", "slow"], 1, 5)
        selected = Counter()
        for _ in range(60):
            url = pool.acquire(set())
            selected[url] += 1
            pool.release(url, ok=True, pages=2, elapsed=.1 if url == "fast" else 1)
        self.assertGreater(selected["fast"], 45)
        self.assertGreater(selected["slow"], 2)
        first = pool.acquire(set())
        second = pool.acquire(set())
        self.assertNotEqual(first, second)
        for url in (first, second):
            pool.release(url, ok=True, pages=1, elapsed=1)

    def test_backpressure_and_exception_release(self):
        window = BatchWindow(4, 12)
        waiting = threading.Event()
        def worker():
            waiting.set()
            with window.reserve(2):
                raise ValueError("failure")
        with ThreadPoolExecutor(1) as executor:
            with window.reserve(3):
                job = executor.submit(worker)
                self.assertTrue(waiting.wait(2))
                self.assertFalse(job.done())
            with self.assertRaisesRegex(ValueError, "failure"):
                job.result(2)
        self.assertEqual(window.active, 0)
        window.observe(4, 90, 100)
        self.assertEqual(window.size, 2)
        for _ in range(8):
            window.observe(2, 10, 100)
        self.assertEqual(window.size, 3)
        window.observe(3, 0, 100, rejected=True)
        self.assertEqual(window.size, 1)

    def test_smart_stage_matches_sparse_remote_pages(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "book.pdf"
            with PYMUPDF_LOCK, pymupdf.open() as doc:
                for text in [LONG, SHORT, "", "x = 2", LONG]:
                    doc.new_page().insert_text((40, 60), text)
                doc.save(pdf)
            for route, expected in [("full", [1, 2, 3, 4, 5]), ("shadow", [1, 2, 3, 4, 5]),
                                    ("hybrid", [2, 4, 5]), ("economy", [4, 5])]:
                staged = _render_range(pdf, list(range(5)), set(), False, 144, 1800, 75, True, route, {5})
                self.assertEqual([p for p, *_ in staged], expected)
                client = AutoDlOcrClient(routing=route)
                marker = dict(endpoint=client.base_url, gatewayDir="/data/x",
                              dims={str(p): [w, h] for p, _, w, h in staged})
                reply = {"result": {"layoutParsingResults": [dict(markdown=dict(text="OCR")) for _ in staged]}}
                with patch.object(client, "_post_layout_parsing", return_value=(reply, 1, 1)) as post:
                    _, _, stats = client.process_chunk_to_zip(pdf, Path(td)/"a.zip", remote_stage=marker,
                                                              blocked_pages={5})
                    self.assertEqual(post.call_args.args[0]["files"], [f"/data/x/p{p:04d}.jpg" for p in expected])
                    self.assertEqual(stats["stagedBatches"], 1)
                    self.assertEqual(stats["uploadBinaryBytes"], 0)

    def test_faults_do_not_leak_or_duplicate_pages(self):
        client = AutoDlOcrClient(base_urls=["http://a", "http://b", "http://c"], batch_pages=2,
                                sub_workers=4, max_inflight_per_node=2, pipeline_pages=3)
        lock = threading.Lock()
        seen = []
        def post(url, data, **kw):
            n = len(json.loads(data)["files"])
            with lock:
                seen.append(url)
            if url.startswith("http://a"):
                raise requests.ConnectionError("offline")
            r = requests.Response()
            if url.startswith("http://b"):
                r.status_code = 429
                r.headers["Retry-After"] = "1"
                r._content = b"busy"
                return r
            time.sleep(.005)
            r.status_code = 200
            pages = [dict(pageIndex=i, markdown=dict(text="sample")) for i in range(n)]
            r._content = json.dumps(dict(result=dict(modelIdentity=identity("v1.8"), elapsedSec=.003,
                                pageCount=n, layoutParsingResults=pages))).encode()
            return r
        with tempfile.TemporaryDirectory() as td, patch.object(requests.Session, "post", side_effect=post), redirect_stdout(io.StringIO()):
            pdf = Path(td)/"book.pdf"
            _make_pdf(pdf, pages=9)
            _, _, stats = client.process_chunk_to_zip(pdf, Path(td)/"out.zip")
        self.assertEqual(stats["remotePages"], 9)
        self.assertEqual(client.endpoint_stats["http://c"]["pages"], 9)
        self.assertEqual(stats["attempts"], len(seen))
        self.assertEqual(stats["gatewaySamples"], 5)
        self.assertAlmostEqual(stats["stageSeconds"]["gateway"], .015)
        self.assertGreater(stats["stageSeconds"]["http"], .015)
        self.assertEqual(client.window.active, 0)
        self.assertLessEqual(client.window.peak, 3)
        for data in client.endpoint_stats.values():
            self.assertEqual(data["active"], 0)
            self.assertLessEqual(data["peak"], 2)

    def test_cost(self):
        self.assertEqual(scan_metrics(3600, 2500, 2000, 1.58)["estimatedYuanPer10k"], 7.90)
        self.assertIsNone(scan_metrics(3600, 5, 0, 1.58)["estimatedYuanPer10k"])
        self.assertIsNone(scan_metrics(3600, 5, 1, None)["estimatedYuan"])

    def test_concurrent_request_bytes(self):
        pool = NodePool(["a"], 3, 1, byte_limit=100)
        first = pool.acquire(set(), size=70)
        started = threading.Event()

        def send():
            started.set()
            return pool.acquire(set(), size=60)

        with ThreadPoolExecutor(1) as workers:
            pending = workers.submit(send)
            try:
                self.assertTrue(started.wait(1))
                self.assertFalse(pending.done())
            finally:
                pool.release(first, ok=True, elapsed=.05, pages=1, size=70)
            second = pending.result(1)
            pool.release(second, ok=False, elapsed=.1, pages=1, size=60)
        self.assertEqual(pool.peak_bytes, 70)
        self.assertEqual(pool.active_bytes, 0)
        with self.assertRaises(ValueError):
            pool.acquire(set(), size=101)

    def test_staged_node_disconnect_resends_only_bytes(self):
        client = AutoDlOcrClient(base_urls=["http://a", "http://b"], routing="economy")
        calls = []

        def post(url, data, **kwargs):
            files = json.loads(data)["files"]
            calls.append((url, files))
            if url.startswith("http://a"):
                raise requests.ConnectionError("offline")
            r = requests.Response()
            r.status_code = 200
            page = dict(pageIndex=0, markdown=dict(text="recovered"))
            r._content = json.dumps(dict(result=dict(modelIdentity=identity("v1.8"), pageCount=1,
                                                      layoutParsingResults=[page]))).encode()
            return r

        with tempfile.TemporaryDirectory() as td, patch.object(requests.Session, "post", side_effect=post):
            pdf = Path(td)/"book.pdf"
            _make_pdf(pdf, pages=1)
            stage = dict(endpoint="http://a", gatewayDir="/data/x", dims={"1": [100, 200]})
            _, _, bw = client.process_chunk_to_zip(pdf, Path(td)/"book.zip", remote_stage=stage)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], ("http://a/layout-parsing", ["/data/x/p0001.jpg"]))
            self.assertEqual(calls[1][0], "http://b/layout-parsing")
            self.assertTrue(calls[1][1][0].startswith("/9j/"))
            self.assertEqual(bw["stageFallbackBatches"], 1)
            self.assertEqual(client.nodes.active_bytes, 0)
            self.assertGreater(bw["attemptBytes"], bw["uploadHttpBytes"])
