import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, strategies as st

from ocr_client import AutoDlOcrClient, ScanClientError
from preupload import (_needs_upload, _remote_book_dir, _stage_marker_path, _stage_paths,
                       _stage_root, valid_stage_paths)
from test_scan_workflow import _make_pdf


class StagingTests(unittest.TestCase):
    @given(st.integers(1, 1000000), st.sampled_from(["/data", "/input/a b", "/书库/数据/"]))
    def test_same_generation_only(self, bid, mount):
        remote = _remote_book_dir("/srv/input", bid)
        paths = _stage_paths(remote, mount)
        self.assertTrue(valid_stage_paths(paths, bid))
        self.assertEqual(paths["gatewayDir"], mount.rstrip("/") + "/" + remote.split("/")[-1])
        self.assertFalse(valid_stage_paths(paths, bid + 1))
        self.assertFalse(valid_stage_paths(dict(paths, remoteDir=_remote_book_dir("/srv/input", bid)), bid))
        self.assertFalse(valid_stage_paths(dict(paths, remoteDir="/../" + remote), bid))

    def test_invalid_roots(self):
        for root in ("relative", "/", "/./", "/a/../b", "/x\ny", "C:/input", "/a\\b"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                _stage_root(root)

    def test_mount_or_node_change_invalidates_marker(self):
        with tempfile.TemporaryDirectory() as td:
            book = dict(bookId=1, fileSizeBytes=2, fileMtimeNs=3)
            paths = _stage_paths(_remote_book_dir("/input", 1), "/data")
            marker = _stage_marker_path(Path(td), 1)
            meta = dict(**book, sshHost="gpu", endpoint="url", **paths)
            marker.write_text(json.dumps(meta))
            args = (Path(td), book, {})
            self.assertFalse(_needs_upload(*args, {"gpu": "url"}, "/input", "/data"))
            self.assertTrue(_needs_upload(*args, {"gpu": "url"}, "/input", "/new"))
            self.assertTrue(_needs_upload(*args, {"gpu": "url"}, "/other", "/data"))
            self.assertTrue(_needs_upload(*args, {"other": "url"}, "/input", "/data"))
            del meta["gatewayDir"]
            marker.write_text(json.dumps(meta))
            self.assertTrue(_needs_upload(*args, {"gpu": "url"}, "/input", "/data"))

    def test_request_paths_and_fallback(self):
        endpoint = "http://node"
        client = AutoDlOcrClient(base_url=endpoint, batch_pages=1, sub_workers=1)
        stage = dict(endpoint=endpoint, dims={"7": [100, 150], "8": [100, 150]},
                     **_stage_paths(_remote_book_dir("/srv/input", 42), "/data"))
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "book.pdf"
            _make_pdf(pdf)
            for misses in (0, 1, 2, None):
                seen = []

                def post(body, **kw):
                    value, = body["files"]
                    seen.append((value, kw["forced_endpoint"]))
                    if misses is None:
                        raise ScanClientError("HTTP 400: bad options")
                    if kw["forced_endpoint"] and int(value[-8:-4]) < 7 + misses:
                        raise ScanClientError("HTTP 400: Input is not an existing path, HTTP URL or valid Base64")
                    page = {"markdown": {"text": "Scientific results.", "images": {}}}
                    return {"result": {"layoutParsingResults": [page]}}, 10, 10

                with self.subTest(misses=misses), patch.object(client, "_post_layout_parsing", side_effect=post):
                    def scan():
                        return client.process_chunk_to_zip(pdf, Path(td) / "book.zip",
                                                           global_start_page=7, remote_stage=stage)
                    if misses is None:
                        with self.assertRaisesRegex(ScanClientError, "bad options"):
                            scan()
                        self.assertEqual(len(seen), 1)
                        continue
                    _, _, stats = scan()
                    self.assertEqual([v for v, ep in seen if ep == endpoint],
                                     [stage["gatewayDir"] + f"/p{n:04d}.jpg" for n in (7, 8)])
                    self.assertEqual(sum(v.startswith("/9j/") for v, ep in seen if ep is None), misses)
                    self.assertEqual(stats["stagedBatches"], 2 - misses)
                    self.assertEqual(stats["stageFallbackBatches"], misses)
                    self.assertEqual(stats["staged"], misses < 2)
                    self.assertEqual(stats["stagedEndpoint"], endpoint if misses < 2 else None)

    def test_gateway_limits_preserve_page_order(self):
        import zipfile
        from unittest.mock import Mock

        client = AutoDlOcrClient(base_url="http://node", batch_pages=100, sub_workers=1)
        stage = dict(endpoint="http://node", dims={str(i): [100, 150] for i in range(7, 24)},
                     **_stage_paths(_remote_book_dir("/srv/input", 42), "/data"))
        sizes = []

        def post(url, data, **kw):
            files = json.loads(data)["files"]
            sizes.append(len(files))
            if len(files) > 5:
                return Mock(status_code=413, text="too large")
            pages = [dict(pageIndex=i, markdown={"text": file, "images": {}}) for i, file in enumerate(files)]
            result = dict(pageCount=len(files), layoutParsingResults=pages,
                          modelIdentity=dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B",
                                             backend="vllm-server", policy="test"))
            return Mock(status_code=200, ok=True, content=b"{}", json=lambda: {"result": result})

        with tempfile.TemporaryDirectory() as td, patch.object(client.session, "post", side_effect=post):
            pdf, dest = Path(td) / "book.pdf", Path(td) / "book.zip"
            _make_pdf(pdf, pages=17)
            _, _, stats = client.process_chunk_to_zip(pdf, dest, global_start_page=7, remote_stage=stage)
            self.assertEqual(max(sizes), 16)
            self.assertEqual(stats["batches"], 5)
            with zipfile.ZipFile(dest) as z:
                for i in range(17):
                    self.assertIn(f"p{i+7:04d}.jpg", z.read(f"doc_{i}.md").decode())
            with patch("ocr_client._MAX_REQUEST_BYTES", 10), self.assertRaisesRegex(ScanClientError, "Source page 7"):
                client.process_chunk_to_zip(pdf, dest, global_start_page=7, remote_stage=stage)
