from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import pymupdf

from book_quality.config import PipelineConfig
from book_quality.pipeline import run_quality_pipeline
from book_quality.store import QualityStore
from db import get_book_ocr_profile
from main import scan_single_pdf
from ocr_client import AutoDlOcrClient


def _make_pdf(path: Path, pages: int = 2) -> None:
    doc = pymupdf.open()
    try:
        for i in range(1, pages + 1):
            p = doc.new_page(width=500, height=700)
            p.insert_text((50, 80), f"Page {i} readable sentence.")
        doc.save(str(path))
    finally:
        doc.close()


class _MockAutoDlClient(AutoDlOcrClient):
    def __init__(self, *, first_repeat_then_pass: bool = False) -> None:
        super().__init__(base_url="http://127.0.0.1:8080", model_identity=dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="test"))
        self.calls: list[dict] = []
        self.first_repeat_then_pass = first_repeat_then_pass

    def process_chunk_to_zip(
        self,
        chunk_pdf: Path,
        save_zip_path: Path,
        *,
        optional_payload=None,
        global_start_page: int = 1,
        chunk_page_count: int | None = None,
        **kwargs,
    ):
        self.calls.append({"zip": Path(save_zip_path).name, "payload": dict(optional_payload or {})})
        count = chunk_page_count or 2
        if self.first_repeat_then_pass and len(self.calls) == 1:
            report = {
                "passed": False,
                "verdict": "reject",
                "score": 25,
                "issues": [{"code": "REPETITION_LOOP_DETECTED", "severity": "error", "message": "loop", "pages": [1]}],
                "pages": [{"pageNumber": i + 1, "charCount": 20, "imageCount": 0, "issues": ["REPETITION_LOOP_DETECTED"]} for i in range(count)],
            }
            text = "loop"
        else:
            report = {
                "passed": True,
                "verdict": "pass",
                "score": 98,
                "issues": [],
                "pages": [{"pageNumber": i + 1, "charCount": 30, "imageCount": 0, "issues": []} for i in range(count)],
            }
            text = "Clean OCR output."

        save_zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(save_zip_path, "w") as zf:
            for i in range(count):
                zf.writestr(f"doc_{i}.md", f"{text} p{global_start_page + i}\n")
            zf.writestr("document.md", text + "\n")
            zf.writestr("quality_report.json", json.dumps(report))
        return f"job-{len(self.calls)}", report, {"elapsedSec": 0.1, "pagesPerSec": 10.0}


class ScanWorkflowTests(unittest.TestCase):
    def test_scan_resume_repetition_retry_and_preview_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            books_dir = root / "src"
            books_dir.mkdir()
            pdf = books_dir / "book_a.pdf"
            _make_pdf(pdf, pages=2)

            db_path = root / "scan_state.db"
            run_quality_pipeline(
                books_dir,
                PipelineConfig(
                    db_path=db_path,
                    output_dir=root / "q_out",
                    profiles_json_path=root / "profiles.json",
                    workers=1,
                ),
            )
            profile = get_book_ocr_profile(db_path, "book_a.pdf")
            self.assertIsNotNone(profile)
            out_dir = root / "out_book"

            # 1. Repetition loop triggers single tuned retry and keeps better result
            client = _MockAutoDlClient(first_repeat_then_pass=True)
            res = scan_single_pdf(client, pdf, out_dir, db_path=db_path, book_profile=profile, chunk_workers=1)
            self.assertEqual(len(client.calls), 2)
            self.assertEqual(client.calls[1]["payload"]["repetitionPenalty"], 1.2)
            self.assertEqual(res["chunks"][0]["ocrQualitySummary"]["verdict"], "pass")

            # 2. Preview run (--pages / page_range) isolates output and does not corrupt done status
            preview_client = _MockAutoDlClient()
            prev = scan_single_pdf(
                preview_client,
                pdf,
                out_dir,
                page_range=(1, 1),
                db_path=db_path,
                book_profile=get_book_ocr_profile(db_path, "book_a.pdf"),
            )
            self.assertTrue((out_dir / "preview_p1-1" / "document.md").is_file())
            self.assertEqual(prev["merge"]["totalMergedPages"], 1)
            self.assertEqual(QualityStore(db_path).get_book_detail("book_a.pdf")["book"]["status"], "done")

            # 3. Re-running full scan skips already completed book cleanly
            resume_client = _MockAutoDlClient()
            skipped = scan_single_pdf(
                resume_client,
                pdf,
                out_dir,
                db_path=db_path,
                book_profile=get_book_ocr_profile(db_path, "book_a.pdf"),
            )
            self.assertTrue(skipped["skipped"])
            self.assertEqual(len(resume_client.calls), 0)


if __name__ == "__main__":
    unittest.main()
