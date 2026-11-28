import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pymupdf
import requests

from ocr_client import AutoDlOcrClient, ScanClientError
from scan_core.rendering import compute_effective_dpi
from splitter import PYMUPDF_LOCK


class CountingSemaphore:
    def __init__(self, limit):
        self.sem = threading.BoundedSemaphore(limit)
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.acquisitions = 0

    def acquire(self):
        self.sem.acquire()
        with self.lock:
            self.active += 1
            self.acquisitions += 1
            self.peak = max(self.peak, self.active)

    def release(self):
        with self.lock:
            self.active -= 1
        self.sem.release()


def response(status=200, body=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body or {"result": {"layoutParsingResults": [
        {"markdown": {"text": "A readable page with sufficient text for quality checking."}}
    ]}}).encode()
    return result


class RenderingTests(unittest.TestCase):
    def test_dpi_bounds_and_established_rounding(self):
        for width, height, target, maximum, minimum in [
            (595, 842, 144, 1800, 1500), (10, 20, 144, 1800, 1500),
            (5000, 8000, 144, 1800, 1500), (595, 842, 180, 2200, 1800),
            (1, 1, 144, 1800, 1500), (100000, 100000, 144, 1800, 1500),
        ]:
            long_pt = max(width, height)
            dpi = float(target)
            estimated = long_pt * dpi / 72
            if estimated < minimum:
                dpi *= minimum / estimated
                estimated = minimum
            if estimated > maximum:
                dpi *= maximum / estimated
            expected = min(6000, max(12, round(dpi)))
            self.assertEqual(compute_effective_dpi(width, height, target, maximum, minimum), expected)
        self.assertEqual(compute_effective_dpi(0, 0, 144, 1800), 144)

    def test_real_pdf_rendering_and_rgb_crop_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.pdf"
            sizes = [(100, 200), (595, 842), (3000, 5000)]
            with PYMUPDF_LOCK:
                with pymupdf.open() as doc:
                    for width, height in sizes:
                        page = doc.new_page(width=width, height=height)
                        page.draw_rect(pymupdf.Rect(0, 0, width, height), color=(1, 0, 0), fill=(1, 0, 0))
                    doc.save(path)
            client = AutoDlOcrClient()
            for index, (width, height) in enumerate(sizes):
                for target, maximum, minimum in [(144, 1800, 1500), (180, 2200, 1800)]:
                    images, dims = client._render_batch_jpegs(path, [index], target_dpi=target,
                                                           max_long_edge=maximum, min_long_edge=minimum)
                    dpi = compute_effective_dpi(width, height, target, maximum, minimum)
                    with PYMUPDF_LOCK:
                        with pymupdf.open(path) as doc:
                            expected = doc[index].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
                            self.assertEqual(dims[0], (expected.width, expected.height))
                        self.assertEqual(pymupdf.Pixmap(images[0]).n, 1)
                    rw, rh = dims[0]
                    name = f"imgs/figure_box_0_0_{rw // 2}_{rh // 2}.png"
                    rewritten, assets = client._crop_local_figures(path, index, f"![figure]({name})", dims[0])
                    self.assertEqual(len(assets), 1)
                    self.assertIn(next(iter(assets)), rewritten)
                    with PYMUPDF_LOCK:
                        pix = pymupdf.Pixmap(next(iter(assets.values())))
                        self.assertEqual(pix.n, 3)
                        self.assertGreater(pix.samples[0], 240)
                        self.assertLess(pix.samples[1], 10)
                        self.assertGreater(pix.width, 2)
                        self.assertAlmostEqual(pix.width / pix.height, width / height, delta=0.03)


