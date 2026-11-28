"""End-to-end local runtime tests: real PDF/ZIP/SQLite, no HTTP or SSH."""
from __future__ import annotations

import io
import json
import multiprocessing
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pymupdf

import db
import main as scanner
from book_quality.config import PipelineConfig
from book_quality.pipeline import precheck_policy_fingerprint
from book_quality.store import QualityStore
from ocr_client import AutoDlOcrClient, ScanClientError
from scan_core.fingerprints import file_fingerprint
from scan_core.models import BookBusyError, LeaseLostError
from scan_core.run_store import RunStore
from scan_core.sqlite_db import connect
from scan_core.staging import RENDER_RULE_VERSION, StageStore, load_stage, stage_render_fingerprint
from splitter import PYMUPDF_LOCK


def quality_report(page_count=1, *, score=100, passed=True, repetition=False):
    issues = ([{"code": "REPETITION_LOOP_DETECTED", "severity": "error",
                "message": "Fake repeated text", "pages": [1]}] if repetition else [])
    return {"passed": passed, "verdict": "pass" if passed else "reject", "score": score,
            "documentType": "native", "pageCount": page_count, "issues": issues,
            "summary": {"pageCount": page_count}, "suggestions": [],
            "pages": [{"pageNumber": number, "charCount": 60, "imageCount": 0,
                       "isEmpty": False, "hasRepetitionLoop": repetition,
                       "hasBrokenMarkdown": False, "avgLayoutScore": 0.95,
                       "issues": [issue["code"] for issue in issues]}
                      for number in range(1, page_count + 1)]}


