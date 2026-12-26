"""OCR client invariants, including interrupted publication and cache replay."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule
import pymupdf
import requests

from book_quality.config import compute_effective_dpi
from main import scan_single_pdf
from ocr_client import (
    AutoDlOcrClient, ScanClientError, _check_response, _plain_page, _rewrite_asset_paths,
    cluster_identity, is_better_quality, merge_chunk_results, repetition_retry_payload,
    should_retry_repetition,
)
from splitter import ChunkPlan, PYMUPDF_LOCK
from test_scan_workflow import _make_pdf, _MockAutoDlClient


def identity(version):
    return dict(pipeline=version, model="PaddleOCR-VL-" + version[1:] + "-0.9B", backend="vllm-server", policy="test")


class ClientProperties(unittest.TestCase):
    @given(st.lists(st.integers(1, 5), min_size=1, max_size=4), st.integers(0, 3))
    @settings(max_examples=16, deadline=None)
    def test_overlap_conserves_pages(self, sizes, overlap):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plans, paths, page = [], [], 1
            for index, size in enumerate(sizes, 1):
                start = max(1, page - overlap)
                plans.append(ChunkPlan(index, start, page + size - 1, page, page + size - 1,
                                       page - start, "test"))
                paths.append(root / f"{index}.zip")
                with zipfile.ZipFile(paths[-1], "w") as zf:
                    for i in reversed(range(start, page + size)):
                        zf.writestr(f"doc_{i-start}.md", str(i))
                page += size
            result = merge_chunk_results(plans, paths, root)
            self.assertEqual([r["pageNumber"] for r in result["pageRecords"]], list(range(1, page)))
            self.assertEqual(Path(result["documentMd"]).read_text().split(), list(map(str, range(1, page))))
            with zipfile.ZipFile(paths[-1], "w") as zf:
                for i in range(plans[-1].page_count):
                    zf.writestr(f"doc_{i+1}.md", "wrong index")
            with self.assertRaises(ScanClientError):
                merge_chunk_results(plans, paths, root)

    @given(st.text(alphabet="abc0123456789", min_size=1, max_size=15))
    def test_image_rewrite_only_targets(self, name):
        path = f"imgs/{name}.png"
        target = "imgs/part_01/" + name + ".png"
        body = f"({path}) [download]({path}) ![image](./{path}) <img src='{path}'>"
        mapping = {path: target}
        result = _rewrite_asset_paths(body, mapping)
        self.assertEqual(result, f"({path}) [download]({path}) ![image]({target}) <img src='{target}'>")
        self.assertEqual(_rewrite_asset_paths(result, mapping), result)
        with self.assertRaises(ScanClientError):
            _rewrite_asset_paths(body + f" ![missing]({target})", mapping, strict=True)
        other = "imgs/other.png"
        self.assertEqual(_rewrite_asset_paths(f"![1]({path}) ![2]({target})", {path: target, target: other}),
                         f"![1]({target}) ![2]({other})")

    @given(st.integers(0, 100), st.integers(0, 100), st.booleans(), st.booleans())
    def test_retry_order(self, a, b, passed, enabled):
        first = dict(score=a, passed=passed, issues=[dict(code="REPETITION_LOOP_DETECTED")])
        self.assertEqual(should_retry_repetition(first, enabled=enabled), enabled and not passed)
        self.assertFalse(is_better_quality(first, first))
        self.assertEqual(is_better_quality(dict(score=b, passed=True), first), not passed or b > a)
        payload = {"useChartRecognition": True, "useSealRecognition": True, "temperature": 0.9}
        retry = repetition_retry_payload(payload)
        self.assertFalse(retry["useChartRecognition"] or retry["useSealRecognition"])
        self.assertEqual(payload["temperature"], 0.9)

    @given(st.integers(1, 40000), st.integers(1, 40000), st.integers(1, 7000))
    def test_render_sizing(self, width, height, target):
        value = compute_effective_dpi(width, height, target, 1800)
        self.assertTrue(12 <= value <= 6000)
        self.assertEqual(value, compute_effective_dpi(height, width, target, 1800))
        self.assertGreaterEqual(compute_effective_dpi(width, height, target, 2200, 1800), value)

    @given(st.integers(1, 10), st.sampled_from(["index", "short", "count", "changed", "missing"]))
    def test_version_and_page_validation(self, count, fault):
        expected = identity("v1.8")
        pages = [{"pageIndex": i, "markdown": {"text": ""}} for i in range(count)]
        result = dict(layoutParsingResults=pages, pageCount=count, modelIdentity=expected)
        _check_response(result, count, expected)
        if fault == "changed":
            result["modelIdentity"] = identity("v1.6")
        elif fault == "missing":
            del result["modelIdentity"]
        elif fault == "short":
            pages.pop()
        elif fault == "index":
            pages[0]["pageIndex"] = count
        else:
            result["pageCount"] += 1
        with self.assertRaises(ScanClientError):
            _check_response(result, count, expected)
        with self.assertRaises(ScanClientError):
            cluster_identity([{"modelIdentity": expected}, {"pipeline_version": "v1.6"}])
        self.assertEqual(cluster_identity([{"modelIdentity": expected}]), expected)
        for bad in (None, identity("v1.6"), dict(expected, backend="other"),
                    dict(expected, model="other"), dict(expected, policy="")):
            with self.assertRaises(ScanClientError):
                cluster_identity([{"modelIdentity": bad}])
            with self.assertRaises(ScanClientError):
                _check_response(dict(modelIdentity=bad, layoutParsingResults=[
                    {"pageIndex": 0, "markdown": {"text": "ok"}}], pageCount=1), 1, None)
        rocm = dict(expected, backend="rocm-transformers")
        self.assertEqual(cluster_identity([{"modelIdentity": rocm}]), rocm)

    @given(st.sampled_from([400, 503, "connection", "business"]), st.booleans())
    @settings(deadline=None)
    def test_quotas_and_log_id_survive_retries(self, fault, shared):
        client = AutoDlOcrClient(max_inflight_per_node=1, max_retries=2)
        node = client._ep_sems[client.base_url]
        sem = node if shared else threading.BoundedSemaphore(1)
        ids = []

        def post(url, data, **kwargs):
            ids.append(json.loads(data)["logId"])
            self.assertFalse(sem.acquire(False))
            self.assertFalse(node.acquire(False))
            if fault == "connection":
                raise requests.ConnectionError("injected")
            return SimpleNamespace(status_code=fault, text="failed", ok=fault == "business",
                                   json=lambda: {"errorCode": 1})

        def available(*_):
            for slot in {node, sem}:
                self.assertTrue(slot.acquire(False))
                self.assertFalse(slot.acquire(False))
                slot.release()

        with patch.object(requests.Session, "post", side_effect=post), patch("ocr_client.time.sleep", available):
            with self.assertRaises(ScanClientError):
                client._post_layout_parsing({"file": "x"}, context="test", inflight_sem=sem)
        available()
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(ids), 1 if fault == 400 else 2)

    def test_plain_routing_excludes_science_and_hidden_content(self):
        with PYMUPDF_LOCK, pymupdf.open() as doc:
            content = ("The apparatus measures light intensity across the spectrum.\n"
                       "The relative intensity is obtained by comparing measurements.")
            for text, kwargs in [(content, {}), (content, {"render_mode": 3}),
                                 (content + " x=2", {}), ("x", {}), ("", {})]:
                page = doc.new_page()
                page.insert_text((40, 60), text, **kwargs)
                expected = text if not kwargs and text in (content, "") else None
                self.assertEqual(_plain_page(page), expected)

    def test_publication_interruption_then_resume(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            path = Path(tmp) / "book.pdf"
            _make_pdf(path)
            out = Path(tmp) / "out"
            client = _MockAutoDlClient()
            with patch("main.merge_chunk_results", side_effect=OSError("injected")):
                with self.assertRaises(OSError):
                    scan_single_pdf(client, path, out)
            self.assertFalse((out / "report.json").exists())
            scan_single_pdf(client, path, out)
            self.assertEqual(len(client.calls), 1)
            client.model_identity = dict(identity("v1.8"), policy="changed")
            self.assertTrue(scan_single_pdf(client, path, out)["preserved"])
            self.assertEqual(len(client.calls), 1)
            scan_single_pdf(client, path, Path(tmp) / "upgrade")
            self.assertEqual(len(client.calls), 2)


class ResumeMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pdf = self.root / "source.pdf"
        self.out = self.root / "out"
        _make_pdf(self.pdf)
        self.client = _MockAutoDlClient()
        self.scan()
        self.reference = (self.out / "document.md").read_bytes()

    def scan(self, **kwargs):
        with redirect_stdout(io.StringIO()):
            return scan_single_pdf(self.client, self.pdf, self.out, **kwargs)

    @rule(kind=st.sampled_from(["preview", "zip", "manifest", "page", "document", "restart"]))
    def recover(self, kind):
        before = len(self.client.calls)
        if kind == "preview":
            self.scan(page_range=(1, 1))
        elif kind == "page":
            (self.out / "pages/page_0001.md").write_text("corrupt")
        elif kind in ("zip", "manifest", "document"):
            (self.out / "document.md").unlink()
            if kind == "zip":
                next((self.out / "zips").glob("*.zip")).write_bytes(b"bad")
            if kind == "manifest":
                (self.out / "manifest.json").write_text("not-json")
        self.scan()
        self.assertions(kind, before)

    def assertions(self, kind, before):
        assert (self.out / "document.md").read_bytes() == self.reference
        assert "corrupt" not in (self.out / "pages/page_0001.md").read_text()
        if kind in ("restart", "page", "document"):
            assert len(self.client.calls) == before
        if kind in ("manifest", "zip"):
            assert len(self.client.calls) == before + 1

    def teardown(self):
        self.tmp.cleanup()


ResumeTests = ResumeMachine.TestCase
ResumeTests.settings = settings(max_examples=6, stateful_step_count=6, deadline=None)