class HttpQuotaTests(unittest.TestCase):
    def test_global_and_selected_node_caps_apply_to_mixed_requests(self):
        client = AutoDlOcrClient(base_urls=["http://a", "http://b"], max_retries=1)
        global_sem = CountingSemaphore(2)
        client._ep_sems = {ep: CountingSemaphore(1) for ep in client.base_urls}
        sessions = {}
        lock = threading.Lock()

        def post(session, url, **kwargs):
            ep = url.removesuffix("/layout-parsing")
            self.assertGreater(global_sem.active, 0)
            self.assertEqual(client._ep_sems[ep].active, 1)
            with lock:
                sessions.setdefault(threading.get_ident(), set()).add(id(session))
            time.sleep(0.01)
            return response()

        with patch.object(requests.Session, "post", post):
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(client._post_layout_parsing, {}, context="test",
                                       forced_endpoint="http://a" if i % 2 else None,
                                       inflight_sem=global_sem) for i in range(12)]
                for future in futures:
                    future.result(timeout=10)
        self.assertLessEqual(global_sem.peak, 2)
        self.assertEqual(global_sem.active, 0)
        self.assertEqual(global_sem.acquisitions, 12)
        self.assertTrue(all(len(ids) == 1 for ids in sessions.values()))
        self.assertGreater(len({next(iter(ids)) for ids in sessions.values()}), 1)
        self.assertEqual(client.stats["requests"], 12)
        self.assertEqual(sum(s["requests"] for s in client.endpoint_stats.values()), 12)
        self.assertTrue(all(n == 0 for n in client._ep_inflight.values()))

    def test_retry_releases_old_node_and_reacquires_both_quotas(self):
        client = AutoDlOcrClient(base_urls=["http://a", "http://b"], max_retries=1)
        global_sem = CountingSemaphore(1)
        client._ep_sems = {ep: CountingSemaphore(1) for ep in client.base_urls}
        seen = []

        def post(session, url, **kwargs):
            ep = url.removesuffix("/layout-parsing")
            seen.append(ep)
            self.assertEqual(global_sem.active, 1)
            self.assertEqual(sum(sem.active for sem in client._ep_sems.values()), 1)
            if len(seen) == 1:
                raise requests.ConnectionError("lost connection")
            self.assertEqual(client._ep_sems[seen[0]].active, 0)
            return response()

        with patch.object(requests.Session, "post", post):
            client._post_layout_parsing({}, context="failover", inflight_sem=global_sem)
        self.assertEqual(seen, ["http://a", "http://b"])
        self.assertEqual(global_sem.acquisitions, 2)
        self.assertEqual(global_sem.active, 0)
        self.assertEqual(client.stats["requests"], 2)
        self.assertEqual(client.endpoint_stats["http://a"]["errors"], 1)

    def test_staged_fallback_releases_quota_before_render_and_new_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.pdf"
            with PYMUPDF_LOCK:
                with pymupdf.open() as doc:
                    doc.new_page(width=100, height=200)
                    doc.save(path)
            client = AutoDlOcrClient(max_retries=1, md_images="none", sub_workers=1)
            global_sem = CountingSemaphore(1)
            node_sem = CountingSemaphore(1)
            client._ep_sems[client.base_url] = node_sem
            calls = []
            original_render = client._render_batch_jpegs

            def render(*args, **kwargs):
                self.assertEqual(global_sem.active, 0)
                self.assertEqual(node_sem.active, 0)
                return original_render(*args, **kwargs)

            def post(session, url, **kwargs):
                self.assertEqual(global_sem.active, 1)
                self.assertEqual(node_sem.active, 1)
                calls.append(json.loads(kwargs["data"]))
                # A different thread can take the PDF lock while HTTP is running.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    def check_lock():
                        got = PYMUPDF_LOCK.acquire(timeout=1)
                        if got:
                            PYMUPDF_LOCK.release()
                        return got
                    self.assertTrue(pool.submit(check_lock).result(timeout=2))
                return response(400, {"errorMsg": "Invalid file path"}) if len(calls) == 1 else response()

            with patch.object(requests.Session, "post", post), patch.object(client, "_render_batch_jpegs", render):
                client.process_chunk_to_zip(path, Path(tmp) / "out.zip", inflight_sem=global_sem,
                    remote_stage={"endpoint": client.base_url, "remoteDir": "/stage", "dims": {"1": [750, 1500]}})
            self.assertEqual(len(calls), 2)
            self.assertEqual(global_sem.acquisitions, 2)
            self.assertEqual(global_sem.active, 0)
            self.assertEqual(node_sem.active, 0)
            self.assertEqual(client.stats["requests"], 2)

    def test_backoff_releases_quotas_for_http_and_application_errors(self):
        for first_response in [response(503), response(200, {"errorCode": 7, "errorMsg": "busy"})]:
            with self.subTest(status=first_response.status_code):
                client = AutoDlOcrClient(max_retries=2)
                global_sem = CountingSemaphore(1)
                node_sem = CountingSemaphore(1)
                client._ep_sems[client.base_url] = node_sem

                def sleep(delay):
                    self.assertGreater(delay, 0)
                    self.assertEqual(global_sem.active, 0)
                    self.assertEqual(node_sem.active, 0)
                    self.assertEqual(client._ep_inflight[client.base_url], 0)

                with patch.object(requests.Session, "post", side_effect=[first_response, response()]), \
                     patch("ocr_client.time.sleep", side_effect=sleep) as backoff:
                    client._post_layout_parsing({}, context="backoff", inflight_sem=global_sem)
                backoff.assert_called_once()
                self.assertEqual(global_sem.acquisitions, 2)
                self.assertEqual(client.stats["requests"], 2)

    def test_terminal_error_and_same_semaphore_release_once(self):
        client = AutoDlOcrClient(max_retries=1)
        sem = CountingSemaphore(1)
        client._ep_sems[client.base_url] = sem
        with patch.object(requests.Session, "post", return_value=response(400)):
            with self.assertRaises(ScanClientError):
                client._post_layout_parsing({}, context="terminal", inflight_sem=sem)
        self.assertEqual(sem.acquisitions, 1)
        self.assertEqual(sem.active, 0)
        self.assertEqual(client._ep_inflight[client.base_url], 0)


if __name__ == "__main__":
    unittest.main()