class FakeAutoDlClient(AutoDlOcrClient):
    """Exercise the actual AutoDL dispatch seam while replacing transport only."""
    def __init__(self):
        super().__init__(base_url="http://fixture.invalid", md_images="none")
        self.calls = []
        self.fail_once_at = None
        self.fail_call_numbers = set()
        self.reports = []
        self.on_process = None

    def health(self, url=None):
        return {"status": "ok", "model": "fake-model", "version": "test-v1"}

    def inspect_pdf_quality(self, pdf_path):
        with PYMUPDF_LOCK, pymupdf.open(pdf_path) as document:
            report = quality_report(len(document))
        report["recommendedOcrPayload"] = {}
        return report

    def process_chunk_to_zip(self, chunk_pdf, save_zip_path, *, optional_payload=None,
                             global_start_page=1, source_page_offset=0,
                             chunk_page_count=None, **kwargs):
        call = {"start": global_start_page, "payload": dict(optional_payload or {}),
                "remote_stage": kwargs.get("remote_stage"), "zip": Path(save_zip_path)}
        self.calls.append(call)
        number = len(self.calls)
        if self.on_process:
            self.on_process(call)
        if global_start_page == self.fail_once_at or number in self.fail_call_numbers:
            self.fail_once_at = None
            raise ScanClientError("fixture chunk failure")
        with PYMUPDF_LOCK, pymupdf.open(chunk_pdf) as document:
            count = chunk_page_count or len(document)
        report = quality_report(count, **(self.reports.pop(0) if self.reports else {}))
        target = Path(save_zip_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w") as archive:
            for index in range(count):
                archive.writestr(f"doc_{index}.md",
                    f"Page {global_start_page + index}; fake response {number}. "
                    "Complete prose ending with a period.\n")
            archive.writestr("quality_report.json", json.dumps(report))
        bw = {"staged": False, "uploadBinaryBytes": 100, "rawPdfBytes": 200,
              "savedPct": 50.0, "downloadHttpBytes": target.stat().st_size,
              "localCroppedImages": 0, "serverImages": 0,
              "elapsedSec": 0.01, "pagesPerSec": 100.0}
        return f"fake-job-{number}", report, bw


def _hold_publication_lock(root, entered, release):
    """Spawn target: use the actual OS file lock from a separate interpreter."""
    with scanner._publication_lock(Path(root)):
        entered.set()
        if not release.wait(20):
            raise RuntimeError("Publication lock test timed out waiting for release")


class ResumeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf = self.root / "book.pdf"
        self.output = self.root / "output"
        self.db_path = self.root / "state.db"
        self.write_pdf("Original")
        QualityStore(self.db_path).init_schema()
        with closing(db.init_db(self.db_path)) as conn, conn:
            conn.execute("""INSERT INTO books
                (id,file_name,file_path,file_ext,file_size_bytes,file_size_mb,status,
                 page_count,pre_passed,pre_verdict,pre_score,document_type,
                 pre_checked_at,inspection_mode,source_fingerprint,created_at,updated_at)
                VALUES(1,?,?,'.pdf',?,0,'pending',3,1,'pass',100,'native',
                       'checked','full_page',?,'now','now')""",
                (self.pdf.name, str(self.pdf), self.pdf.stat().st_size, file_fingerprint(self.pdf)))
        self.client = FakeAutoDlClient()
        self.cleanup = self.enterContext(patch("main._cleanup_remote_stage_async"))
        # Never permit a fallback transport to issue a real request.
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected HTTP in local integration test")))
        self.enterContext(redirect_stdout(io.StringIO()))

    def write_pdf(self, title):
        with PYMUPDF_LOCK, pymupdf.open() as document:
            for number in range(1, 4):
                page = document.new_page()
                page.insert_text((72, 72), f"{title} page {number}. A complete test sentence.")
            document.save(self.pdf)

    def rows(self, sql, params=()):
        with closing(connect(self.db_path)) as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def scan(self, **overrides):
        options = dict(db_path=self.db_path,
                       book_profile=db.get_book_ocr_profile(self.db_path, self.pdf.name),
                       max_pages=2, chunk_workers=1, chunk_retries=0,
                       auto_export_index=False)
        options.update(overrides)
        return scanner.scan_single_pdf(self.client, self.pdf, self.output, **options)

    def assert_completed(self):
        self.assertEqual(self.rows("SELECT status FROM books")[0]["status"], "done")
        self.assertTrue((self.output / "document.md").is_file())
        self.assertEqual(len(self.rows("SELECT * FROM scan_pages")), 3)

    def test_preview_preserves_full_outputs_database_and_staging(self):
        self.scan()
        self.assert_completed()
        old_document = (self.output / "document.md").read_bytes()
        book_before = self.rows("SELECT status,output_dir,merged_md_path,total_chunks,done_chunks,failed_chunks,completed_at FROM books")
        chunks_before = self.rows("SELECT * FROM scan_chunks ORDER BY chunk_index")
        pages_before = self.rows("SELECT * FROM scan_pages ORDER BY page_number")
        self.cleanup.reset_mock()
        self.scan(page_range=(2, 2))
        self.assertEqual((self.output / "document.md").read_bytes(), old_document)
        self.assertEqual(self.rows("SELECT status,output_dir,merged_md_path,total_chunks,done_chunks,failed_chunks,completed_at FROM books"), book_before)
        self.assertEqual(self.rows("SELECT * FROM scan_chunks ORDER BY chunk_index"), chunks_before)
        self.assertEqual(self.rows("SELECT * FROM scan_pages ORDER BY page_number"), pages_before)
        self.assertTrue(list((self.output / "previews").rglob("document.md")))
        self.cleanup.assert_not_called()
        self.assertEqual(self.rows("SELECT mode,status FROM scan_runs ORDER BY started_at")[-1],
                         {"mode": "preview", "status": "done"})

    def test_completed_identical_input_skips_but_effective_parameter_change_rescans(self):
        self.scan()
        self.assert_completed()
        calls = len(self.client.calls)
        self.scan(chunk_workers=3)
        self.assertEqual(len(self.client.calls), calls)
        self.scan(cli_extra_payload={"temperature": 0.2})
        self.assertEqual(len(self.client.calls), calls + 2)
        self.assert_completed()
        self.assertTrue(all(call["payload"]["temperature"] == 0.2 for call in self.client.calls[-2:]))
        self.assertEqual(len(self.rows("SELECT * FROM scan_runs WHERE mode='full'")), 2)

    def test_source_content_change_requires_a_new_run(self):
        self.scan()
        first_run = self.rows("SELECT run_id FROM scan_runs")[0]["run_id"]
        self.write_pdf("Replacement")
        self.scan()
        self.assertEqual(len(self.client.calls), 4)
        self.assert_completed()
        runs = self.rows("SELECT run_id,source_fingerprint FROM scan_runs")
        self.assertEqual(len(runs), 2)
        self.assertTrue(any(row["run_id"] != first_run for row in runs))
        self.assertEqual(len({row["source_fingerprint"] for row in runs}), 2)

    def test_chunk_failure_resumes_same_run_and_reuses_done_zip(self):
        self.client.fail_once_at = 3
        with self.assertRaisesRegex(ScanClientError, "fixture chunk failure"):
            self.scan()
        first_run = self.rows("SELECT run_id FROM scan_runs")[0]["run_id"]
        self.assertEqual([call["start"] for call in self.client.calls], [1, 3])
        self.assertEqual(self.rows("SELECT status FROM scan_chunks ORDER BY chunk_index")[0]["status"], "done")
        self.scan()
        self.assertEqual([call["start"] for call in self.client.calls], [1, 3, 3])
        self.assertEqual(self.rows("SELECT run_id FROM scan_runs"), [{"run_id": first_run}])
        self.assert_completed()
        self.assertEqual({row["run_id"] for row in self.rows("SELECT run_id FROM scan_chunks")}, {first_run})

    def test_autodl_repetition_retries_once_and_keeps_first_when_worse(self):
        self.client.reports = [{"passed": False, "score": 50, "repetition": True},
                               {"passed": False, "score": 20, "repetition": True}]
        report = self.scan(max_pages=3)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(self.client.calls[1]["payload"]["repetitionPenalty"], 1.2)
        self.assertEqual(self.client.calls[1]["payload"]["temperature"], 0.1)
        self.assertIn("fake response 1", (self.output / "document.md").read_text(encoding="utf-8"))
        self.assertEqual(report["chunks"][0]["ocrQualitySummary"]["score"], 50)
        self.assertEqual(report["chunks"][0]["retryCount"], 1)

    def test_autodl_repetition_uses_better_retry(self):
        self.client.reports = [{"passed": False, "score": 50, "repetition": True},
                               {"passed": True, "score": 90}]
        report = self.scan(max_pages=3)
        self.assertEqual(len(self.client.calls), 2)
        self.assertIn("fake response 2", (self.output / "document.md").read_text(encoding="utf-8"))
        self.assertEqual(report["chunks"][0]["ocrQualitySummary"]["score"], 90)
        self.assertEqual(report["chunks"][0]["submittedPayload"]["repetitionPenalty"], 1.2)

    def test_failed_quality_retry_preserves_first_valid_zip(self):
        self.client.reports = [{"passed": False, "score": 50, "repetition": True}]
        self.client.fail_call_numbers = {2}
        report = self.scan(max_pages=3)
        self.assertEqual(len(self.client.calls), 2)
        self.assertIn("fake response 1", (self.output / "document.md").read_text(encoding="utf-8"))
        self.assertEqual(report["chunks"][0]["ocrQualitySummary"]["score"], 50)
        self.assert_completed()

    def test_disabled_repetition_retry_performs_one_call(self):
        self.client.reports = [{"passed": False, "score": 50, "repetition": True}]
        self.scan(max_pages=3, auto_retry_repetition=False)
        self.assertEqual(len(self.client.calls), 1)

    def test_source_changes_after_merge_block_publishing_and_cleanup(self):
        self.scan()
        previous = (self.output / "document.md").read_bytes()
        self.cleanup.reset_mock()
        original_merge = scanner.merge_chunk_results

        def mutate_after_merge(*args, **kwargs):
            result = original_merge(*args, **kwargs)
            self.write_pdf("Changed while scanning")
            return result

        with patch("main.merge_chunk_results", side_effect=mutate_after_merge):
            with self.assertRaises((ScanClientError, LeaseLostError, RuntimeError)):
                self.scan(force=True)
        self.assertEqual((self.output / "document.md").read_bytes(), previous)
        self.cleanup.assert_not_called()
        self.assertNotEqual(self.rows("SELECT status FROM books")[0]["status"], "done")
        self.assertEqual(self.rows("SELECT input_changed FROM books")[0]["input_changed"], 1)

    def make_ready_stage(self, hi_res_pages=()):
        """Publish a real v2 marker through the production stage lifecycle."""
        stage_dir = self.root / "staged"
        fingerprint = stage_render_fingerprint(
            render_dpi=self.client.render_dpi, max_long_edge=self.client.max_long_edge,
            jpeg_quality=self.client.jpeg_quality, grayscale=self.client.grayscale,
            hi_res_pages=hi_res_pages, book_min_pixels=False)
        store = StageStore(self.db_path)
        claim = store.claim(1, file_fingerprint(self.pdf), fingerprint, self.client.base_url,
                            "/root/autodl-tmp/integration-stage", stage_dir, ssh_host="fixture-node")
        self.assertIsNotNone(claim)
        store.ready(claim, {"sshHost": "fixture-node", "pageCount": 3,
                            "dims": {str(n): [1272, 1800] for n in range(1, 4)},
                            "renderRuleVersion": RENDER_RULE_VERSION,
                            "renderDpi": self.client.render_dpi,
                            "maxLongEdge": self.client.max_long_edge,
                            "jpegQuality": self.client.jpeg_quality,
                            "grayscale": self.client.grayscale,
                            "hiResPages": list(hi_res_pages), "bookMinPixels": False})
        with closing(connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE books SET source_fingerprint=?,precheck_policy_fingerprint=?,input_changed=0 WHERE id=1",
                         (file_fingerprint(self.pdf), precheck_policy_fingerprint(PipelineConfig())))
        self.assertIsNotNone(load_stage(stage_dir, 1, file_fingerprint(self.pdf), fingerprint))
        self.assertEqual(self.rows("SELECT status FROM stage_artifacts WHERE stage_id=?", (claim["stage_id"],)),
                         [{"status": "ready"}])
        return stage_dir, claim["stage_id"]

    def test_stage_selection_uses_actual_chunk_rendering_and_retains_partial_matches(self):
        stage_dir, ordinary_id = self.make_ready_stage()
        self.scan(stage_dir=stage_dir)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual([call["remote_stage"]["stageId"] for call in self.client.calls],
                         [ordinary_id, ordinary_id])
        self.assertEqual(self.client.calls[0]["remote_stage"]["_compatibleChunkIndices"], [1, 2])
        self.client.calls.clear()
        self.scan(force=True, stage_dir=stage_dir, cli_extra_payload={"minPixels": 602112})
        self.assertTrue(all(call["payload"]["minPixels"] == 602112 for call in self.client.calls))
        self.assertEqual([call["remote_stage"] for call in self.client.calls], [None, None])
        self.client.calls.clear()
        # The marker's first page was rendered at enhanced resolution, while
        # actual OCR requests normal resolution throughout. Only chunk two fits.
        stage_dir, partial_id = self.make_ready_stage(hi_res_pages=(1,))
        self.scan(force=True, stage_dir=stage_dir)
        self.assertEqual([call["start"] for call in self.client.calls], [1, 3])
        self.assertIsNone(self.client.calls[0]["remote_stage"])
        self.assertEqual(self.client.calls[1]["remote_stage"]["stageId"], partial_id)
        self.assertEqual(self.client.calls[1]["remote_stage"]["_compatibleChunkIndices"], [2])
        self.assert_completed()

    def test_stage_is_disabled_when_precheck_source_policy_or_input_is_untrusted(self):
        stage_dir, stage_id = self.make_ready_stage()
        for field, value in (("source_fingerprint", "outdated-source"),
                             ("precheck_policy_fingerprint", None), ("input_changed", 1)):
            with self.subTest(field=field):
                with closing(connect(self.db_path)) as conn, conn:
                    conn.execute("UPDATE books SET source_fingerprint=?,precheck_policy_fingerprint=?,input_changed=0 WHERE id=1",
                                 (file_fingerprint(self.pdf), precheck_policy_fingerprint(PipelineConfig())))
                    conn.execute(f"UPDATE books SET {field}=? WHERE id=1", (value,))
                self.client.calls.clear()
                self.scan(force=True, stage_dir=stage_dir)
                self.assertEqual([call["remote_stage"] for call in self.client.calls], [None, None])
                self.assertEqual(self.rows("SELECT status FROM stage_artifacts WHERE stage_id=?", (stage_id,)),
                                 [{"status": "ready"}])
                self.assert_completed()

    def test_source_change_inside_publication_before_commit_rolls_back_installed_files(self):
        self.scan()
        before = self.published_bytes()
        self.cleanup.reset_mock()
        publish = scanner._publish_run_output
        installed = []

        @contextmanager
        def mutate_after_install(*args, **kwargs):
            with publish(*args, **kwargs):
                installed.append((self.output / "document.md").read_bytes())
                self.write_pdf("Changed after filesystem installation")
                yield

        with patch("main._publish_run_output", mutate_after_install):
            with self.assertRaisesRegex(ScanClientError, "input changed"):
                self.scan(force=True)
        self.assertEqual(len(installed), 1)
        self.assertNotEqual(installed[0], before["document.md"])
        self.assertEqual(self.published_bytes(), before)
        self.assertEqual(self.rows("SELECT input_changed FROM books"), [{"input_changed": 1}])
        self.assertFalse((self.output / ".publish.json").exists())
        self.assertEqual(len(self.rows("SELECT * FROM scan_runs WHERE status='done'")), 1)
        self.cleanup.assert_not_called()

    def test_postcommit_cleanup_and_export_errors_keep_successful_result_done(self):
        self.cleanup.side_effect = OSError("fixture cleanup scheduling failed")
        with patch("main.export_low_quality_pages_index", side_effect=OSError("fixture export failed")) as export, \
             redirect_stderr(io.StringIO()) as diagnostics:
            report = self.scan(auto_export_index=True)
        self.assert_completed()
        self.assertTrue(report["runId"])
        self.assertEqual(self.rows("SELECT status FROM scan_runs"), [{"status": "done"}])
        self.cleanup.assert_called_once()
        export.assert_called_once()
        self.assertIn("fixture cleanup scheduling failed", diagnostics.getvalue())
        self.assertIn("fixture export failed", diagnostics.getvalue())
        persisted = json.loads((self.output / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["runId"], report["runId"])
        self.assertFalse((self.output / ".publish.json").exists())

    def published_bytes(self):
        """Observe the user's publication, without depending on run internals."""
        result = {}
        for name in ("document.md", "pages", "imgs", "overlap", "report.json"):
            path = self.output / name
            if path.is_file():
                result[name] = path.read_bytes()
            elif path.is_dir():
                result[name + "/"] = b""
                for child in path.rglob("*"):
                    if child.is_file():
                        result[child.relative_to(self.output).as_posix()] = child.read_bytes()
        return result

    def test_publication_database_abort_restores_previous_outputs_and_rolls_back_pages(self):
        self.scan()
        before = self.published_bytes()
        old_run = self.rows("SELECT run_id FROM scan_runs")[0]["run_id"]
        self.cleanup.reset_mock()
        with closing(connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TRIGGER abort_scan_completion BEFORE UPDATE OF status ON scan_runs
                WHEN NEW.status = 'done'
                BEGIN SELECT RAISE(ABORT, 'fixture completion abort'); END""")
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture completion abort"):
                self.scan(force=True)
        finally:
            with closing(connect(self.db_path)) as conn, conn:
                conn.execute("DROP TRIGGER abort_scan_completion")
        self.assertEqual(self.published_bytes(), before)
        runs = self.rows("SELECT run_id,status FROM scan_runs")
        self.assertEqual(len(runs), 2)
        self.assertEqual([row["status"] for row in runs if row["run_id"] != old_run], ["failed"])
        self.assertTrue(all(row["run_id"] == old_run for row in self.rows("SELECT run_id FROM scan_pages")))
        self.assertFalse((self.output / ".publish.json").exists())
        self.assertFalse(list((self.output / "runs").rglob(".publish-backup")))
        self.cleanup.assert_not_called()

    def test_second_publication_replace_failure_restores_old_tree_and_next_success_removes_stale_assets(self):
        self.scan()
        for directory in ("imgs", "overlap"):
            target = self.output / directory / "old-only.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("Previous published asset", encoding="utf-8")
        before = self.published_bytes()
        original_replace = Path.replace
        injected = []

        def fail_install_pages(path, target):
            if path.parent.name == ".publish-prepared" and path.name == "pages" and not injected:
                injected.append(True)
                raise OSError("fixture second-file publication failure")
            return original_replace(path, target)

        self.cleanup.reset_mock()
        with patch.object(Path, "replace", fail_install_pages):
            with self.assertRaisesRegex(OSError, "fixture second-file publication failure"):
                self.scan(force=True)
        self.assertEqual(injected, [True])
        self.assertEqual(self.published_bytes(), before)
        self.assertFalse((self.output / ".publish.json").exists())
        self.cleanup.assert_not_called()
        self.scan(force=True)
        self.assert_completed()
        self.assertFalse((self.output / "imgs" / "old-only.txt").exists())
        self.assertFalse((self.output / "overlap" / "old-only.txt").exists())
        self.assertFalse(list((self.output / "runs").rglob(".publish-backup")))
        self.assertFalse(list((self.output / "runs").rglob(".publish-prepared")))

    def assert_interrupted_publication_recovers(self, committed):
        self.scan()
        before = self.published_bytes()
        if committed:
            run_id = self.rows("SELECT run_id FROM scan_runs")[0]["run_id"]
        else:
            claim = RunStore(self.db_path).claim_book(1, file_fingerprint(self.pdf), "recovery-test", force=True)
            run_id = claim.run_id
        attempt = self.output / "runs" / run_id / "attempts" / "interrupted-owner"
        backup = attempt / ".publish-backup"
        prepared = attempt / ".publish-prepared"
        backup.mkdir(parents=True)
        prepared.mkdir()
        (prepared / "unused.txt").write_text("Uninstalled artifact", encoding="utf-8")
        (self.output / "document.md").replace(backup / "document.md")
        new_document = b"A newly installed document before the process stopped.\n"
        (self.output / "document.md").write_bytes(new_document)
        journal = {"runId": run_id, "ownerToken": "interrupted-owner",
                   "attempt": str(attempt.relative_to(self.output)), "state": "prepared",
                   "installed": ["document.md"], "inProgress": None,
                   "originals": {"document.md": True}}
        (self.output / ".publish.json").write_text(json.dumps(journal), encoding="utf-8")
        scanner._recover_publication(self.output, self.db_path)
        expected = {**before, "document.md": new_document} if committed else before
        self.assertEqual(self.published_bytes(), expected)
        self.assertFalse((self.output / ".publish.json").exists())
        self.assertFalse(backup.exists())
        self.assertFalse(prepared.exists())
        # A restart can execute recovery repeatedly after either outcome.
        scanner._recover_publication(self.output, self.db_path)
        self.assertEqual(self.published_bytes(), expected)

    def test_interrupted_publication_before_database_commit_restores_original(self):
        self.assert_interrupted_publication_recovers(committed=False)

    def test_interrupted_publication_after_database_commit_retains_new_output(self):
        self.assert_interrupted_publication_recovers(committed=True)

    def test_cross_process_publication_lock_fences_owner_replaced_while_waiting(self):
        self.scan()
        before = self.published_bytes()
        store = RunStore(self.db_path)
        old = store.claim_book(1, file_fingerprint(self.pdf), "old-publication", force=True)
        old_attempt = self.output / "runs" / old.run_id / "attempts" / old.owner_token
        old_attempt.mkdir(parents=True)
        (old_attempt / "document.md").write_text("Stale owner output", encoding="utf-8")
        context = multiprocessing.get_context("spawn")
        entered, release = context.Event(), context.Event()
        holder = context.Process(target=_hold_publication_lock,
                                 args=(str(self.output), entered, release))
        holder.start()
        waiting = threading.Event()
        actual_lock = scanner._publication_lock

        def announce_lock(root):
            waiting.set()
            return actual_lock(root)

        def stale_publication():
            with scanner._publish_run_output(self.output, old_attempt, old.run_id, self.db_path, old):
                raise AssertionError("Stale claim entered publication")

        try:
            self.assertTrue(entered.wait(10), "Child did not acquire the OS publication lock")
            with ThreadPoolExecutor(max_workers=1) as pool:
                with patch("main._publication_lock", side_effect=announce_lock):
                    future = pool.submit(stale_publication)
                    try:
                        self.assertTrue(waiting.wait(5))
                        with self.assertRaises(TimeoutError):
                            future.result(timeout=0.2)
                        with closing(connect(self.db_path)) as conn, conn:
                            conn.execute("UPDATE scan_runs SET lease_expires_at=0 WHERE run_id=?", (old.run_id,))
                        new = store.claim_book(1, file_fingerprint(self.pdf), "new-publication", force=True)
                        self.assertIsNotNone(new)
                        new_attempt = self.output / "runs" / new.run_id / "attempts" / new.owner_token
                        new_attempt.mkdir(parents=True)
                        # This journal belongs to the new owner; the stale owner
                        # must be fenced before it can recover or overwrite it.
                        journal = {"runId": new.run_id, "ownerToken": new.owner_token,
                                   "attempt": str(new_attempt.relative_to(self.output)),
                                   "state": "prepared", "installed": [], "inProgress": None,
                                   "originals": {}}
                        journal_path = self.output / ".publish.json"
                        sentinel = json.dumps(journal).encode("utf-8")
                        journal_path.write_bytes(sentinel)
                    finally:
                        release.set()
                    with self.assertRaises(LeaseLostError):
                        future.result(timeout=10)
            self.assertEqual(journal_path.read_bytes(), sentinel)
            self.assertEqual(self.published_bytes(), before)
            self.assertFalse((old_attempt / ".publish-backup").exists())
            self.assertEqual(self.rows("SELECT active_run_id FROM books")[0]["active_run_id"], new.run_id)
            scanner._recover_publication(self.output, self.db_path, new)
            self.assertFalse(journal_path.exists())
        finally:
            release.set()
            holder.join(timeout=5)
            if holder.is_alive():
                holder.terminate()
                holder.join(timeout=5)
        self.assertEqual(holder.exitcode, 0)

    def test_live_claim_blocks_second_scan_without_corrupting_first(self):
        entered = threading.Event()
        release = threading.Event()

        def block_first(call):
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise AssertionError("Test failed to release fake OCR")

        self.client.on_process = block_first
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.scan)
            try:
                self.assertTrue(entered.wait(10), "First scan did not enter fake OCR")
                before = self.rows("SELECT run_id,owner_token,status FROM scan_runs")
                try:
                    result = self.scan()
                except (BookBusyError, ScanClientError) as exc:
                    self.assertRegex(str(exc).lower(), "busy|active|owned|claim|running|占用|认领|运行")
                else:
                    self.assertTrue(result.get("busy") or result.get("skipped"), result)
                self.assertEqual(self.rows("SELECT run_id,owner_token,status FROM scan_runs"), before)
            finally:
                release.set()
            first.result(timeout=15)
        self.assert_completed()
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(len(self.rows("SELECT * FROM scan_runs")), 1)


if __name__ == "__main__":
    unittest.main()
