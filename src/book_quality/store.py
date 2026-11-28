from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from scan_core.fingerprints import InputChangedError, file_fingerprint
from scan_core.sqlite_db import connect, migrate_runtime_schema

from book_quality.config import LOW_DPI_ISSUE_CODES, SEVERE_ISSUE_CODES, UNWARP_ISSUE_CODES
from book_quality.discovery import DiscoveredBook
from book_quality.page_ranges import format_page_ranges
from book_quality.rules import QualityDecision, compute_effective_payload

DEFAULT_DB_PATH = Path("scan_state.db")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS books (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_index                INTEGER,
    file_name                   TEXT NOT NULL UNIQUE,
    file_path                   TEXT NOT NULL,
    file_ext                    TEXT NOT NULL,
    file_size_bytes             INTEGER NOT NULL,
    file_size_mb                REAL NOT NULL,

    status                      TEXT NOT NULL DEFAULT 'pending',
    skip_reason                 TEXT,

    page_count                  INTEGER,
    has_toc                     INTEGER NOT NULL DEFAULT 0,
    toc_entries                 INTEGER NOT NULL DEFAULT 0,

    pre_passed                  INTEGER,
    pre_verdict                 TEXT,
    pre_score                   INTEGER,
    document_type               TEXT,
    is_encrypted                INTEGER,
    inspection_mode             TEXT NOT NULL DEFAULT 'api_sample',
    sampled_pages               INTEGER,
    native_pages                INTEGER,
    scanned_pages               INTEGER,
    hybrid_pages                INTEGER,
    blank_pages                 INTEGER,
    clean_pages                 INTEGER,
    warn_pages                  INTEGER,
    severe_pages                INTEGER,
    problem_pages               INTEGER,
    problem_page_ratio          REAL,
    problem_page_ranges         TEXT,
    blank_page_ratio            REAL,
    avg_garbled_ratio           REAL,
    min_effective_dpi           REAL,
    avg_sharpness_score         REAL,
    min_sharpness_score         REAL,
    min_contrast                REAL,
    pre_elapsed_sec             REAL,
    pre_checked_at              TEXT,

    is_flagged                  INTEGER NOT NULL DEFAULT 0,
    tags_json                   TEXT NOT NULL DEFAULT '[]',
    use_doc_orientation_classify INTEGER NOT NULL DEFAULT 1,
    use_doc_unwarping           INTEGER NOT NULL DEFAULT 0,
    min_pixels                  INTEGER,
    max_pixels                  INTEGER,
    visual_ocr_only             INTEGER NOT NULL DEFAULT 0,
    extra_ocr_payload_json      TEXT NOT NULL DEFAULT '{}',
    effective_ocr_payload_json  TEXT NOT NULL DEFAULT '{}',
    notes                       TEXT,

    output_dir                  TEXT,
    merged_md_path              TEXT,
    total_chunks                INTEGER NOT NULL DEFAULT 0,
    done_chunks                 INTEGER NOT NULL DEFAULT 0,
    failed_chunks               INTEGER NOT NULL DEFAULT 0,
    total_merged_pages          INTEGER,
    total_assets                INTEGER,
    last_error                  TEXT,
    started_at                  TEXT,
    completed_at                TEXT,

    created_at                  TEXT NOT NULL,
    updated_at                  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS book_precheck_issues (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id             INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    code                TEXT NOT NULL,
    severity            TEXT NOT NULL,
    message             TEXT,
    affected_pages_json TEXT NOT NULL DEFAULT '[]',
    is_page_limit_only  INTEGER NOT NULL DEFAULT 0,
    UNIQUE(book_id, code)
);

CREATE TABLE IF NOT EXISTS book_sampled_pages (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id              INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    page_number          INTEGER NOT NULL,
    page_type            TEXT,
    page_verdict         TEXT,
    has_issues           INTEGER NOT NULL DEFAULT 0,
    need_unwarp          INTEGER NOT NULL DEFAULT 0,
    need_min_pixels      INTEGER NOT NULL DEFAULT 0,
    visual_ocr_only      INTEGER NOT NULL DEFAULT 0,
    width_pt             REAL,
    height_pt            REAL,
    text_char_count      INTEGER,
    garbled_ratio        REAL,
    image_count          INTEGER,
    image_coverage_ratio REAL,
    effective_dpi        REAL,
    is_blank             INTEGER,
    sharpness_score      REAL,
    contrast             REAL,
    mean_brightness      REAL,
    issues_json          TEXT NOT NULL DEFAULT '[]',
    UNIQUE(book_id, page_number)
);

CREATE TABLE IF NOT EXISTS scan_chunks (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id               INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chunk_index           INTEGER NOT NULL,
    chunk_key             TEXT NOT NULL,
    start_page            INTEGER NOT NULL,
    end_page              INTEGER NOT NULL,
    page_count            INTEGER NOT NULL,
    overlap_leading_pages INTEGER NOT NULL DEFAULT 0,
    split_reason          TEXT,
    start_title           TEXT,
    chunk_pdf_path        TEXT,

    status                TEXT NOT NULL DEFAULT 'pending',
    job_id                TEXT,
    model                 TEXT,
    submitted_payload_json TEXT,
    zip_path              TEXT,

    ocr_passed            INTEGER,
    ocr_verdict           TEXT,
    ocr_score             INTEGER,
    ocr_issues_json       TEXT,
    ocr_quality_json      TEXT,

    retry_count           INTEGER NOT NULL DEFAULT 0,
    error_msg             TEXT,
    submitted_at          TEXT,
    completed_at          TEXT,
    updated_at            TEXT NOT NULL,
    UNIQUE(book_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS scan_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER REFERENCES books(id) ON DELETE CASCADE,
    chunk_id    INTEGER REFERENCES scan_chunks(id) ON DELETE CASCADE,
    event_type  TEXT NOT NULL,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_books_status ON books(status);
CREATE INDEX IF NOT EXISTS idx_books_flagged ON books(is_flagged);
CREATE INDEX IF NOT EXISTS idx_books_score ON books(pre_score);
CREATE INDEX IF NOT EXISTS idx_issues_code ON book_precheck_issues(code);
CREATE INDEX IF NOT EXISTS idx_issues_book ON book_precheck_issues(book_id);
CREATE INDEX IF NOT EXISTS idx_sampled_book ON book_sampled_pages(book_id);
CREATE INDEX IF NOT EXISTS idx_chunks_book_status ON scan_chunks(book_id, status);
CREATE INDEX IF NOT EXISTS idx_events_book ON scan_events(book_id);

CREATE VIEW IF NOT EXISTS v_flagged_books AS
SELECT
    b.id,
    b.source_index,
    b.file_name,
    b.status,
    b.pre_score,
    b.document_type,
    b.page_count,
    b.has_toc,
    b.use_doc_unwarping,
    b.min_pixels,
    b.visual_ocr_only,
    b.min_effective_dpi,
    b.min_sharpness_score,
    b.min_contrast,
    GROUP_CONCAT(i.code, ', ') AS non_page_issues,
    b.notes
FROM books b
LEFT JOIN book_precheck_issues i
    ON i.book_id = b.id AND i.is_page_limit_only = 0
WHERE b.is_flagged = 1
GROUP BY b.id
ORDER BY
    (b.use_doc_unwarping + CASE WHEN b.min_pixels IS NOT NULL THEN 1 ELSE 0 END) DESC,
    b.use_doc_unwarping DESC,
    b.pre_score ASC,
    b.source_index ASC;

CREATE VIEW IF NOT EXISTS v_scan_progress AS
SELECT
    status,
    COUNT(*) AS book_count,
    SUM(CASE WHEN is_flagged = 1 THEN 1 ELSE 0 END) AS flagged_count,
    COALESCE(SUM(page_count), 0) AS total_pages,
    COALESCE(SUM(total_chunks), 0) AS total_chunks,
    COALESCE(SUM(done_chunks), 0) AS done_chunks,
    COALESCE(SUM(failed_chunks), 0) AS failed_chunks
FROM books
GROUP BY status;
"""


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


class QualityStore:
    """SQLite state store for the standalone book quality pipeline."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)

    def connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        return connect(self.db_path)

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            self._migrate_schema(conn)
            conn.commit()
            migrate_runtime_schema(conn)
        finally:
            conn.close()

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Idempotently add new page-level columns, indexes, and views to existing databases."""
        book_cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)")}
        book_migrations = [
            ("inspection_mode", "TEXT NOT NULL DEFAULT 'api_sample'"),
            ("clean_pages", "INTEGER"),
            ("warn_pages", "INTEGER"),
            ("severe_pages", "INTEGER"),
            ("problem_pages", "INTEGER"),
            ("problem_page_ratio", "REAL"),
            ("problem_page_ranges", "TEXT"),
        ]
        for col, col_def in book_migrations:
            if col not in book_cols:
                conn.execute(f"ALTER TABLE books ADD COLUMN {col} {col_def}")

        page_cols = {r["name"] for r in conn.execute("PRAGMA table_info(book_sampled_pages)")}
        page_migrations = [
            ("page_verdict", "TEXT"),
            ("has_issues", "INTEGER NOT NULL DEFAULT 0"),
            ("need_unwarp", "INTEGER NOT NULL DEFAULT 0"),
            ("need_min_pixels", "INTEGER NOT NULL DEFAULT 0"),
            ("visual_ocr_only", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col, col_def in page_migrations:
            if col not in page_cols:
                conn.execute(f"ALTER TABLE book_sampled_pages ADD COLUMN {col} {col_def}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sampled_book_issues "
            "ON book_sampled_pages(book_id, has_issues, page_number)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sampled_book_verdict "
            "ON book_sampled_pages(book_id, page_verdict, page_number)"
        )
        conn.execute("DROP VIEW IF EXISTS v_problem_pages")
        conn.execute(
            """
            CREATE VIEW v_problem_pages AS
            SELECT
                p.book_id,
                b.file_name,
                b.page_count,
                p.page_number,
                p.page_type,
                p.page_verdict,
                p.effective_dpi,
                p.sharpness_score,
                p.contrast,
                p.mean_brightness,
                p.garbled_ratio,
                p.need_unwarp,
                p.need_min_pixels,
                p.visual_ocr_only,
                p.issues_json
            FROM book_sampled_pages p
            JOIN books b ON b.id = p.book_id
            WHERE p.has_issues = 1
            ORDER BY p.book_id ASC, p.page_number ASC
            """
        )

    def is_up_to_date(
        self, file_name: str, file_size_bytes: int, *,
        source_fingerprint: str | None = None,
        precheck_policy_fingerprint: str | None = None,
        required_mode: str | None = None,
    ) -> sqlite3.Row | None:
        """Only content- and policy-verified prechecks are reusable."""
        conn = self.connect()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM books WHERE file_name = ?", (file_name,)).fetchone()
                if row is None:
                    return None
                if source_fingerprint and row["source_fingerprint"] != source_fingerprint:
                    conn.execute(
                        "UPDATE books SET input_changed = 1 WHERE id = ? "
                        "AND (active_run_id IS NOT NULL OR status = 'scanning')",
                        (row["id"],),
                    )
                if not source_fingerprint or not precheck_policy_fingerprint:
                    return None
                if (row["source_fingerprint"] != source_fingerprint
                    or row["precheck_policy_fingerprint"] != precheck_policy_fingerprint
                    or row["file_size_bytes"] != file_size_bytes
                    or not row["pre_checked_at"]
                    or (required_mode and row["inspection_mode"] != required_mode)):
                    return None
                return row
        finally:
            conn.close()

    def mark_input_changed(self, file_name: str) -> None:
        conn = self.connect()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE books SET input_changed = 1 WHERE file_name = ? "
                    "AND (active_run_id IS NOT NULL OR status = 'scanning')", (file_name,),
                )
        finally:
            conn.close()

    def refresh_cached_location(self, book_id: int, file_path: Path, source_index: int | None) -> None:
        """Keep file_path / source_index in sync when an already-checked file moved directories."""
        conn = self.connect()
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE books
                    SET file_path = ?, source_index = COALESCE(?, source_index), updated_at = ?
                    WHERE id = ?
                    """,
                    (str(file_path), source_index, _now_iso(), book_id),
                )
        finally:
            conn.close()

    def upsert_pdf_result(
        self,
        book: DiscoveredBook,
        quality: dict[str, Any],
        decision: QualityDecision,
        *,
        elapsed_sec: float | None = None,
        checked_at: str | None = None,
        source_fingerprint: str | None = None,
        precheck_policy_fingerprint: str | None = None,
    ) -> int:
        if source_fingerprint is not None:
            try:
                current = file_fingerprint(book.path)
            except (OSError, InputChangedError):
                self.mark_input_changed(book.name)
                raise
            if current != source_fingerprint:
                self.mark_input_changed(book.name)
                raise InputChangedError(f"Source changed during precheck: {book.path}")
        conn = self.connect()
        now = _now_iso()
        pre_checked_at = checked_at or now
        s = quality.get("summary") or {}
        raw_issues = quality.get("issues") or []
        raw_pages = quality.get("pages") or []
        inspection_mode = quality.get("inspectionMode") or "api_sample"
        default_status = "review_needed" if quality.get("verdict") == "reject" else "pending"

        # Derive per-page verdict & flags uniformly for both full_page and api_sample modes
        page_rows_to_insert: list[tuple[Any, ...]] = []
        clean_cnt = 0
        warn_cnt = 0
        severe_cnt = 0
        problem_page_nums: list[int] = []

        for pg in raw_pages:
            pg_issues = pg.get("issues") or []
            pg_issue_set = set(pg_issues)
            has_issues = bool(pg_issues)
            need_unwarp = (
                bool(pg["needUnwarp"])
                if "needUnwarp" in pg
                else bool(pg_issue_set & UNWARP_ISSUE_CODES)
            )
            need_min_px = (
                bool(pg["needMinPixels"])
                if "needMinPixels" in pg
                else bool(pg_issue_set & LOW_DPI_ISSUE_CODES)
            )
            visual_only = (
                bool(pg["visualOcrOnly"])
                if "visualOcrOnly" in pg
                else ("GARBLED_TEXT_LAYER" in pg_issue_set)
            )
            pg_verdict = pg.get("pageVerdict")
            if not pg_verdict:
                if pg.get("isBlank") or pg.get("pageType") == "blank":
                    pg_verdict = "blank"
                elif bool(pg_issue_set & SEVERE_ISSUE_CODES):
                    pg_verdict = "reject"
                elif has_issues:
                    pg_verdict = "warn"
                else:
                    pg_verdict = "pass"

            if pg_verdict == "pass":
                clean_cnt += 1
            elif pg_verdict == "warn":
                warn_cnt += 1
            elif pg_verdict == "reject":
                severe_cnt += 1
            if has_issues:
                problem_page_nums.append(int(pg["pageNumber"]))

            page_rows_to_insert.append(
                (
                    pg["pageNumber"],
                    pg.get("pageType"),
                    pg_verdict,
                    1 if has_issues else 0,
                    1 if need_unwarp else 0,
                    1 if need_min_px else 0,
                    1 if visual_only else 0,
                    pg.get("widthPt"),
                    pg.get("heightPt"),
                    pg.get("textCharCount"),
                    pg.get("garbledRatio"),
                    pg.get("imageCount"),
                    pg.get("imageCoverageRatio"),
                    pg.get("effectiveDpi"),
                    1 if pg.get("isBlank") else 0,
                    pg.get("sharpnessScore"),
                    pg.get("contrast"),
                    pg.get("meanBrightness"),
                    json.dumps(pg_issues, ensure_ascii=False),
                )
            )

        inspected_total = len(raw_pages)
        clean_pages_val = s.get("cleanPages", clean_cnt)
        warn_pages_val = s.get("warnPages", warn_cnt)
        severe_pages_val = s.get("severePages", severe_cnt)
        problem_pages_val = s.get("problemPages", len(problem_page_nums))
        problem_ratio_val = s.get(
            "problemPageRatio",
            round(len(problem_page_nums) / inspected_total, 4) if inspected_total else 0.0,
        )
        problem_ranges_val = s.get("problemPageRanges", format_page_ranges(problem_page_nums))

        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM books WHERE file_name = ?",
                    (book.name,),
                ).fetchone()

                if existing is None:
                    cur = conn.execute(
                        """
                        INSERT INTO books (
                            source_index, file_name, file_path, file_ext,
                            file_size_bytes, file_size_mb, status, skip_reason,
                            page_count, has_toc, toc_entries,
                            pre_passed, pre_verdict, pre_score, document_type, is_encrypted,
                            inspection_mode,
                            sampled_pages, native_pages, scanned_pages, hybrid_pages,
                            blank_pages, clean_pages, warn_pages, severe_pages,
                            problem_pages, problem_page_ratio, problem_page_ranges,
                            blank_page_ratio, avg_garbled_ratio,
                            min_effective_dpi, avg_sharpness_score, min_sharpness_score,
                            min_contrast, pre_elapsed_sec, pre_checked_at,
                            is_flagged, tags_json, use_doc_orientation_classify,
                            use_doc_unwarping, min_pixels, max_pixels, visual_ocr_only,
                            extra_ocr_payload_json, effective_ocr_payload_json, notes,
                            created_at, updated_at
                        ) VALUES (
                            ?, ?, ?, ?,
                            ?, ?, ?, NULL,
                            ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?,
                            ?, ?,
                            ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?,
                            ?, ?
                        )
                        """,
                        (
                            book.index,
                            book.name,
                            str(book.path),
                            book.extension,
                            book.size_bytes,
                            book.size_mb,
                            default_status,
                            quality.get("pageCount"),
                            1 if book.has_toc else 0,
                            book.toc_entries,
                            1 if quality.get("passed") else 0,
                            quality.get("verdict"),
                            quality.get("score"),
                            quality.get("documentType"),
                            1 if quality.get("isEncrypted") else 0,
                            inspection_mode,
                            s.get("sampledPages"),
                            s.get("nativePages"),
                            s.get("scannedPages"),
                            s.get("hybridPages"),
                            s.get("blankPages"),
                            clean_pages_val,
                            warn_pages_val,
                            severe_pages_val,
                            problem_pages_val,
                            problem_ratio_val,
                            problem_ranges_val,
                            s.get("blankPageRatio"),
                            s.get("avgGarbledRatio"),
                            s.get("minEffectiveDpi"),
                            s.get("avgSharpnessScore"),
                            s.get("minSharpnessScore"),
                            s.get("minContrast"),
                            elapsed_sec,
                            pre_checked_at,
                            1 if decision.is_flagged else 0,
                            json.dumps(decision.tags, ensure_ascii=False),
                            1 if decision.use_doc_orientation_classify else 0,
                            1 if decision.use_doc_unwarping else 0,
                            decision.min_pixels,
                            decision.max_pixels,
                            1 if decision.visual_ocr_only else 0,
                            json.dumps(decision.extra_overrides, ensure_ascii=False),
                            json.dumps(decision.effective_payload, ensure_ascii=False),
                            decision.notes,
                            now,
                            now,
                        ),
                    )
                    book_id = int(cur.lastrowid)
                else:
                    book_id = int(existing["id"])
                    old_status = existing["status"]
                    active = bool(existing["active_run_id"]) or old_status == "scanning"
                    source_changed = bool(source_fingerprint and existing["source_fingerprint"]
                                          and existing["source_fingerprint"] != source_fingerprint)
                    if active:
                        new_status = old_status
                    elif source_changed or old_status in ("pending", "review_needed", "failed"):
                        new_status = default_status
                    else:
                        new_status = old_status
                    conn.execute(
                        """
                        UPDATE books SET
                            source_index = COALESCE(?, source_index),
                            file_path = ?, file_ext = ?,
                            file_size_bytes = ?, file_size_mb = ?,
                            status = ?,
                            page_count = ?, has_toc = ?, toc_entries = ?,
                            pre_passed = ?, pre_verdict = ?, pre_score = ?,
                            document_type = ?, is_encrypted = ?,
                            inspection_mode = ?,
                            sampled_pages = ?, native_pages = ?, scanned_pages = ?, hybrid_pages = ?,
                            blank_pages = ?, clean_pages = ?, warn_pages = ?, severe_pages = ?,
                            problem_pages = ?, problem_page_ratio = ?, problem_page_ranges = ?,
                            blank_page_ratio = ?, avg_garbled_ratio = ?,
                            min_effective_dpi = ?, avg_sharpness_score = ?, min_sharpness_score = ?,
                            min_contrast = ?, pre_elapsed_sec = ?, pre_checked_at = ?,
                            is_flagged = ?, tags_json = ?, use_doc_orientation_classify = ?,
                            use_doc_unwarping = ?, min_pixels = ?, max_pixels = ?, visual_ocr_only = ?,
                            extra_ocr_payload_json = ?, effective_ocr_payload_json = ?, notes = ?,
                            last_error = CASE WHEN active_run_id IS NOT NULL OR status = 'scanning' THEN last_error ELSE NULL END, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            book.index,
                            str(book.path),
                            book.extension,
                            book.size_bytes,
                            book.size_mb,
                            new_status,
                            quality.get("pageCount"),
                            1 if book.has_toc else 0,
                            book.toc_entries,
                            1 if quality.get("passed") else 0,
                            quality.get("verdict"),
                            quality.get("score"),
                            quality.get("documentType"),
                            1 if quality.get("isEncrypted") else 0,
                            inspection_mode,
                            s.get("sampledPages"),
                            s.get("nativePages"),
                            s.get("scannedPages"),
                            s.get("hybridPages"),
                            s.get("blankPages"),
                            clean_pages_val,
                            warn_pages_val,
                            severe_pages_val,
                            problem_pages_val,
                            problem_ratio_val,
                            problem_ranges_val,
                            s.get("blankPageRatio"),
                            s.get("avgGarbledRatio"),
                            s.get("minEffectiveDpi"),
                            s.get("avgSharpnessScore"),
                            s.get("minSharpnessScore"),
                            s.get("minContrast"),
                            elapsed_sec,
                            pre_checked_at,
                            1 if decision.is_flagged else 0,
                            json.dumps(decision.tags, ensure_ascii=False),
                            1 if decision.use_doc_orientation_classify else 0,
                            1 if decision.use_doc_unwarping else 0,
                            decision.min_pixels,
                            decision.max_pixels,
                            1 if decision.visual_ocr_only else 0,
                            json.dumps(decision.extra_overrides, ensure_ascii=False),
                            json.dumps(decision.effective_payload, ensure_ascii=False),
                            decision.notes,
                            now,
                            book_id,
                        ),
                    )

                conn.execute(
                    "UPDATE books SET source_fingerprint = ?, precheck_policy_fingerprint = ?, "
                    "input_changed = CASE WHEN (active_run_id IS NOT NULL OR status = 'scanning') "
                    "AND (source_fingerprint IS NULL OR source_fingerprint != ?) THEN 1 ELSE input_changed END "
                    "WHERE id = ?",
                    (source_fingerprint, precheck_policy_fingerprint, source_fingerprint, book_id),
                )
                conn.execute("DELETE FROM book_precheck_issues WHERE book_id = ?", (book_id,))
                if raw_issues:
                    conn.executemany(
                        """
                        INSERT INTO book_precheck_issues (
                            book_id, code, severity, message, affected_pages_json, is_page_limit_only
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                book_id,
                                iss["code"],
                                iss.get("severity", "warning"),
                                iss.get("message", ""),
                                json.dumps(iss.get("pages", []), ensure_ascii=False),
                                1 if iss["code"] == "PAGE_COUNT_EXCEEDS_LIMIT" else 0,
                            )
                            for iss in raw_issues
                        ],
                    )

                conn.execute("DELETE FROM book_sampled_pages WHERE book_id = ?", (book_id,))
                if page_rows_to_insert:
                    conn.executemany(
                        """
                        INSERT INTO book_sampled_pages (
                            book_id, page_number, page_type, page_verdict,
                            has_issues, need_unwarp, need_min_pixels, visual_ocr_only,
                            width_pt, height_pt,
                            text_char_count, garbled_ratio, image_count, image_coverage_ratio,
                            effective_dpi, is_blank, sharpness_score, contrast, mean_brightness,
                            issues_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [(book_id, *row) for row in page_rows_to_insert],
                    )

            return book_id
        finally:
            conn.close()

    def upsert_pdf_error(self, book: DiscoveredBook, error_msg: str) -> int:
        conn = self.connect()
        now = _now_iso()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT id FROM books WHERE file_name = ?", (book.name,)
                ).fetchone()
                if existing is None:
                    cur = conn.execute(
                        """
                        INSERT INTO books (
                            source_index, file_name, file_path, file_ext,
                            file_size_bytes, file_size_mb, status, last_error,
                            is_flagged, tags_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'failed', ?, 1, '["precheckError"]', ?, ?)
                        """,
                        (
                            book.index,
                            book.name,
                            str(book.path),
                            book.extension,
                            book.size_bytes,
                            book.size_mb,
                            error_msg,
                            now,
                            now,
                        ),
                    )
                    book_id = int(cur.lastrowid)
                else:
                    book_id = int(existing["id"])
                    conn.execute(
                        """
                        UPDATE books SET
                            file_path = ?, file_size_bytes = ?, file_size_mb = ?,
                            status = CASE WHEN active_run_id IS NOT NULL OR status = 'scanning' THEN status ELSE 'failed' END,
                            last_error = CASE WHEN active_run_id IS NOT NULL OR status = 'scanning' THEN last_error ELSE ? END, is_flagged = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (str(book.path), book.size_bytes, book.size_mb, error_msg, now, book_id),
                    )
                conn.execute(
                    """
                    INSERT INTO scan_events (book_id, chunk_id, event_type, detail_json, created_at)
                    VALUES (?, NULL, 'precheck_error', ?, ?)
                    """,
                    (book_id, json.dumps({"error": error_msg}, ensure_ascii=False), now),
                )
            return book_id
        finally:
            conn.close()

    def upsert_skipped_file(self, book: DiscoveredBook) -> int:
        conn = self.connect()
        now = _now_iso()
        reason = book.skip_reason or "非 PDF 文件"
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT id FROM books WHERE file_name = ?", (book.name,)
                ).fetchone()
                if existing is None:
                    cur = conn.execute(
                        """
                        INSERT INTO books (
                            source_index, file_name, file_path, file_ext,
                            file_size_bytes, file_size_mb, status, skip_reason,
                            is_flagged, tags_json, use_doc_orientation_classify,
                            use_doc_unwarping, visual_ocr_only,
                            extra_ocr_payload_json, effective_ocr_payload_json, notes,
                            created_at, updated_at
                        ) VALUES (
                            NULL, ?, ?, ?, ?, ?, 'skipped', ?,
                            0, '["nonPdf"]', 0, 0, 0, '{}', '{}', ?, ?, ?
                        )
                        """,
                        (
                            book.name,
                            str(book.path),
                            book.extension,
                            book.size_bytes,
                            book.size_mb,
                            reason,
                            reason,
                            now,
                            now,
                        ),
                    )
                    return int(cur.lastrowid)
                book_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE books SET
                        file_path = ?, file_ext = ?, file_size_bytes = ?, file_size_mb = ?,
                        status = CASE WHEN active_run_id IS NOT NULL OR status = 'scanning' THEN status ELSE 'skipped' END,
                        skip_reason = ?, notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(book.path),
                        book.extension,
                        book.size_bytes,
                        book.size_mb,
                        reason,
                        reason,
                        now,
                        book_id,
                    ),
                )
                return book_id
        finally:
            conn.close()

    def record_event(
        self,
        event_type: str,
        detail: dict[str, Any],
        *,
        book_id: int | None = None,
    ) -> None:
        conn = self.connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO scan_events (book_id, chunk_id, event_type, detail_json, created_at)
                    VALUES (?, NULL, ?, ?, ?)
                    """,
                    (book_id, event_type, json.dumps(detail, ensure_ascii=False), _now_iso()),
                )
        finally:
            conn.close()

    def update_tags(
        self,
        book_id: int,
        *,
        use_doc_unwarping: bool | None = None,
        min_pixels: int | None = None,
        clear_min_pixels: bool = False,
        status: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if row is None:
                raise ValueError(f"Book id={book_id} not found")

            new_unwarp = (
                bool(row["use_doc_unwarping"])
                if use_doc_unwarping is None
                else bool(use_doc_unwarping)
            )
            if clear_min_pixels:
                new_min_px = None
            elif min_pixels is not None:
                new_min_px = int(min_pixels)
            else:
                new_min_px = row["min_pixels"]

            extra = json.loads(row["extra_ocr_payload_json"] or "{}")
            new_payload = compute_effective_payload(
                use_doc_orientation_classify=bool(row["use_doc_orientation_classify"]),
                use_doc_unwarping=new_unwarp,
                min_pixels=new_min_px,
                max_pixels=row["max_pixels"],
                extra=extra,
            )

            tags: list[str] = []
            if new_unwarp:
                tags.append("useDocUnwarping")
            if new_min_px is not None:
                tags.append("minPixels")
            if row["visual_ocr_only"]:
                tags.append("visualOcrOnly")
            if row["pre_verdict"] == "reject":
                tags.append("rejected")

            now = _now_iso()
            new_notes = row["notes"] if notes is None else notes
            active = bool(row["active_run_id"]) or row["status"] == "scanning"
            new_status = row["status"] if status is None or active else status
            with conn:
                conn.execute(
                    """
                    UPDATE books SET
                        status = ?,
                        use_doc_unwarping = ?,
                        min_pixels = ?,
                        is_flagged = CASE
                            WHEN ? = 1 OR ? IS NOT NULL OR visual_ocr_only = 1 THEN 1
                            ELSE is_flagged
                        END,
                        tags_json = ?,
                        effective_ocr_payload_json = ?,
                        notes = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_status,
                        1 if new_unwarp else 0,
                        new_min_px,
                        1 if new_unwarp else 0,
                        new_min_px,
                        json.dumps(tags, ensure_ascii=False),
                        json.dumps(new_payload, ensure_ascii=False),
                        new_notes,
                        now,
                        book_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO scan_events (book_id, chunk_id, event_type, detail_json, created_at)
                    VALUES (?, NULL, 'profile_updated', ?, ?)
                    """,
                    (
                        book_id,
                        json.dumps(
                            {
                                "status": new_status,
                                "useDocUnwarping": new_unwarp,
                                "minPixels": new_min_px,
                                "effectivePayload": new_payload,
                                "notes": new_notes,
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
            return new_payload
        finally:
            conn.close()

    def get_summary(self) -> dict[str, Any]:
        conn = self.connect()
        try:
            progress = [dict(r) for r in conn.execute("SELECT * FROM v_scan_progress")]
            verdicts = {
                r["pre_verdict"] or "none": r["cnt"]
                for r in conn.execute(
                    "SELECT pre_verdict, COUNT(*) AS cnt FROM books WHERE file_ext = '.pdf' GROUP BY pre_verdict"
                )
            }
            doc_types = {
                r["document_type"] or "unknown": r["cnt"]
                for r in conn.execute(
                    "SELECT document_type, COUNT(*) AS cnt FROM books WHERE file_ext = '.pdf' GROUP BY document_type"
                )
            }
            issues = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT code, COUNT(*) AS book_count
                    FROM book_precheck_issues
                    GROUP BY code
                    ORDER BY book_count DESC, code ASC
                    """
                )
            ]
            flags = dict(
                conn.execute(
                    """
                    SELECT
                        SUM(CASE WHEN file_ext = '.pdf' THEN 1 ELSE 0 END) AS pdf_total,
                        SUM(CASE WHEN file_ext != '.pdf' THEN 1 ELSE 0 END) AS skipped_total,
                        SUM(CASE WHEN is_flagged = 1 THEN 1 ELSE 0 END) AS flagged_total,
                        SUM(CASE WHEN has_toc = 1 THEN 1 ELSE 0 END) AS has_toc_total,
                        SUM(CASE WHEN file_ext = '.pdf' AND inspection_mode = 'full_page' THEN 1 ELSE 0 END) AS full_page_books,
                        SUM(CASE WHEN file_ext = '.pdf' AND inspection_mode != 'full_page' THEN 1 ELSE 0 END) AS api_sample_books,
                        SUM(CASE WHEN use_doc_unwarping = 1 AND min_pixels IS NOT NULL THEN 1 ELSE 0 END) AS both_cnt,
                        SUM(CASE WHEN use_doc_unwarping = 1 AND min_pixels IS NULL THEN 1 ELSE 0 END) AS unwarp_only,
                        SUM(CASE WHEN use_doc_unwarping = 0 AND min_pixels IS NOT NULL THEN 1 ELSE 0 END) AS minpx_only,
                        SUM(CASE WHEN visual_ocr_only = 1 THEN 1 ELSE 0 END) AS visual_only,
                        COALESCE(SUM(CASE WHEN file_ext = '.pdf' THEN clean_pages ELSE 0 END), 0) AS total_clean_pages,
                        COALESCE(SUM(CASE WHEN file_ext = '.pdf' THEN warn_pages ELSE 0 END), 0) AS total_warn_pages,
                        COALESCE(SUM(CASE WHEN file_ext = '.pdf' THEN severe_pages ELSE 0 END), 0) AS total_severe_pages,
                        COALESCE(SUM(CASE WHEN file_ext = '.pdf' THEN blank_pages ELSE 0 END), 0) AS total_blank_pages,
                        COALESCE(SUM(CASE WHEN file_ext = '.pdf' THEN problem_pages ELSE 0 END), 0) AS total_problem_pages,
                        (SELECT COUNT(*) FROM book_precheck_issues) AS issue_rows,
                        (SELECT COUNT(*) FROM book_sampled_pages) AS sampled_page_rows
                    FROM books
                    """
                ).fetchone()
            )
            return {
                "progress": progress,
                "verdicts": verdicts,
                "docTypes": doc_types,
                "issues": issues,
                "flags": flags,
            }
        finally:
            conn.close()

    def query_books(
        self,
        *,
        flagged_only: bool = False,
        verdict: str | None = None,
        issue_code: str | None = None,
        unwarp_only: bool = False,
        min_pixels_only: bool = False,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            clauses = ["1 = 1"]
            params: list[Any] = []
            if flagged_only:
                clauses.append("b.is_flagged = 1")
            if verdict:
                clauses.append("b.pre_verdict = ?")
                params.append(verdict)
            if unwarp_only:
                clauses.append("b.use_doc_unwarping = 1")
            if min_pixels_only:
                clauses.append("b.min_pixels IS NOT NULL")
            if status:
                clauses.append("b.status = ?")
                params.append(status)
            if issue_code:
                clauses.append(
                    "EXISTS (SELECT 1 FROM book_precheck_issues i2 WHERE i2.book_id = b.id AND i2.code = ?)"
                )
                params.append(issue_code)

            sql = f"""
                SELECT
                    b.*,
                    GROUP_CONCAT(CASE WHEN i.is_page_limit_only = 0 THEN i.code END, ', ') AS non_page_issues,
                    GROUP_CONCAT(i.code, ', ') AS all_issues
                FROM books b
                LEFT JOIN book_precheck_issues i ON i.book_id = b.id
                WHERE {' AND '.join(clauses)}
                GROUP BY b.id
                ORDER BY
                    CASE b.pre_verdict WHEN 'reject' THEN 0 WHEN 'warn' THEN 1 WHEN 'pass' THEN 2 ELSE 3 END,
                    COALESCE(b.pre_score, 999) ASC,
                    b.id ASC
            """
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def get_book_detail(self, identifier: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = None
            if identifier.isdigit():
                row = conn.execute(
                    "SELECT * FROM books WHERE id = ?", (int(identifier),)
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM books WHERE file_name = ?", (identifier,)
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM books WHERE file_name LIKE ? ORDER BY id LIMIT 1",
                    (f"%{identifier}%",),
                ).fetchone()
            if row is None:
                return None

            book_id = row["id"]
            issues = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM book_precheck_issues WHERE book_id = ? ORDER BY is_page_limit_only, id",
                    (book_id,),
                )
            ]
            pages = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM book_sampled_pages WHERE book_id = ? ORDER BY page_number",
                    (book_id,),
                )
            ]
            return {
                "book": dict(row),
                "issues": issues,
                "sampledPages": pages,
            }
        finally:
            conn.close()

    def query_book_pages(
        self,
        identifier: str,
        *,
        only_problems: bool = False,
        verdict: str | None = None,
        issue_code: str | None = None,
    ) -> dict[str, Any] | None:
        """Query per-page quality rows for a single book with optional filters."""
        conn = self.connect()
        try:
            row = None
            if identifier.isdigit():
                row = conn.execute("SELECT * FROM books WHERE id = ?", (int(identifier),)).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM books WHERE file_name = ?", (identifier,)).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM books WHERE file_name LIKE ? ORDER BY id LIMIT 1",
                    (f"%{identifier}%",),
                ).fetchone()
            if row is None:
                return None

            book_id = row["id"]
            clauses = ["book_id = ?"]
            params: list[Any] = [book_id]
            if only_problems:
                clauses.append("has_issues = 1")
            if verdict:
                clauses.append("page_verdict = ?")
                params.append(verdict)
            if issue_code:
                clauses.append("issues_json LIKE ?")
                params.append(f'%"{issue_code}"%')

            pages = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT * FROM book_sampled_pages
                    WHERE {' AND '.join(clauses)}
                    ORDER BY page_number ASC
                    """,
                    params,
                )
            ]
            return {
                "book": dict(row),
                "pages": pages,
            }
        finally:
            conn.close()
