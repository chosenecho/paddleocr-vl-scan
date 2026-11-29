from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from book_quality.config import PipelineConfig, QualityPolicy
from book_quality.discovery import DiscoveredBook
from book_quality.pipeline import precheck_policy_fingerprint, run_quality_pipeline
from book_quality.rules import evaluate_quality_report
from book_quality.store import QualityStore
from scan_core.fingerprints import (
    InputChangedError, config_fingerprint, file_fingerprint, plan_fingerprint,
)


class FingerprintTests(unittest.TestCase):
    def test_same_size_same_mtime_replacement_changes_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.pdf"
            path.write_bytes(b"first")
            before = path.stat()
            first = file_fingerprint(path)
            path.write_bytes(b"other")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertNotEqual(first, file_fingerprint(path))
            self.assertEqual(file_fingerprint(path), hashlib.sha256(b"other").hexdigest())

    def test_change_during_read_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.pdf"
            path.write_bytes(b"first")
            original = os.fstat
            calls = 0

            def changing_stat(fd):
                nonlocal calls
                calls += 1
                if calls == 2:
                    path.write_bytes(b"replacement")
                return original(fd)

            with patch("scan_core.fingerprints.os.fstat", side_effect=changing_stat):
                with self.assertRaises(InputChangedError):
                    file_fingerprint(path)

    def test_canonical_configuration_and_ordered_plans(self):
        @dataclass
        class Plan:
            start: int
            end: int
        self.assertEqual(config_fingerprint({"a": 1, "b": [2]}), config_fingerprint({"b": [2], "a": 1}))
        self.assertEqual(plan_fingerprint([Plan(1, 2)]), plan_fingerprint([{"end": 2, "start": 1}]))
        self.assertNotEqual(plan_fingerprint([Plan(1, 2), Plan(3, 4)]), plan_fingerprint([Plan(3, 4), Plan(1, 2)]))
        with self.assertRaises(ValueError):
            config_fingerprint({"value": float("nan")})

    def test_policy_changes_but_execution_settings_do_not(self):
        config = PipelineConfig()
        first = precheck_policy_fingerprint(config)
        config.workers = 99
        config.output_dir = Path("elsewhere")
        self.assertEqual(first, precheck_policy_fingerprint(config))
        config.policy.recommended_min_pixels += 1
        self.assertNotEqual(first, precheck_policy_fingerprint(config))
        with patch("book_quality.pipeline.PRECHECK_RULES_VERSION", "next"):
            self.assertNotEqual(first, precheck_policy_fingerprint(PipelineConfig()))
        self.assertNotEqual(first, precheck_policy_fingerprint(PipelineConfig(inspection_mode="api_sample")))


class PrecheckCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "book.pdf"
        self.path.write_bytes(b"first")
        self.book = DiscoveredBook(1, self.path.name, self.path, ".pdf", 5, 0.0, True)
        self.store = QualityStore(self.root / "state.db")
        self.store.init_schema()
        self.quality = {"passed": True, "verdict": "pass", "score": 100, "pageCount": 1,
                        "inspectionMode": "full_page", "summary": {}, "pages": [], "issues": []}
        self.decision = evaluate_quality_report(self.quality)
        self.source = file_fingerprint(self.path)
        self.policy = precheck_policy_fingerprint(PipelineConfig())
        self.book_id = self.save()

    def save(self):
        return self.store.upsert_pdf_result(self.book, self.quality, self.decision,
            source_fingerprint=self.source, precheck_policy_fingerprint=self.policy)

    def row(self):
        with closing(self.store.connect()) as conn, conn:
            return conn.execute("SELECT * FROM books WHERE id=?", (self.book_id,)).fetchone()

    def activate(self):
        with closing(self.store.connect()) as conn, conn:
            conn.execute("UPDATE books SET active_run_id='active',status='scanning',last_error='run diagnostic' WHERE id=?", (self.book_id,))

    def test_cache_requires_source_policy_and_versioned_data(self):
        self.assertIsNotNone(self.store.is_up_to_date(self.book.name, 5,
            source_fingerprint=self.source, precheck_policy_fingerprint=self.policy))
        self.assertIsNone(self.store.is_up_to_date(self.book.name, 5,
            source_fingerprint=self.source, precheck_policy_fingerprint="different"))
        self.assertIsNone(self.store.is_up_to_date(self.book.name, 5))
        self.path.write_bytes(b"other")
        self.assertIsNone(self.store.is_up_to_date(self.book.name, 5,
            source_fingerprint=file_fingerprint(self.path), precheck_policy_fingerprint=self.policy))

    def test_active_state_survives_result_error_and_skip(self):
        self.activate()
        self.quality["verdict"] = "reject"
        self.save()
        self.assertEqual(self.row()["status"], "scanning")
        self.store.upsert_pdf_error(self.book, "precheck failure")
        self.store.upsert_skipped_file(self.book)
        self.assertEqual(self.row()["status"], "scanning")
        self.assertEqual(self.row()["active_run_id"], "active")
        self.assertEqual(self.row()["last_error"], "run diagnostic")

    def test_changed_input_during_inspection_rejects_stale_result(self):
        self.activate()
        self.path.write_bytes(b"other")
        with self.assertRaises(InputChangedError):
            self.save()
        row = self.row()
        self.assertEqual(row["input_changed"], 1)
        self.assertEqual(row["source_fingerprint"], self.source)
        self.assertEqual(row["status"], "scanning")

    def test_changed_input_before_precheck_marks_active_run(self):
        self.activate()
        self.path.write_bytes(b"other")
        new_source = file_fingerprint(self.path)
        self.store.is_up_to_date(self.book.name, 5, source_fingerprint=new_source,
                                 precheck_policy_fingerprint=self.policy)
        self.source = new_source
        self.save()
        self.assertEqual(self.row()["input_changed"], 1)
        self.assertEqual(self.row()["status"], "scanning")

    def test_completed_source_change_requeues_but_legacy_done_is_preserved(self):
        with closing(self.store.connect()) as conn, conn:
            conn.execute("UPDATE books SET status='done',source_fingerprint=NULL,output_provenance='legacy_unverified' WHERE id=?", (self.book_id,))
        self.save()
        self.assertEqual(self.row()["status"], "done")
        self.assertEqual(self.row()["output_provenance"], "legacy_unverified")
        self.path.write_bytes(b"other")
        self.source = file_fingerprint(self.path)
        self.save()
        self.assertEqual(self.row()["status"], "pending")

    def test_imported_result_does_not_gain_a_verified_cache_identity(self):
        self.store.upsert_pdf_result(self.book, self.quality, self.decision)
        self.assertIsNone(self.store.is_up_to_date(self.book.name, 5,
            source_fingerprint=self.source, precheck_policy_fingerprint=self.policy))

    def test_pipeline_uses_content_and_policy_cache_without_real_ocr(self):
        config = PipelineConfig(db_path=self.root / "pipeline.db", output_dir=self.root / "out",
                                profiles_json_path=self.root / "profiles.json", workers=1)
        fake_exports = {name: self.root / name for name in
                        ("profilesJson", "profilesMd", "qualityMd", "problemPagesMd")}
        with patch("book_quality.pipeline._worker_full_page_inspect",
                   return_value=(self.quality, False, 0, None, 0.01)) as worker, \
             patch("book_quality.pipeline.export_all_reports", return_value=fake_exports):
            self.assertEqual(run_quality_pipeline(self.path, config).checked_now, 1)
            self.assertEqual(run_quality_pipeline(self.path, config).cached_skipped, 1)
            config.policy = QualityPolicy(min_dpi_warning=150)
            self.assertEqual(run_quality_pipeline(self.path, config).checked_now, 1)
            self.path.write_bytes(b"other")
            self.assertEqual(run_quality_pipeline(self.path, config).checked_now, 1)
            self.assertEqual(worker.call_count, 3)


if __name__ == "__main__":
    unittest.main()
