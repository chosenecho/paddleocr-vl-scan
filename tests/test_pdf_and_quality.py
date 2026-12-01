from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pymupdf

from book_quality.config import QualityPolicy, compute_effective_dpi
from book_quality.discovery import DiscoveredBook
from book_quality.local_inspector import evaluate_pdf_full_pages
from book_quality.pipeline import run_quality_pipeline
from book_quality.rules import evaluate_quality_report
from book_quality.config import PipelineConfig
from book_quality.store import QualityStore
from splitter import plan_semantic_chunks


def _make_sample_pdf(path: Path, pages: int = 5) -> None:
    doc = pymupdf.open()
    try:
        for i in range(1, pages + 1):
            page = doc.new_page(width=595, height=842)
            page.insert_text((72, 100), f"Chapter {i}: Sample readable body text number {i * 17}.")
        doc.set_toc([[1, "Intro", 1], [1, "Part Two", 3]])
        doc.save(str(path))
    finally:
        doc.close()


class PdfAndQualityTests(unittest.TestCase):
    def test_compute_effective_dpi_respects_bounds(self) -> None:
        # Standard A4 page (842pt = 11.69in): target 144 -> ~1684px, inside [1500, 1800]
        dpi = compute_effective_dpi(595.0, 842.0, target_dpi=144, max_long_edge=1800, min_long_edge=1500)
        self.assertEqual(dpi, 144)
        # Tiny 1-inch page raises low target DPI up to min_long_edge=1500 and caps high target at max_long_edge=1800
        self.assertEqual(compute_effective_dpi(72.0, 72.0, target_dpi=144, max_long_edge=1800, min_long_edge=1500), 1500)
        self.assertEqual(compute_effective_dpi(72.0, 72.0, target_dpi=3000, max_long_edge=1800, min_long_edge=1500), 1800)
        self.assertEqual(compute_effective_dpi(10.0, 10.0, 100, 600000, 1500), 6000)

    def test_full_page_inspection_and_incremental_sqlite_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            books_dir = root / "books"
            books_dir.mkdir()
            pdf = books_dir / "sample.pdf"
            _make_sample_pdf(pdf, pages=4)

            report = evaluate_pdf_full_pages(pdf)
            self.assertEqual(report["inspectionMode"], "full_page")
            self.assertEqual(report["pageCount"], 4)
            decision = evaluate_quality_report(report, policy=QualityPolicy())
            self.assertFalse(decision.effective_payload["useChartRecognition"])
            self.assertFalse(decision.effective_payload["useSealRecognition"])

            cfg = PipelineConfig(
                db_path=root / "scan.db",
                output_dir=root / "out",
                profiles_json_path=root / "profiles.json",
                workers=1,
            )
            stats1 = run_quality_pipeline(books_dir, cfg)
            self.assertEqual(stats1.checked_now, 1)
            self.assertEqual(stats1.cached_skipped, 0)

            stats2 = run_quality_pipeline(books_dir, cfg)
            self.assertEqual(stats2.checked_now, 0)
            self.assertEqual(stats2.cached_skipped, 1)

            store = QualityStore(cfg.db_path)
            detail = store.get_book_detail("sample.pdf")
            self.assertIsNotNone(detail)
            self.assertEqual(len(detail["sampledPages"]), 4)

    def test_plan_semantic_chunks_uses_toc_and_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "toc.pdf"
            _make_sample_pdf(pdf, pages=5)

            total, plans = plan_semantic_chunks(pdf, max_pages=4, overlap=1, fast_no_raster=True)
            self.assertEqual(total, 5)
            self.assertEqual(len(plans), 2)
            # Boundary snapped to TOC entry on page 3, with 1-page leading overlap on part 2
            self.assertEqual((plans[0].start_page, plans[0].end_page), (1, 2))
            self.assertEqual((plans[1].start_page, plans[1].end_page), (2, 5))
            self.assertEqual(plans[1].overlap_leading_pages, 1)


if __name__ == "__main__":
    unittest.main()
