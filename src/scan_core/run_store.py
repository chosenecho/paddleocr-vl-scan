"""Run ownership, leases and atomic replacement of the current scan plan."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from .models import BookBusyError, LeaseLostError, RunClaim
from .sqlite_db import connect, migrate_runtime_schema


def _now():
    return datetime.now(timezone.utc).isoformat()


def assert_owned_in_transaction(conn, claim: RunClaim, *, check_input=True):
    row = conn.execute("""SELECT r.*, b.active_run_id, b.input_changed,
        b.source_fingerprint AS current_source FROM scan_runs r JOIN books b ON b.id=r.book_id
        WHERE r.run_id=? AND r.book_id=?""", (claim.run_id, claim.book_id)).fetchone()
    if (row is None or row["owner_token"] != claim.owner_token or
        row["active_run_id"] != claim.run_id or row["status"] != "running" or
        row["lease_expires_at"] <= time.time() or
        row["source_fingerprint"] != claim.source_fingerprint or
        row["config_fingerprint"] != claim.config_fingerprint or row["mode"] != claim.mode):
        raise LeaseLostError(f"Run {claim.run_id} lost ownership")
    if check_input and (row["input_changed"] or row["current_source"] != claim.source_fingerprint):
        raise LeaseLostError(f"Run {claim.run_id} input changed")
    return row


def replace_plan_in_transaction(conn, book_id, plans, run_id=None):
    """Replace the whole plan, preserving only identical records of this run."""
    normalized = []
    for plan in plans:
        p = dict(plan)
        idx = int(p["index"])
        start = int(p.get("start_page", p.get("startPage")))
        end = int(p.get("end_page", p.get("endPage")))
        count = int(p.get("page_count", p.get("pageCount", end-start+1)))
        overlap = int(p.get("overlap_leading_pages", p.get("overlapLeadingPages", 0)))
        if start < 1 or end < start or count < 1:
            raise ValueError("Invalid page range")
        key = f"part_{idx:02d}_p{start:04d}-{end:04d}"
        cache = p.get("cacheFingerprint", p.get("cache_fingerprint"))
        normalized.append((idx, key, start, end, count, overlap,
                           p.get("split_reason", p.get("splitReason")),
                           p.get("start_title", p.get("startTitle")), cache))
    if len({p[0] for p in normalized}) != len(normalized):
        raise ValueError("Duplicate chunk index")
    fingerprint = hashlib.sha256(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    old_plan = conn.execute("SELECT plan_fingerprint FROM scan_runs WHERE run_id=?", (run_id,)).fetchone() if run_id else None
    same_plan = bool(old_plan and old_plan[0] == fingerprint)
    old = {r["chunk_index"]: r for r in conn.execute("SELECT * FROM scan_chunks WHERE book_id=?", (book_id,))}
    keep = set()
    for p in normalized:
        r = old.get(p[0])
        if (r is not None and r["run_id"] == run_id and (same_plan or run_id is None) and
            (r["chunk_key"], r["start_page"], r["end_page"], r["page_count"], r["overlap_leading_pages"], r["split_reason"], r["start_title"]) == p[1:-1] and
            (p[-1] is None or r["cache_fingerprint"] == p[-1])):
            keep.add(p[0])
    for idx in old.keys() - keep:
        conn.execute("DELETE FROM scan_pages WHERE book_id=? AND chunk_index=?", (book_id, idx))
        conn.execute("DELETE FROM scan_chunks WHERE book_id=? AND chunk_index=?", (book_id, idx))
    # Orphaned old pages must not survive a new run, even if their chunk was absent.
    if run_id:
        conn.execute("DELETE FROM scan_pages WHERE book_id=? AND (run_id IS NULL OR run_id<>?)", (book_id, run_id))
    for p in normalized:
        if p[0] in keep:
            continue
        conn.execute("""INSERT INTO scan_chunks(book_id,chunk_index,chunk_key,start_page,end_page,page_count,
            overlap_leading_pages,split_reason,start_title,cache_fingerprint,run_id,status,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?)""", (book_id, *p, run_id, _now()))
    conn.execute("""DELETE FROM scan_pages WHERE book_id=? AND NOT EXISTS (
        SELECT 1 FROM scan_chunks c WHERE c.book_id=scan_pages.book_id
        AND c.chunk_index=scan_pages.chunk_index AND c.chunk_key=scan_pages.chunk_key
        AND scan_pages.page_number BETWEEN c.start_page AND c.end_page)""", (book_id,))
    if run_id:
        conn.execute("UPDATE scan_runs SET plan_fingerprint=? WHERE run_id=?", (fingerprint, run_id))
    conn.execute("""UPDATE books SET total_chunks=?,done_chunks=(SELECT COUNT(*) FROM scan_chunks WHERE book_id=? AND status='done'),
        failed_chunks=(SELECT COUNT(*) FROM scan_chunks WHERE book_id=? AND status='failed'),updated_at=? WHERE id=?""",
        (len(normalized), book_id, book_id, _now(), book_id))


def finish_in_transaction(conn, claim, report):
    """Validate and finish on a caller-owned write transaction."""
    assert_owned_in_transaction(conn, claim)
    if claim.mode == "full":
        merge = report.get("merge") or {}
        conn.execute("""UPDATE books SET status='done', output_dir=COALESCE(?,output_dir),
            merged_md_path=COALESCE(?,merged_md_path),total_merged_pages=COALESCE(?,total_merged_pages),
            total_assets=COALESCE(?,total_assets),completed_at=?,updated_at=?,last_error=NULL,
            output_provenance='verified' WHERE id=?""", (report.get("outputDir"),merge.get("documentMd",report.get("mergedMdPath")),
            merge.get("totalMergedPages",report.get("totalMergedPages")),merge.get("totalAssets",report.get("totalAssets")),_now(),_now(),claim.book_id))
    conn.execute("UPDATE scan_runs SET status='done',completed_at=?,lease_expires_at=0,report_json=? WHERE run_id=?",
                 (_now(),json.dumps(report,ensure_ascii=False,default=str),claim.run_id))
    conn.execute("UPDATE books SET active_run_id=NULL WHERE id=? AND active_run_id=?", (claim.book_id,claim.run_id))


class RunStore:
    def __init__(self, db_path, *, lease_seconds=120):
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.db_path = db_path
        self.lease_seconds = float(lease_seconds)
        conn = connect(db_path)
        try:
            migrate_runtime_schema(conn)
        finally:
            conn.close()

    @contextmanager
    def _transaction(self):
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def claim_book(self, book_id, source_fingerprint, config_fingerprint, mode="full", force=False):
        if mode not in {"full", "preview"}:
            raise ValueError("mode must be full or preview")
        with self._transaction() as conn:
            book = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            if book is None:
                raise ValueError(f"Unknown book {book_id}")
            active = conn.execute("SELECT * FROM scan_runs WHERE run_id=?", (book["active_run_id"],)).fetchone()
            now = time.time()
            if conn.execute("SELECT 1 FROM scan_runs WHERE book_id=? AND status='running' AND lease_expires_at>? LIMIT 1", (book_id, now)).fetchone():
                return None
            token = uuid.uuid4().hex
            candidate = None
            if not force and not book["input_changed"]:
                candidate = conn.execute("""SELECT * FROM scan_runs WHERE book_id=? AND mode=?
                    AND source_fingerprint=? AND config_fingerprint=?
                    AND (status='failed' OR (status='running' AND lease_expires_at<=?))
                    ORDER BY rowid DESC LIMIT 1""", (book_id,mode,source_fingerprint,config_fingerprint,now)).fetchone()
            run_id = candidate["run_id"] if candidate else uuid.uuid4().hex
            if candidate:
                conn.execute("UPDATE scan_runs SET status='running',owner_token=?,lease_expires_at=?,completed_at=NULL,last_error=NULL WHERE run_id=?",
                             (token, time.time()+self.lease_seconds, run_id))
            else:
                if active and active["status"] == "running" and active["mode"] == mode:
                    conn.execute("UPDATE scan_runs SET status='superseded',completed_at=? WHERE run_id=?", (_now(), active["run_id"]))
                conn.execute("""INSERT INTO scan_runs(run_id,book_id,mode,source_fingerprint,config_fingerprint,status,
                    owner_token,lease_expires_at,started_at) VALUES(?,?,?,?,?,'running',?,?,?)""",
                    (run_id,book_id,mode,source_fingerprint,config_fingerprint,token,time.time()+self.lease_seconds,_now()))
            conn.execute("""UPDATE books SET active_run_id=?,
                precheck_policy_fingerprint=CASE WHEN source_fingerprint IS NOT ? THEN NULL ELSE precheck_policy_fingerprint END,
                source_fingerprint=?,input_changed=0 WHERE id=?""", (run_id,source_fingerprint,source_fingerprint,book_id))
            return RunClaim(run_id,book_id,token,mode,source_fingerprint,config_fingerprint)

    def renew_lease(self, claim):
        try:
            with self._transaction() as conn:
                assert_owned_in_transaction(conn, claim)
                conn.execute("UPDATE scan_runs SET lease_expires_at=? WHERE run_id=?", (time.time()+self.lease_seconds,claim.run_id))
            return True
        except LeaseLostError:
            return False

    def assert_owned(self, claim):
        with self._transaction() as conn:
            assert_owned_in_transaction(conn, claim)

    def replace_plan(self, claim, plans):
        with self._transaction() as conn:
            assert_owned_in_transaction(conn, claim)
            if claim.mode == "full":
                replace_plan_in_transaction(conn, claim.book_id, plans, claim.run_id)

    def finish_book(self, claim, report):
        with self._transaction() as conn:
            finish_in_transaction(conn, claim, report)

    def complete_book(self, claim, report, page_records):
        """Commit the complete page set and run summary in one ownership transaction."""
        # The root script owns the compatibility schema and page serialization.
        from db import sync_book_scan_state
        with self._transaction() as conn:
            assert_owned_in_transaction(conn, claim)
            if claim.mode == "full":
                book = conn.execute("SELECT file_name FROM books WHERE id=?", (claim.book_id,)).fetchone()
                conn.execute("DELETE FROM scan_pages WHERE book_id=?", (claim.book_id,))
                sync_book_scan_state(self.db_path, book["file_name"], page_records=page_records,
                                     run_claim=claim, _connection=conn)
            finish_in_transaction(conn, claim, report)

    def fail_run(self, claim, error):
        with self._transaction() as conn:
            assert_owned_in_transaction(conn, claim, check_input=False)
            conn.execute("UPDATE scan_runs SET status='failed',completed_at=?,last_error=?,lease_expires_at=0 WHERE run_id=?", (_now(),str(error),claim.run_id))
            if claim.mode == "full":
                conn.execute("UPDATE books SET status='failed',last_error=?,updated_at=? WHERE id=?", (str(error),_now(),claim.book_id))
            # Keep the inactive run association so matching inputs can resume.

    @contextmanager
    def heartbeat(self, claim):
        stopped = threading.Event()
        lost = threading.Event()
        def beat():
            while not stopped.wait(max(0.01, self.lease_seconds / 3)):
                try:
                    if not self.renew_lease(claim):
                        lost.set()
                        break
                except Exception:
                    lost.set()
                    break
        self.assert_owned(claim)
        worker = threading.Thread(target=beat, daemon=True)
        worker.start()
        try:
            yield claim
            if lost.is_set():
                conn = connect(self.db_path)
                try:
                    row = conn.execute("SELECT status,owner_token FROM scan_runs WHERE run_id=?", (claim.run_id,)).fetchone()
                    completed_here = row and row["status"] in {"done", "failed"} and row["owner_token"] == claim.owner_token
                finally:
                    conn.close()
                if not completed_here:
                    raise LeaseLostError(f"Heartbeat lost run {claim.run_id}")
        finally:
            stopped.set()
            worker.join()
