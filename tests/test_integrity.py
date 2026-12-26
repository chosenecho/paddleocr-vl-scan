"""Filesystem, stage and SQLite boundaries of a book scan."""
from contextlib import redirect_stdout
from pathlib import Path
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

import main
from ocr_client import AutoDlOcrClient, ScanClientError, _image_bounds
from preupload import _needs_upload, _remote_book_dir, _render_config, _render_range, _stage_marker_path
from splitter import PYMUPDF_LOCK
from test_scan_workflow import _make_pdf, _MockAutoDlClient


class Integrity(unittest.TestCase):
    @given(st.integers(0, 8))
    def test_transient_windows_lock_is_bounded(self, failures):
        error = PermissionError("injected")
        error.winerror = 5
        with patch.object(Path, "replace", side_effect=[error] * failures + [None]) as replace, \
                patch("main.time.sleep"):
            if failures < 7:
                main._replace(Path("source"), Path("target"))
            else:
                with self.assertRaises(PermissionError):
                    main._replace(Path("source"), Path("target"))
            self.assertEqual(replace.call_count, min(7, failures + 1))

    @given(st.lists(st.integers(0, 6000), min_size=8, max_size=8))
    def test_quad_crop_encloses_vertices(self, corners):
        name = "imgs/image_box_" + "_".join(map(str, corners)) + ".jpg"
        left, top, right, bottom = _image_bounds(name)
        for x, y in zip(corners[::2], corners[1::2]):
            self.assertTrue(left <= x <= right and top <= y <= bottom)

    @settings(max_examples=6, deadline=None)
    @given(st.booleans(), st.booleans(), st.integers(80, 160))
    def test_staging_matches_direct(self, enhanced, gray, dpi):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "book.pdf"
            _make_pdf(pdf, 1)
            with PYMUPDF_LOCK:
                staged, = _render_range(pdf, [0], set(), enhanced, dpi, 1800, 75, gray)
            direct, dims = AutoDlOcrClient(grayscale=gray)._render_batch_jpegs(
                pdf, [0], target_dpi=max(180, dpi) if enhanced else dpi,
                max_long_edge=2200 if enhanced else 1800, min_long_edge=1800 if enhanced else 1500)
            self.assertEqual((direct[0], *dims[0]), staged[1:])

    @settings(max_examples=10, deadline=None)
    @given(st.sampled_from(["renderRuleVersion", "renderDpi", "grayscale", "fileSizeBytes",
                            "fileMtimeNs", "bookId", "jpegQuality", "hiResPages"]))
    def test_stale_staging_rejected(self, key):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book = dict(bookId=5, fileSizeBytes=10, fileMtimeNs=20)
            cfg = _render_config(render_dpi=144, max_long_edge=1800, jpeg_quality=75,
                                 grayscale=True, hi_res_pages={2}, book_min_pixels=False)
            remote = _remote_book_dir("/staged", 5)
            meta = dict(**book, **cfg, endpoint="node", sshHost="gpu", remoteDir=remote, gatewayDir=remote)
            args = (root, book, cfg, {"gpu": "node"}, "/staged", "/staged")
            marker = _stage_marker_path(root, 5)
            marker.write_text(json.dumps(meta))
            self.assertFalse(_needs_upload(*args))
            meta[key] = None
            marker.write_text(json.dumps(meta))
            self.assertTrue(_needs_upload(*args))
            self.assertNotEqual(_remote_book_dir("/staged", 5), _remote_book_dir("/staged", 5))

    @settings(max_examples=6, deadline=None)
    @given(st.sampled_from(["commit", "merge", "replace", "input"]))
    def test_rollback_and_resume(self, fault):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            # Match scan_single_pdf's canonical output path even with an 8.3 TEMP.
            root = Path(tmp).resolve()
            src = root / "book.pdf"
            dest = root / "result"
            _make_pdf(src)
            client = _MockAutoDlClient()
            main.scan_single_pdf(client, src, dest)
            before = (dest / "report.json").read_bytes()
            digest = main._output_digest(dest)
            original = Path.replace

            def replace(path, target):
                if fault == "replace" and Path(target) == dest / "pages" and path.name == "pages":
                    raise OSError("injected")
                return original(path, target)

            def sync(*a, **kwargs):
                if fault == "commit" and kwargs.get("status") == "done":
                    raise OSError("injected")

            merge = main.merge_chunk_results

            def merge_hook(*a):
                if fault == "merge":
                    raise OSError("injected")
                value = merge(*a)
                if fault == "input":
                    stamp = src.stat().st_mtime_ns + 10_000_000
                    os.utime(src, ns=(stamp, stamp))
                return value

            with patch("main._sync_db_locked", sync), patch("main.merge_chunk_results", merge_hook), \
                    patch.object(Path, "replace", replace), self.assertRaises((OSError, ScanClientError)):
                main.scan_single_pdf(client, src, dest, db_path=root / "mock.db", force=True)
            self.assertEqual((dest / "report.json").read_bytes(), before)
            self.assertEqual(main._output_digest(dest), digest)
            self.assertEqual(main.scan_single_pdf(client, src, dest)["outputDigest"], digest)
