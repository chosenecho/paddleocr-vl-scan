from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import pymupdf
import requests

from ocr_client import (
    AutoDlOcrClient,
    _extract_pruned_telemetry,
    build_effective_ocr_payload,
    merge_chunk_results,
)
from splitter import ChunkPlan


def _make_pdf_with_rect(path: Path, pages: int = 2) -> None:
    doc = pymupdf.open()
    try:
        for i in range(pages):
            page = doc.new_page(width=400, height=600)
            page.draw_rect(pymupdf.Rect(50, 80, 350, 280), color=(0.2, 0.4, 0.8), fill=(0.9, 0.95, 1.0))
            page.insert_text((40, 40), f"Page {i + 1} text content.")
        doc.save(str(path))
    finally:
        doc.close()


class ClientAndMergeTests(unittest.TestCase):
    def test_effective_payload_forces_disabled_options(self) -> None:
        payload = build_effective_ocr_payload(
            recommended={"useDocUnwarping": True},
            extra={"useChartRecognition": True, "useSealRecognition": True, "minPixels": 602112},
        )
        self.assertTrue(payload["useDocUnwarping"])
        self.assertEqual(payload["minPixels"], 602112)
        self.assertFalse(payload["useChartRecognition"])
        self.assertFalse(payload["useSealRecognition"])

    def test_extract_pruned_telemetry_handles_compact_and_raw_dicts(self) -> None:
        compact = {
            "blockCount": 4,
            "avgLayoutScore": 0.9125,
            "minLayoutScore": 0.72,
            "lowConfCount": 0,
            "detectedAngle": 90,
        }
        self.assertEqual(_extract_pruned_telemetry(compact), (4, 0.9125, 0.72, 0, 90))

        raw = {
            "doc_preprocessor_res": {"angle": 180},
            "layout_det_res": {"boxes": [{"score": 0.8}, {"score": 0.4}]},
        }
        self.assertEqual(_extract_pruned_telemetry(raw), (2, 0.6, 0.4, 1, 180))

    def test_autodl_client_failover_local_crop_and_merge_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / "book.pdf"
            _make_pdf_with_rect(pdf, pages=2)

            client = AutoDlOcrClient(
                base_urls=["http://node1:8080", "http://node2:8080"],
                max_retries=2,
                retry_backoff=0.01,
                batch_pages=2,
                md_images="local",
            )

            seen_bodies: list[dict] = []

            class FakeResp:
                def __init__(self, status_code: int, payload: dict):
                    self.status_code = status_code
                    self.ok = 200 <= status_code < 300
                    self._payload = payload
                    self.content = json.dumps(payload).encode("utf-8")
                    self.text = self.content.decode("utf-8")

                def json(self):
                    return self._payload

            def fake_post(url, data=None, headers=None, timeout=None):
                body = json.loads(data.decode("utf-8"))
                seen_bodies.append(body)
                if url.startswith("http://node1"):
                    return FakeResp(503, {"detail": "busy"})
                n = len(body.get("files") or [])
                results = []
                for idx in range(n):
                    md = (
                        'Body ![fig](imgs/img_in_image_box_10_10_200_200.jpg)\n'
                        if idx == 0
                        else "Second page body.\n"
                    )
                    results.append(
                        {
                            "markdown": {"text": md, "images": {}},
                            "prunedResult": {
                                "blockCount": 2,
                                "avgLayoutScore": 0.93,
                                "minLayoutScore": 0.88,
                                "lowConfCount": 0,
                                "detectedAngle": 0,
                            },
                        }
                    )
                for idx, page in enumerate(results):
                    page["pageIndex"] = idx
                return FakeResp(200, {"result": {
                    "modelIdentity": dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="test"),
                    "pageCount": n, "layoutParsingResults": results,
                }})

            zip_path = root / "part_01.zip"
            with patch.object(requests.Session, "post", new=lambda _sess, url, **kw: fake_post(url, **kw)):
                _, report, _ = client.process_chunk_to_zip(pdf, zip_path, global_start_page=1)

            self.assertTrue(report["passed"])
            self.assertTrue(seen_bodies[0]["compactPrunedResult"])
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("doc_0.md", names)
                self.assertTrue(any(n.startswith("imgs/") for n in names))

            # Merge two overlapping chunks and confirm leading overlap is dropped cleanly
            zip2 = root / "part_02.zip"
            with zipfile.ZipFile(zip2, "w") as zf:
                zf.writestr("doc_0.md", "Overlap duplicate.\n")
                zf.writestr("doc_1.md", "Third logical page.\n")

            plans = [
                ChunkPlan(index=1, start_page=1, end_page=2, logical_start_page=1, logical_end_page=2, overlap_leading_pages=0, split_reason="init"),
                ChunkPlan(index=2, start_page=2, end_page=3, logical_start_page=3, logical_end_page=3, overlap_leading_pages=1, split_reason="overlap"),
            ]
            merged = merge_chunk_results(plans, [zip_path, zip2], root / "merged")
            self.assertEqual(merged["totalMergedPages"], 3)
            self.assertIn("Third logical page.", (root / "merged" / "document.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
