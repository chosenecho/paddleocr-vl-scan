from __future__ import annotations

import argparse
import json
import sqlite3
import zipfile
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from scan_core.models import FORCED_DISABLED_OPTIONS, RunClaim, LeaseLostError
from scan_core.sqlite_db import connect as _runtime_connect, migrate_runtime_schema
from scan_core.run_store import assert_owned_in_transaction, replace_plan_in_transaction

DEFAULT_DB_PATH = Path("scan_state.db")

SCAN_PAGES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scan_pages (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id               INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    page_number           INTEGER NOT NULL,
    chunk_index           INTEGER NOT NULL,
    chunk_key             TEXT NOT NULL,
    local_page_number     INTEGER NOT NULL,
    page_md_path          TEXT NOT NULL,
    merged_md_path        TEXT,
    zip_path              TEXT,
    ocr_char_count        INTEGER,
    ocr_image_count       INTEGER,
    ocr_is_empty          INTEGER NOT NULL DEFAULT 0,
    ocr_garbled_ratio     REAL,
    ocr_has_repetition    INTEGER NOT NULL DEFAULT 0,
    ocr_has_broken_md     INTEGER NOT NULL DEFAULT 0,
    ocr_avg_layout_score  REAL,
    ocr_min_layout_score  REAL,
    ocr_detected_angle    INTEGER,
    ocr_issues_json       TEXT NOT NULL DEFAULT '[]',
    has_ocr_issues        INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT NOT NULL,
    UNIQUE(book_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_scan_pages_book ON scan_pages(book_id);
CREATE INDEX IF NOT EXISTS idx_scan_pages_issues ON scan_pages(book_id, has_ocr_issues);

DROP VIEW IF EXISTS v_low_quality_pages;
CREATE VIEW v_low_quality_pages AS
SELECT
    b.id AS book_id,
    b.file_name,
    b.file_path AS source_pdf_path,
    b.status AS scan_status,
    b.pre_verdict,
    b.pre_score,
    b.output_dir,
    COALESCE(sp.merged_md_path, b.merged_md_path) AS merged_md_path,
    p.page_number,
    p.page_verdict AS pre_page_verdict,
    p.has_issues AS has_pre_issues,
    p.issues_json AS pre_issues_json,
    p.effective_dpi,
    p.sharpness_score,
    p.contrast,
    p.garbled_ratio AS pre_garbled_ratio,
    p.is_blank AS pre_is_blank,
    sp.chunk_key,
    sp.local_page_number,
    sp.page_md_path,
    sp.zip_path,
    sp.ocr_char_count,
    sp.ocr_image_count,
    sp.ocr_is_empty,
    sp.ocr_garbled_ratio,
    sp.ocr_has_repetition,
    sp.ocr_has_broken_md,
    sp.ocr_avg_layout_score,
    sp.ocr_min_layout_score,
    COALESCE(sp.ocr_issues_json, '[]') AS ocr_issues_json,
    COALESCE(sp.has_ocr_issues, 0) AS has_ocr_issues
FROM book_sampled_pages p
JOIN books b ON b.id = p.book_id
LEFT JOIN scan_pages sp ON sp.book_id = p.book_id AND sp.page_number = p.page_number
WHERE p.has_issues = 1 OR COALESCE(sp.has_ocr_issues, 0) = 1;
"""

BOOK_QUALITY_ALERTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS book_quality_alerts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id        INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    file_name      TEXT NOT NULL,
    stage          TEXT NOT NULL,
    verdict        TEXT NOT NULL,
    score          INTEGER,
    chunk_index    INTEGER NOT NULL DEFAULT 0,
    issue_code     TEXT NOT NULL,
    affected_pages TEXT NOT NULL DEFAULT '-',
    message        TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL,
    UNIQUE(book_id, stage, chunk_index, issue_code)
);
"""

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

    -- Lifecycle: pending | skipped | planned | scanning | done | failed | review_needed
    status                      TEXT NOT NULL DEFAULT 'pending',
    skip_reason                 TEXT,

    -- PDF metadata
    page_count                  INTEGER,
    has_toc                     INTEGER NOT NULL DEFAULT 0,
    toc_entries                 INTEGER NOT NULL DEFAULT 0,

    -- Local pre-check quality summary
    pre_passed                  INTEGER,
    pre_verdict                 TEXT,
    pre_score                   INTEGER,
    document_type               TEXT,
    is_encrypted                INTEGER,
    sampled_pages               INTEGER,
    native_pages                INTEGER,
    scanned_pages               INTEGER,
    hybrid_pages                INTEGER,
    blank_pages                 INTEGER,
    blank_page_ratio            REAL,
    avg_garbled_ratio           REAL,
    min_effective_dpi           REAL,
    avg_sharpness_score         REAL,
    min_sharpness_score         REAL,
    min_contrast                REAL,
    pre_elapsed_sec             REAL,
    pre_checked_at              TEXT,

    -- Flagging & OCR parameter overrides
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

    -- Scan execution & output tracking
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

    -- Chunk status: pending | submitted | running | done | failed | needs_retry
    status                TEXT NOT NULL DEFAULT 'pending',
    job_id                TEXT,
    model                 TEXT,
    submitted_payload_json TEXT,
    zip_path              TEXT,

    -- Post-OCR quality result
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


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    return _runtime_connect(db_path)


def ensure_scan_pages_schema(conn: sqlite3.Connection) -> None:
    """Idempotently ensure scan_pages and book_quality_alerts tables exist."""
    page_cols = {r[1] for r in conn.execute("PRAGMA table_info(book_sampled_pages)")}
    if "page_verdict" not in page_cols:
        conn.execute("ALTER TABLE book_sampled_pages ADD COLUMN page_verdict TEXT")
    if "has_issues" not in page_cols:
        conn.execute("ALTER TABLE book_sampled_pages ADD COLUMN has_issues INTEGER NOT NULL DEFAULT 0")
    _execute_schema_statements(conn, SCAN_PAGES_SCHEMA_SQL)
    conn.execute(BOOK_QUALITY_ALERTS_SCHEMA_SQL)


def _execute_schema_statements(conn: sqlite3.Connection, script: str) -> None:
    """Execute DDL without executescript's implicit COMMIT."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        conn.execute(statement)


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _execute_schema_statements(conn, SCHEMA_SQL.replace("PRAGMA journal_mode = WAL;", ""))
        ensure_scan_pages_schema(conn)
        migrate_runtime_schema(conn)
        conn.commit()
        return conn
    except BaseException:
        conn.rollback()
        conn.close()
        raise


def compute_effective_payload(
    *,
    use_doc_orientation_classify: bool = True,
    use_doc_unwarping: bool = False,
    min_pixels: int | None = None,
    max_pixels: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if use_doc_orientation_classify:
        payload["useDocOrientationClassify"] = True
    if use_doc_unwarping:
        payload["useDocUnwarping"] = True
    if min_pixels is not None:
        payload["minPixels"] = int(min_pixels)
    if max_pixels is not None:
        payload["maxPixels"] = int(max_pixels)
    if extra:
        payload.update(extra)
    payload.update(FORCED_DISABLED_OPTIONS)
    return payload


def import_from_reports(
    db_path: Path | str = DEFAULT_DB_PATH,
    quality_report_path: Path | str = Path("output/source_books_quality_report.json"),
    profiles_path: Path | str | None = Path("scan_profiles.json"),
) -> dict[str, int]:
    """Import pre-check report and parameter overrides idempotently into SQLite."""
    conn = init_db(db_path)
    now = _now_iso()

    report = json.loads(Path(quality_report_path).read_text(encoding="utf-8"))
    pre_checked_at = report.get("generatedAt") or now

    marked_by_name: dict[str, dict[str, Any]] = {}
    if profiles_path and Path(profiles_path).exists():
        profiles = json.loads(Path(profiles_path).read_text(encoding="utf-8"))
        for entry in profiles.get("markedBooks", []):
            marked_by_name[entry["name"]] = entry

    books_upserted = 0
    issues_inserted = 0
    pages_inserted = 0

    with conn:
        # 1. Upsert PDF books
        for item in report.get("results", []):
            q = item["quality"]
            s = q.get("summary", {})
            toc = item.get("toc", {})
            file_name = item["name"]
            file_path = item["path"]
            file_ext = Path(file_name).suffix.lower() or ".pdf"

            raw_issues = q.get("issues", [])
            non_page_codes = [
                i["code"] for i in raw_issues if i["code"] != "PAGE_COUNT_EXCEEDS_LIMIT"
            ]
            rec = dict(q.get("recommendedOcrPayload") or {})

            marked = marked_by_name.get(file_name)
            if marked is not None:
                overrides = dict(marked.get("overrides") or {})
                tags = list(marked.get("tags") or [])
                notes = marked.get("note") or ""
                is_flagged = 1
            else:
                overrides = {}
                tags = []
                if rec.get("useDocUnwarping"):
                    overrides["useDocUnwarping"] = True
                    tags.append("useDocUnwarping")
                if "minPixels" in rec:
                    overrides["minPixels"] = rec["minPixels"]
                    tags.append("minPixels")
                if "GARBLED_TEXT_LAYER" in non_page_codes:
                    tags.append("visualOcrOnly")
                is_flagged = 1 if non_page_codes else 0
                notes = ""

            use_orient = bool(rec.get("useDocOrientationClassify", True))
            use_unwarp = bool(overrides.get("useDocUnwarping", False))
            min_pixels = overrides.get("minPixels")
            max_pixels = overrides.get("maxPixels")
            visual_ocr_only = 1 if "GARBLED_TEXT_LAYER" in non_page_codes else 0
            extra_overrides = {
                k: v
                for k, v in overrides.items()
                if k not in ("useDocOrientationClassify", "useDocUnwarping", "minPixels", "maxPixels")
            }
            effective_payload = compute_effective_payload(
                use_doc_orientation_classify=use_orient,
                use_doc_unwarping=use_unwarp,
                min_pixels=min_pixels,
                max_pixels=max_pixels,
                extra=extra_overrides,
            )

            existing = conn.execute(
                "SELECT id, status FROM books WHERE file_name = ?", (file_name,)
            ).fetchone()

            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO books (
                        source_index, file_name, file_path, file_ext,
                        file_size_bytes, file_size_mb, status, skip_reason,
                        page_count, has_toc, toc_entries,
                        pre_passed, pre_verdict, pre_score, document_type, is_encrypted,
                        sampled_pages, native_pages, scanned_pages, hybrid_pages,
                        blank_pages, blank_page_ratio, avg_garbled_ratio,
                        min_effective_dpi, avg_sharpness_score, min_sharpness_score,
                        min_contrast, pre_elapsed_sec, pre_checked_at,
                        is_flagged, tags_json, use_doc_orientation_classify,
                        use_doc_unwarping, min_pixels, max_pixels, visual_ocr_only,
                        extra_ocr_payload_json, effective_ocr_payload_json, notes,
                        created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?,
                        ?, ?, 'pending', NULL,
                        ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?
                    )
                    """,
                    (
                        item.get("index"),
                        file_name,
                        file_path,
                        file_ext,
                        item.get("sizeBytes", 0),
                        item.get("sizeMB", 0.0),
                        q.get("pageCount"),
                        1 if toc.get("hasToc") else 0,
                        toc.get("tocEntries", 0),
                        1 if q.get("passed") else 0,
                        q.get("verdict"),
                        q.get("score"),
                        q.get("documentType"),
                        1 if q.get("isEncrypted") else 0,
                        s.get("sampledPages"),
                        s.get("nativePages"),
                        s.get("scannedPages"),
                        s.get("hybridPages"),
                        s.get("blankPages"),
                        s.get("blankPageRatio"),
                        s.get("avgGarbledRatio"),
                        s.get("minEffectiveDpi"),
                        s.get("avgSharpnessScore"),
                        s.get("minSharpnessScore"),
                        s.get("minContrast"),
                        item.get("elapsedSec"),
                        pre_checked_at,
                        is_flagged,
                        json.dumps(tags, ensure_ascii=False),
                        1 if use_orient else 0,
                        1 if use_unwarp else 0,
                        min_pixels,
                        max_pixels,
                        visual_ocr_only,
                        json.dumps(extra_overrides, ensure_ascii=False),
                        json.dumps(effective_payload, ensure_ascii=False),
                        notes,
                        now,
                        now,
                    ),
                )
                book_id = cur.lastrowid
            else:
                book_id = existing["id"]
                conn.execute(
                    """
                    UPDATE books SET
                        source_index = ?, file_path = ?, file_ext = ?,
                        file_size_bytes = ?, file_size_mb = ?,
                        page_count = ?, has_toc = ?, toc_entries = ?,
                        pre_passed = ?, pre_verdict = ?, pre_score = ?, document_type = ?, is_encrypted = ?,
                        sampled_pages = ?, native_pages = ?, scanned_pages = ?, hybrid_pages = ?,
                        blank_pages = ?, blank_page_ratio = ?, avg_garbled_ratio = ?,
                        min_effective_dpi = ?, avg_sharpness_score = ?, min_sharpness_score = ?,
                        min_contrast = ?, pre_elapsed_sec = ?, pre_checked_at = ?,
                        is_flagged = ?, tags_json = ?, use_doc_orientation_classify = ?,
                        use_doc_unwarping = ?, min_pixels = ?, max_pixels = ?, visual_ocr_only = ?,
                        extra_ocr_payload_json = ?, effective_ocr_payload_json = ?, notes = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item.get("index"),
                        file_path,
                        file_ext,
                        item.get("sizeBytes", 0),
                        item.get("sizeMB", 0.0),
                        q.get("pageCount"),
                        1 if toc.get("hasToc") else 0,
                        toc.get("tocEntries", 0),
                        1 if q.get("passed") else 0,
                        q.get("verdict"),
                        q.get("score"),
                        q.get("documentType"),
                        1 if q.get("isEncrypted") else 0,
                        s.get("sampledPages"),
                        s.get("nativePages"),
                        s.get("scannedPages"),
                        s.get("hybridPages"),
                        s.get("blankPages"),
                        s.get("blankPageRatio"),
                        s.get("avgGarbledRatio"),
                        s.get("minEffectiveDpi"),
                        s.get("avgSharpnessScore"),
                        s.get("minSharpnessScore"),
                        s.get("minContrast"),
                        item.get("elapsedSec"),
                        pre_checked_at,
                        is_flagged,
                        json.dumps(tags, ensure_ascii=False),
                        1 if use_orient else 0,
                        1 if use_unwarp else 0,
                        min_pixels,
                        max_pixels,
                        visual_ocr_only,
                        json.dumps(extra_overrides, ensure_ascii=False),
                        json.dumps(effective_payload, ensure_ascii=False),
                        notes,
                        now,
                        book_id,
                    ),
                )

            books_upserted += 1

            # Replace precheck issues for this book
            conn.execute("DELETE FROM book_precheck_issues WHERE book_id = ?", (book_id,))
            for issue in raw_issues:
                conn.execute(
                    """
                    INSERT INTO book_precheck_issues (
                        book_id, code, severity, message, affected_pages_json, is_page_limit_only
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        issue["code"],
                        issue.get("severity", "warning"),
                        issue.get("message", ""),
                        json.dumps(issue.get("pages", []), ensure_ascii=False),
                        1 if issue["code"] == "PAGE_COUNT_EXCEEDS_LIMIT" else 0,
                    ),
                )
                issues_inserted += 1

            # Replace sampled pages for this book
            conn.execute("DELETE FROM book_sampled_pages WHERE book_id = ?", (book_id,))
            for page in q.get("pages", []):
                conn.execute(
                    """
                    INSERT INTO book_sampled_pages (
                        book_id, page_number, page_type, width_pt, height_pt,
                        text_char_count, garbled_ratio, image_count, image_coverage_ratio,
                        effective_dpi, is_blank, sharpness_score, contrast, mean_brightness,
                        issues_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        page["pageNumber"],
                        page.get("pageType"),
                        page.get("widthPt"),
                        page.get("heightPt"),
                        page.get("textCharCount"),
                        page.get("garbledRatio"),
                        page.get("imageCount"),
                        page.get("imageCoverageRatio"),
                        page.get("effectiveDpi"),
                        1 if page.get("isBlank") else 0,
                        page.get("sharpnessScore"),
                        page.get("contrast"),
                        page.get("meanBrightness"),
                        json.dumps(page.get("issues", []), ensure_ascii=False),
                    ),
                )
                pages_inserted += 1

        # 2. Upsert skipped non-PDF files
        for sk in report.get("skipped", []):
            file_name = sk["name"]
            existing = conn.execute(
                "SELECT id FROM books WHERE file_name = ?", (file_name,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO books (
                        source_index, file_name, file_path, file_ext,
                        file_size_bytes, file_size_mb, status, skip_reason,
                        is_flagged, tags_json, use_doc_orientation_classify,
                        use_doc_unwarping, visual_ocr_only,
                        extra_ocr_payload_json, effective_ocr_payload_json, notes,
                        created_at, updated_at
                    ) VALUES (
                        NULL, ?, ?, ?,
                        ?, ?, 'skipped', ?,
                        0, '["nonPdf"]', 0,
                        0, 0,
                        '{}', '{}', ?,
                        ?, ?
                    )
                    """,
                    (
                        file_name,
                        sk["path"],
                        sk.get("extension", Path(file_name).suffix.lower()),
                        sk.get("sizeBytes", 0),
                        sk.get("sizeMB", 0.0),
                        sk.get("reason", "非 PDF 文件"),
                        sk.get("reason", "非 PDF 文件"),
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE books SET
                        file_path = ?, file_ext = ?, file_size_bytes = ?, file_size_mb = ?,
                        status = 'skipped', skip_reason = ?, notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        sk["path"],
                        sk.get("extension", Path(file_name).suffix.lower()),
                        sk.get("sizeBytes", 0),
                        sk.get("sizeMB", 0.0),
                        sk.get("reason", "非 PDF 文件"),
                        sk.get("reason", "非 PDF 文件"),
                        now,
                        existing["id"],
                    ),
                )
            books_upserted += 1

        # Record import event
        conn.execute(
            """
            INSERT INTO scan_events (book_id, chunk_id, event_type, detail_json, created_at)
            VALUES (NULL, NULL, 'precheck_imported', ?, ?)
            """,
            (
                json.dumps(
                    {
                        "qualityReport": str(quality_report_path),
                        "profiles": str(profiles_path) if profiles_path else None,
                        "booksUpserted": books_upserted,
                        "issuesInserted": issues_inserted,
                        "pagesInserted": pages_inserted,
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )

    conn.close()
    return {
        "books": books_upserted,
        "issues": issues_inserted,
        "sampledPages": pages_inserted,
    }


def get_book_ocr_profile(db_path: Path | str, file_name: str) -> dict[str, Any] | None:
    """Fetch a single book's recorded OCR payload, precheck metadata, and per-page flags from SQLite."""
    conn = connect(db_path)
    try:
        migrate_runtime_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(books)")}
        has_insp_mode = "inspection_mode" in cols
        insp_col = "inspection_mode" if has_insp_mode else "'api_sample' AS inspection_mode"
        row = conn.execute(
            f"""
            SELECT
                id, file_name, file_path, status, is_flagged, tags_json,
                page_count, document_type, pre_passed, pre_verdict, pre_score,
                pre_checked_at, {insp_col},
                use_doc_orientation_classify, use_doc_unwarping,
                min_pixels, max_pixels, visual_ocr_only,
                extra_ocr_payload_json, effective_ocr_payload_json, notes,
                output_dir, source_fingerprint, active_run_id, input_changed,
                precheck_policy_fingerprint, output_provenance
            FROM books
            WHERE file_name = ?
            """,
            (file_name,),
        ).fetchone()
        if row is None:
            return None
        extra = json.loads(row["extra_ocr_payload_json"] or "{}")
        payload = compute_effective_payload(
            use_doc_orientation_classify=bool(row["use_doc_orientation_classify"]),
            use_doc_unwarping=bool(row["use_doc_unwarping"]),
            min_pixels=row["min_pixels"],
            max_pixels=row["max_pixels"],
            extra=extra,
        )
        overrides: dict[str, Any] = {}
        if row["use_doc_unwarping"]:
            overrides["useDocUnwarping"] = True
        if row["min_pixels"] is not None:
            overrides["minPixels"] = row["min_pixels"]
        if row["max_pixels"] is not None:
            overrides["maxPixels"] = row["max_pixels"]
        overrides.update(extra)

        unwarp_pages: set[int] = set()
        min_pixels_pages: set[int] = set()
        severe_pages: set[int] = set()
        page_cols = {r[1] for r in conn.execute("PRAGMA table_info(book_sampled_pages)")}
        if row["inspection_mode"] == "full_page" and {"need_unwarp", "need_min_pixels"}.issubset(page_cols):
            for pr in conn.execute(
                """
                SELECT page_number, need_unwarp, need_min_pixels, page_verdict
                FROM book_sampled_pages
                WHERE book_id = ?
                  AND (need_unwarp = 1 OR need_min_pixels = 1 OR page_verdict = 'reject')
                """,
                (row["id"],),
            ):
                pn = int(pr["page_number"])
                if pr["need_unwarp"]:
                    unwarp_pages.add(pn)
                if pr["need_min_pixels"]:
                    min_pixels_pages.add(pn)
                if pr["page_verdict"] == "reject":
                    severe_pages.add(pn)

        issues = [
            {
                "code": ir["code"],
                "severity": ir["severity"],
                "message": ir["message"],
                "pages": json.loads(ir["affected_pages_json"] or "[]"),
            }
            for ir in conn.execute(
                """
                SELECT code, severity, message, affected_pages_json
                FROM book_precheck_issues
                WHERE book_id = ?
                ORDER BY id
                """,
                (row["id"],),
            )
        ]

        return {
            "bookId": int(row["id"]),
            "sourceFingerprint": row["source_fingerprint"],
            "activeRunId": row["active_run_id"],
            "inputChanged": bool(row["input_changed"]),
            "precheckPolicyFingerprint": row["precheck_policy_fingerprint"],
            "outputProvenance": row["output_provenance"],
            "fileName": row["file_name"],
            "filePath": row["file_path"],
            "status": row["status"],
            "isFlagged": bool(row["is_flagged"]),
            "tags": json.loads(row["tags_json"] or "[]"),
            "pageCount": row["page_count"],
            "documentType": row["document_type"],
            "prePassed": bool(row["pre_passed"]) if row["pre_passed"] is not None else None,
            "preVerdict": row["pre_verdict"],
            "preScore": row["pre_score"],
            "preCheckedAt": row["pre_checked_at"],
            "inspectionMode": row["inspection_mode"],
            "useDocOrientationClassify": bool(row["use_doc_orientation_classify"]),
            "useDocUnwarping": bool(row["use_doc_unwarping"]),
            "minPixels": row["min_pixels"],
            "maxPixels": row["max_pixels"],
            "visualOcrOnly": bool(row["visual_ocr_only"]),
            "extraOcrPayload": extra,
            "overrides": overrides,
            "payload": payload,
            "notes": row["notes"] or "",
            "outputDir": row["output_dir"],
            "unwarpPages": unwarp_pages,
            "minPixelsPages": min_pixels_pages,
            "severePages": severe_pages,
            "issues": issues,
        }
    finally:
        conn.close()


def build_chunk_ocr_payload(
    book_profile: dict[str, Any] | None,
    start_page: int,
    end_page: int,
    *,
    fallback_payload: dict[str, Any],
    cli_extra: dict[str, Any] | None = None,
    per_chunk_precision: bool = True,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Compute optimal OCR optionalPayload for a specific [start_page, end_page] chunk.

    When full-page inspection data is available in SQLite, only enables slow
    remediation flags (useDocUnwarping / minPixels) on chunks that actually
    contain pages needing them, while honoring manual book-level overrides.
    """
    if not book_profile or not per_chunk_precision or book_profile.get("inspectionMode") != "full_page":
        payload = dict(fallback_payload)
        if cli_extra:
            payload.update(cli_extra)
        payload.update(FORCED_DISABLED_OPTIONS)
        return payload, {"unwarpPagesInChunk": 0, "minPixelsPagesInChunk": 0, "severePagesInChunk": 0}

    unwarp_set: set[int] = book_profile.get("unwarpPages") or set()
    minpx_set: set[int] = book_profile.get("minPixelsPages") or set()
    severe_set: set[int] = book_profile.get("severePages") or set()

    unwarp_hits = sum(1 for p in unwarp_set if start_page <= p <= end_page)
    minpx_hits = sum(1 for p in minpx_set if start_page <= p <= end_page)
    severe_hits = sum(1 for p in severe_set if start_page <= p <= end_page)

    # Enable unwarp if book allows it AND either this chunk has flagged pages
    # or the user manually enabled unwarp on a book with 0 auto-detected unwarp pages.
    book_unwarp = bool(book_profile.get("useDocUnwarping"))
    chunk_unwarp = book_unwarp and (unwarp_hits > 0 or len(unwarp_set) == 0)

    book_minpx = book_profile.get("minPixels")
    chunk_minpx = (
        int(book_minpx)
        if (book_minpx is not None and (minpx_hits > 0 or len(minpx_set) == 0))
        else None
    )

    merged_extra = dict(book_profile.get("extraOcrPayload") or {})
    if cli_extra:
        merged_extra.update(cli_extra)

    payload = compute_effective_payload(
        use_doc_orientation_classify=bool(book_profile.get("useDocOrientationClassify", True)),
        use_doc_unwarping=chunk_unwarp,
        min_pixels=chunk_minpx,
        max_pixels=book_profile.get("maxPixels"),
        extra=merged_extra,
    )
    return payload, {
        "unwarpPagesInChunk": unwarp_hits,
        "minPixelsPagesInChunk": minpx_hits,
        "severePagesInChunk": severe_hits,
    }


def list_books_for_batch(
    db_path: Path | str,
    *,
    statuses: tuple[str, ...] = ("pending", "scanning"),
    book_ids: set[int] | None = None,
    order_by: str = "id",
) -> list[dict[str, Any]]:
    """Return ordered list of PDF books from SQLite matching requested statuses/IDs."""
    order_clauses = {
        "id": "id ASC",
        "pages-asc": "COALESCE(page_count, 999999) ASC, id ASC",
        "pages-desc": "COALESCE(page_count, 0) DESC, id ASC",
        "size-asc": "file_size_bytes ASC, id ASC",
        "name": "file_name ASC",
    }
    order_sql = order_clauses.get(order_by, "id ASC")
    conn = connect(db_path)
    try:
        placeholders = ",".join("?" for _ in statuses)
        params: list[Any] = list(statuses)
        where = f"file_ext = '.pdf' AND status IN ({placeholders})"
        if book_ids:
            id_ph = ",".join("?" for _ in book_ids)
            where += f" AND id IN ({id_ph})"
            params.extend(sorted(book_ids))
        rows = conn.execute(
            f"""
            SELECT id, file_name, file_path, status, page_count, file_size_mb, output_dir
            FROM books
            WHERE {where}
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update_book_overrides(
    db_path: Path | str,
    book_id: int,
    *,
    use_doc_unwarping: bool | None = None,
    min_pixels: int | None = None,
    clear_min_pixels: bool = False,
    notes: str | None = None,
) -> dict[str, Any]:
    """Update a book's OCR parameter overrides and recompute effective_ocr_payload_json."""
    conn = connect(db_path)
    try:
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

        now = _now_iso()
        new_notes = row["notes"] if notes is None else notes
        with conn:
            conn.execute(
                """
                UPDATE books SET
                    use_doc_unwarping = ?,
                    min_pixels = ?,
                    is_flagged = CASE WHEN ? = 1 OR ? IS NOT NULL OR visual_ocr_only = 1 THEN 1 ELSE is_flagged END,
                    tags_json = ?,
                    effective_ocr_payload_json = ?,
                    notes = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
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
                            "useDocUnwarping": new_unwarp,
                            "minPixels": new_min_px,
                            "effectivePayload": new_payload,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        return new_payload
    finally:
        conn.close()


def sync_book_scan_state(
    db_path: Path | str,
    file_name: str,
    *,
    status: str | None = None,
    output_dir: str | None = None,
    merged_md_path: str | None = None,
    plans: list[dict[str, Any]] | None = None,
    chunk_record: dict[str, Any] | None = None,
    page_records: list[dict[str, Any]] | None = None,
    total_merged_pages: int | None = None,
    total_assets: int | None = None,
    last_error: str | None = None,
    run_claim: RunClaim | None = None,
    _connection: sqlite3.Connection | None = None,
) -> None:
    """Update scan state; an internal connection keeps transaction ownership with its caller."""
    owns_connection = _connection is None
    conn = connect(db_path) if owns_connection else _connection
    now = _now_iso()
    try:
        if owns_connection:
            migrate_runtime_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
        elif not conn.in_transaction:
            raise ValueError("Caller connection requires an active write transaction")
        if run_claim is not None:
            assert_owned_in_transaction(conn, run_claim)
            if run_claim.mode == "preview":
                return
        if page_records is not None:
            ensure_scan_pages_schema(conn)
        row = conn.execute(
            "SELECT id, started_at, active_run_id FROM books WHERE file_name = ?", (file_name,)
        ).fetchone()
        if row is None:
            return
        book_id = row["id"]
        if run_claim is not None and book_id != run_claim.book_id:
            raise LeaseLostError("Claim belongs to a different book")
        if run_claim is None and row["active_run_id"]:
            raise LeaseLostError("Active run requires a run claim")

        with conn if owns_connection else nullcontext():
            if plans is not None:
                replace_plan_in_transaction(conn, book_id, plans, run_claim.run_id if run_claim else None)

            if chunk_record is not None:
                plan = chunk_record["plan"]
                idx = int(plan["index"])
                if run_claim is not None:
                    current = conn.execute(
                        "SELECT run_id,start_page,end_page FROM scan_chunks WHERE book_id=? AND chunk_index=?",
                        (book_id, idx),
                    ).fetchone()
                    if current is None or current["run_id"] != run_claim.run_id:
                        raise LeaseLostError("Chunk does not belong to the current run plan")
                    for snake, camel in (("start_page", "startPage"), ("end_page", "endPage")):
                        supplied = plan.get(snake, plan.get(camel))
                        if supplied is not None and int(supplied) != current[snake]:
                            raise ValueError("Chunk page range differs from the current plan")
                ocr_q = chunk_record.get("ocrQualitySummary") or {}
                ch_status = chunk_record.get("status", "pending")
                retry_cnt = chunk_record.get("retryCount")
                conn.execute(
                    """
                    UPDATE scan_chunks SET
                        status = ?,
                        job_id = COALESCE(?, job_id),
                        model = COALESCE(?, model),
                        chunk_pdf_path = COALESCE(?, chunk_pdf_path),
                        submitted_payload_json = COALESCE(?, submitted_payload_json),
                        zip_path = COALESCE(?, zip_path),
                        ocr_passed = COALESCE(?, ocr_passed),
                        ocr_verdict = COALESCE(?, ocr_verdict),
                        ocr_score = COALESCE(?, ocr_score),
                        ocr_issues_json = COALESCE(?, ocr_issues_json),
                        ocr_quality_json = COALESCE(?, ocr_quality_json),
                        retry_count = COALESCE(?, retry_count),
                        error_msg = ?,
                        submitted_at = CASE WHEN ? = 'submitted' AND submitted_at IS NULL THEN ? ELSE submitted_at END,
                        completed_at = CASE WHEN ? = 'done' THEN ? ELSE completed_at END,
                        updated_at = ?,
                        run_id = COALESCE(?,run_id),
                        cache_fingerprint = COALESCE(?,cache_fingerprint)
                    WHERE book_id = ? AND chunk_index = ?
                    """,
                    (
                        ch_status,
                        chunk_record.get("jobId"),
                        chunk_record.get("model"),
                        chunk_record.get("chunkPdfPath"),
                        json.dumps(chunk_record["submittedPayload"], ensure_ascii=False)
                        if "submittedPayload" in chunk_record
                        else None,
                        chunk_record.get("zipPath"),
                        (1 if ocr_q["passed"] else 0) if "passed" in ocr_q else None,
                        ocr_q.get("verdict"),
                        ocr_q.get("score"),
                        json.dumps(ocr_q.get("issues", []), ensure_ascii=False) if ocr_q else None,
                        json.dumps(ocr_q, ensure_ascii=False) if ocr_q else None,
                        int(retry_cnt) if retry_cnt is not None else None,
                        chunk_record.get("errorMsg"),
                        ch_status,
                        now,
                        ch_status,
                        now,
                        now,
                        run_claim.run_id if run_claim else None,
                        chunk_record.get("cacheFingerprint"),
                        book_id,
                        idx,
                    ),
                )

                counts = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_c,
                        SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_c,
                        SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_c
                    FROM scan_chunks WHERE book_id = ?
                    """,
                    (book_id,),
                ).fetchone()
                conn.execute(
                    """
                    UPDATE books SET
                        total_chunks = ?, done_chunks = ?, failed_chunks = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        counts["total_c"] or 0,
                        counts["done_c"] or 0,
                        counts["fail_c"] or 0,
                        now,
                        book_id,
                    ),
                )

            if page_records:
                conn.executemany(
                    """
                    INSERT INTO scan_pages (
                        book_id, page_number, chunk_index, chunk_key, local_page_number,
                        page_md_path, merged_md_path, zip_path,
                        ocr_char_count, ocr_image_count, ocr_is_empty, ocr_garbled_ratio,
                        ocr_has_repetition, ocr_has_broken_md,
                        ocr_avg_layout_score, ocr_min_layout_score, ocr_detected_angle,
                        ocr_issues_json, has_ocr_issues, updated_at, run_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, page_number) DO UPDATE SET
                        run_id = excluded.run_id,
                        chunk_index = excluded.chunk_index,
                        chunk_key = excluded.chunk_key,
                        local_page_number = excluded.local_page_number,
                        page_md_path = excluded.page_md_path,
                        merged_md_path = excluded.merged_md_path,
                        zip_path = excluded.zip_path,
                        ocr_char_count = excluded.ocr_char_count,
                        ocr_image_count = excluded.ocr_image_count,
                        ocr_is_empty = excluded.ocr_is_empty,
                        ocr_garbled_ratio = excluded.ocr_garbled_ratio,
                        ocr_has_repetition = excluded.ocr_has_repetition,
                        ocr_has_broken_md = excluded.ocr_has_broken_md,
                        ocr_avg_layout_score = excluded.ocr_avg_layout_score,
                        ocr_min_layout_score = excluded.ocr_min_layout_score,
                        ocr_detected_angle = excluded.ocr_detected_angle,
                        ocr_issues_json = excluded.ocr_issues_json,
                        has_ocr_issues = excluded.has_ocr_issues,
                        updated_at = excluded.updated_at
                    """,
                    [
                        (
                            book_id,
                            int(pr["pageNumber"]),
                            int(pr["chunkIndex"]),
                            str(pr["chunkKey"]),
                            int(pr["localPageNumber"]),
                            str(pr["pageMdPath"]),
                            pr.get("mergedMdPath"),
                            pr.get("zipPath"),
                            pr.get("charCount"),
                            pr.get("imageCount"),
                            1 if pr.get("isEmpty") else 0,
                            pr.get("garbledRatio"),
                            1 if pr.get("hasRepetitionLoop") else 0,
                            1 if pr.get("hasBrokenMarkdown") else 0,
                            pr.get("avgLayoutScore"),
                            pr.get("minLayoutScore"),
                            pr.get("detectedAngle"),
                            json.dumps(pr.get("issues") or [], ensure_ascii=False),
                            1 if (pr.get("issues") or pr.get("isEmpty") or pr.get("hasRepetitionLoop") or pr.get("hasBrokenMarkdown")) else 0,
                            now,
                            run_claim.run_id if run_claim else None,
                        )
                        for pr in page_records
                    ],
                )

            if status is not None or output_dir is not None or merged_md_path is not None or last_error is not None:
                started_at = row["started_at"]
                if status == "scanning" and not started_at:
                    started_at = now
                completed_at = now if status == "done" else None
                conn.execute(
                    """
                    UPDATE books SET
                        status = COALESCE(?, status),
                        output_dir = COALESCE(?, output_dir),
                        merged_md_path = COALESCE(?, merged_md_path),
                        total_merged_pages = COALESCE(?, total_merged_pages),
                        total_assets = COALESCE(?, total_assets),
                        last_error = ?,
                        started_at = COALESCE(?, started_at),
                        completed_at = COALESCE(?, completed_at),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        output_dir,
                        merged_md_path,
                        total_merged_pages,
                        total_assets,
                        last_error,
                        started_at,
                        completed_at,
                        now,
                        book_id,
                    ),
                )

            if chunk_record is not None or status is not None:
                try:
                    _refresh_book_quality_alerts_in_tx(conn, book_id=book_id, now=now)
                except sqlite3.OperationalError:
                    pass
    finally:
        if owns_connection:
            conn.close()


def _refresh_book_quality_alerts_in_tx(
    conn: sqlite3.Connection,
    *,
    book_id: int | None = None,
    now: str | None = None,
) -> dict[str, int]:
    """Rebuild lean book_quality_alerts rows: OCR reject+warn, precheck reject, and runtime failed."""
    ts = now or _now_iso()
    where_book = "AND id = ?" if book_id is not None else ""
    params: tuple[Any, ...] = (book_id,) if book_id is not None else ()

    if book_id is not None:
        conn.execute("DELETE FROM book_quality_alerts WHERE book_id = ?", params)
    else:
        conn.execute("DELETE FROM book_quality_alerts")

    books = {
        int(r["id"]): r
        for r in conn.execute(
            f"""
            SELECT id, file_name, status, pre_verdict, pre_score, pre_passed, last_error, notes
            FROM books
            WHERE file_ext = '.pdf' {where_book}
            """,
            params,
        ).fetchall()
    }
    if not books:
        return {"rows": 0, "books": 0, "reject_rows": 0, "warn_rows": 0}

    rows_to_insert: list[tuple[Any, ...]] = []

    # 1. Post-OCR chunk reject + warn
    ch_where = "AND book_id = ?" if book_id is not None else ""
    for ch in conn.execute(
        f"""
        SELECT book_id, chunk_index, start_page, ocr_passed, ocr_verdict, ocr_score, ocr_issues_json
        FROM scan_chunks
        WHERE status = 'done' AND (ocr_verdict IN ('reject', 'warn') OR ocr_passed = 0) {ch_where}
        ORDER BY book_id, chunk_index
        """,
        params,
    ).fetchall():
        bid = int(ch["book_id"])
        b = books.get(bid)
        if b is None:
            continue
        verdict = "reject" if (ch["ocr_verdict"] == "reject" or ch["ocr_passed"] == 0) else "warn"
        c_idx = int(ch["chunk_index"])
        s_page = int(ch["start_page"] or 1)
        try:
            issues = json.loads(ch["ocr_issues_json"] or "[]")
        except Exception:
            issues = []
        if not isinstance(issues, list) or not issues:
            issues = [{"code": f"OCR_{verdict.upper()}", "message": f"分块判定 {verdict}", "pages": []}]

        seen: set[str] = set()
        for iss in issues:
            if not isinstance(iss, dict):
                continue
            code = str(iss.get("code") or "OCR_ISSUE")
            if code in seen:
                continue
            seen.add(code)
            g_pages = [s_page + int(lp) - 1 for lp in (iss.get("pages") or []) if str(lp).isdigit()]
            rows_to_insert.append(
                (
                    bid,
                    b["file_name"],
                    "ocr",
                    verdict,
                    ch["ocr_score"],
                    c_idx,
                    code,
                    _compress_page_ranges(g_pages),
                    str(iss.get("message") or ""),
                    ts,
                )
            )

    # 2. Precheck reject only (precheck warn already lives in book_precheck_issues)
    pre_rej_ids = [bid for bid, b in books.items() if b["pre_verdict"] == "reject" or b["pre_passed"] == 0]
    if pre_rej_ids:
        ph = ",".join("?" for _ in pre_rej_ids)
        pre_map: dict[int, list[sqlite3.Row]] = {}
        for ir in conn.execute(
            f"""
            SELECT book_id, code, message, affected_pages_json
            FROM book_precheck_issues
            WHERE is_page_limit_only = 0 AND book_id IN ({ph})
            """,
            tuple(pre_rej_ids),
        ).fetchall():
            pre_map.setdefault(int(ir["book_id"]), []).append(ir)

        for bid in pre_rej_ids:
            b = books[bid]
            b_issues = pre_map.get(bid) or []
            if not b_issues:
                rows_to_insert.append(
                    (bid, b["file_name"], "precheck", "reject", b["pre_score"], 0, "PRECHECK_REJECT", "-", b["notes"] or "预检未通过", ts)
                )
                continue
            seen = set()
            for ir in b_issues:
                code = str(ir["code"] or "PRECHECK_REJECT")
                if code in seen:
                    continue
                seen.add(code)
                try:
                    pgs = [int(p) for p in json.loads(ir["affected_pages_json"] or "[]") if str(p).isdigit()]
                except Exception:
                    pgs = []
                rows_to_insert.append(
                    (bid, b["file_name"], "precheck", "reject", b["pre_score"], 0, code, _compress_page_ranges(pgs), str(ir["message"] or ""), ts)
                )

    # 3. Runtime scan failures
    for bid, b in books.items():
        if b["status"] == "failed":
            rows_to_insert.append(
                (bid, b["file_name"], "runtime", "reject", 0, 0, "SCAN_FAILED", "-", str(b["last_error"] or "扫描失败"), ts)
            )

    if rows_to_insert:
        conn.executemany(
            """
            INSERT INTO book_quality_alerts (
                book_id, file_name, stage, verdict, score,
                chunk_index, issue_code, affected_pages, message, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )

    return {
        "rows": len(rows_to_insert),
        "books": len({r[0] for r in rows_to_insert}),
        "reject_rows": sum(1 for r in rows_to_insert if r[3] == "reject"),
        "warn_rows": sum(1 for r in rows_to_insert if r[3] == "warn"),
    }


def sync_book_quality_alerts(db_path: Path | str, book_id: int | None = None) -> dict[str, int]:
    """Create/refresh the lean book_quality_alerts table."""
    conn = connect(db_path)
    try:
        conn.execute(BOOK_QUALITY_ALERTS_SCHEMA_SQL)
        with conn:
            return _refresh_book_quality_alerts_in_tx(conn, book_id=book_id)
    finally:
        conn.close()


def _compress_page_ranges(pages: list[int]) -> str:
    if not pages:
        return "-"
    nums = sorted(set(int(p) for p in pages))
    parts: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            parts.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    parts.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(parts)


def backfill_scan_pages_from_zips(db_path: Path | str) -> dict[str, int]:
    """Backfill scan_pages table for already-completed books from their chunk ZIPs."""
    conn = connect(db_path)
    books_done = 0
    pages_upserted = 0
    try:
        ensure_scan_pages_schema(conn)
        books = conn.execute(
            "SELECT id, file_name, output_dir, merged_md_path FROM books WHERE status = 'done' ORDER BY id"
        ).fetchall()
        for b in books:
            out_dir = Path(b["output_dir"]) if b["output_dir"] else None
            if out_dir is None or not out_dir.exists():
                continue
            merged_md = b["merged_md_path"] or str(out_dir / "document.md")
            chunks = conn.execute(
                """
                SELECT chunk_index, chunk_key, start_page, end_page, page_count,
                       overlap_leading_pages, zip_path
                FROM scan_chunks
                WHERE book_id = ? AND status = 'done'
                ORDER BY chunk_index
                """,
                (b["id"],),
            ).fetchall()
            page_records: list[dict[str, Any]] = []
            for ch in chunks:
                zp = Path(ch["zip_path"]) if ch["zip_path"] else (out_dir / "zips" / f"{ch['chunk_key']}.zip")
                qr_pages_by_local: dict[int, dict[str, Any]] = {}
                if zp.exists() and zipfile.is_zipfile(zp):
                    with zipfile.ZipFile(zp, "r") as zf:
                        if "quality_report.json" in zf.namelist():
                            qr = json.loads(zf.read("quality_report.json").decode("utf-8"))
                            for qp in qr.get("pages") or []:
                                if isinstance(qp, dict) and qp.get("pageNumber") is not None:
                                    qr_pages_by_local[int(qp["pageNumber"]) - 1] = qp
                ov = int(ch["overlap_leading_pages"] or 0)
                start_p = int(ch["start_page"])
                p_cnt = int(ch["page_count"])
                for local_idx in range(ov, p_cnt):
                    global_p = start_p + local_idx
                    page_md = out_dir / "pages" / f"page_{global_p:04d}.md"
                    qp = qr_pages_by_local.get(local_idx) or {}
                    page_records.append(
                        {
                            "pageNumber": global_p,
                            "chunkIndex": int(ch["chunk_index"]),
                            "chunkKey": str(ch["chunk_key"]),
                            "localPageNumber": local_idx + 1,
                            "pageMdPath": str(page_md),
                            "mergedMdPath": str(merged_md),
                            "zipPath": str(zp),
                            "charCount": qp.get("charCount"),
                            "imageCount": qp.get("imageCount"),
                            "isEmpty": bool(qp.get("isEmpty", False)),
                            "garbledRatio": qp.get("garbledRatio"),
                            "hasRepetitionLoop": bool(qp.get("hasRepetitionLoop", False)),
                            "hasBrokenMarkdown": bool(qp.get("hasBrokenMarkdown", False)),
                            "avgLayoutScore": qp.get("avgLayoutScore"),
                            "minLayoutScore": qp.get("minLayoutScore"),
                            "detectedAngle": qp.get("detectedAngle"),
                            "issues": list(qp.get("issues") or []),
                        }
                    )
            if page_records:
                sync_book_scan_state(db_path, b["file_name"], page_records=page_records)
                books_done += 1
                pages_upserted += len(page_records)
        return {"books": books_done, "pages": pages_upserted}
    finally:
        conn.close()


def export_low_quality_pages_index(
    db_path: Path | str,
    *,
    md_path: Path | str = Path("output/low_quality_pages_index.md"),
    json_path: Path | str = Path("output/low_quality_pages_index.json"),
) -> dict[str, Any]:
    """Export unified low-quality page & output-artifact location ledger (MD + JSON)."""
    conn = connect(db_path)
    try:
        ensure_scan_pages_schema(conn)
        rows = conn.execute(
            """
            SELECT *
            FROM v_low_quality_pages
            ORDER BY
                CASE WHEN scan_status = 'done' THEN 0 ELSE 1 END,
                COALESCE(pre_score, 100) ASC,
                book_id ASC,
                page_number ASC
            """
        ).fetchall()

        total_books_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_pdfs,
                SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_pdfs
            FROM books
            WHERE file_ext = '.pdf'
            """
        ).fetchone()
    finally:
        conn.close()

    by_book: dict[int, dict[str, Any]] = {}
    for r in rows:
        bid = int(r["book_id"])
        entry = by_book.get(bid)
        if entry is None:
            entry = {
                "bookId": bid,
                "fileName": r["file_name"],
                "sourcePdfPath": r["source_pdf_path"],
                "scanStatus": r["scan_status"],
                "preVerdict": r["pre_verdict"],
                "preScore": r["pre_score"],
                "outputDir": r["output_dir"],
                "mergedMdPath": r["merged_md_path"],
                "preSeverePages": [],
                "preWarnPages": [],
                "ocrIssuePages": [],
                "pages": [],
            }
            by_book[bid] = entry

        pre_issues = json.loads(r["pre_issues_json"] or "[]")
        ocr_issues = json.loads(r["ocr_issues_json"] or "[]")
        pnum = int(r["page_number"])
        if r["pre_page_verdict"] == "reject":
            entry["preSeverePages"].append(pnum)
        elif r["has_pre_issues"]:
            entry["preWarnPages"].append(pnum)
        if r["has_ocr_issues"]:
            entry["ocrIssuePages"].append(pnum)

        entry["pages"].append(
            {
                "pageNumber": pnum,
                "prePageVerdict": r["pre_page_verdict"],
                "preIssues": pre_issues,
                "effectiveDpi": r["effective_dpi"],
                "sharpnessScore": r["sharpness_score"],
                "contrast": r["contrast"],
                "preGarbledRatio": r["pre_garbled_ratio"],
                "ocrIssues": ocr_issues,
                "ocrCharCount": r["ocr_char_count"],
                "ocrImageCount": r["ocr_image_count"],
                "ocrIsEmpty": bool(r["ocr_is_empty"]) if r["ocr_is_empty"] is not None else None,
                "ocrAvgLayoutScore": r["ocr_avg_layout_score"],
                "chunkKey": r["chunk_key"],
                "pageMdPath": r["page_md_path"],
                "zipPath": r["zip_path"],
            }
        )

    books_list = list(by_book.values())
    done_books = [b for b in books_list if b["scanStatus"] == "done"]
    pending_books = [b for b in books_list if b["scanStatus"] != "done"]

    now = _now_iso()
    payload = {
        "generatedAt": now,
        "dbPath": str(db_path),
        "summary": {
            "totalPdfs": int(total_books_row["total_pdfs"] or 0),
            "donePdfs": int(total_books_row["done_pdfs"] or 0),
            "booksWithProblemPages": len(books_list),
            "doneBooksWithProblemPages": len(done_books),
            "totalProblemPageRows": len(rows),
            "totalOcrIssuePageRows": sum(len(b["ocrIssuePages"]) for b in done_books),
        },
        "books": books_list,
    }

    j_out = Path(json_path)
    j_out.parent.mkdir(parents=True, exist_ok=True)
    j_tmp = j_out.with_suffix(".json.tmp")
    j_tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    j_tmp.replace(j_out)

    lines: list[str] = [
        "# 低质量书籍具体问题页与产物位置索引",
        "",
        f"- **更新时间**：`{now}`",
        f"- **状态库**：`{db_path}`（表 `scan_pages` + 视图 `v_low_quality_pages`）",
        f"- **全量结构化 JSON**：`{json_path}`",
        f"- **扫描进度**：已完成 `{payload['summary']['donePdfs']}` / `{payload['summary']['totalPdfs']}` 本 PDF",
        f"- **已扫描书中的问题页（含预检缺陷与 OCR 事后告警）**：`{len(done_books)}` 本（其中 OCR 事后告警页 `{payload['summary']['totalOcrIssuePageRows']}` 页）",
        f"- **待扫描书中的预检低质量书**：`{len(pending_books)}` 本",
        "",
        "---",
        "",
        "## 一、已扫描完成书籍（精确到单页产物 `pages/page_XXXX.md`）",
        "",
    ]

    if not done_books:
        lines.append("_暂无已扫描完成的含问题页书籍。_")
        lines.append("")
    else:
        for b in done_books:
            lines.append(f"### [{b['bookId']}] {b['fileName']}")
            lines.append(f"- **整书状态**：`{b['scanStatus']}` | 预检=`{b['preVerdict']}` (score=`{b['preScore']}`)")
            lines.append(f"- **源 PDF**：`{b['sourcePdfPath']}`")
            lines.append(f"- **输出目录**：`{b['outputDir']}`")
            lines.append(f"- **整书合并产物**：`{b['mergedMdPath']}`")
            lines.append(f"- **预检严重缺陷页 ({len(b['preSeverePages'])} 页)**：`{_compress_page_ranges(b['preSeverePages'])}`")
            lines.append(f"- **预检告警页 ({len(b['preWarnPages'])} 页)**：`{_compress_page_ranges(b['preWarnPages'])}`")
            lines.append(f"- **OCR 事后告警页 ({len(b['ocrIssuePages'])} 页，原书全局页码)**：`{_compress_page_ranges(b['ocrIssuePages'])}`")
            lines.append("")

            # Prioritize OCR-flagged pages first, then precheck severe pages, then warn pages (cap table at 60 rows per book; JSON has 100%)
            prioritized = sorted(
                b["pages"],
                key=lambda x: (
                    0 if x["ocrIssues"] else (1 if x["prePageVerdict"] == "reject" else 2),
                    x["pageNumber"],
                ),
            )
            shown = prioritized[:60]
            lines.append("| 原书页码 | 预检问题 | OCR 事后告警 | 字数/图数/置信度 | 对应单页产物位置 |")
            lines.append("| ---: | --- | --- | --- | --- |")
            for pg in shown:
                pre_str = ", ".join(pg["preIssues"]) if pg["preIssues"] else "-"
                ocr_str = ", ".join(pg["ocrIssues"]) if pg["ocrIssues"] else "clean"
                sc = f"{pg['ocrAvgLayoutScore']:.2f}" if pg["ocrAvgLayoutScore"] is not None else "-"
                stats_str = f"{pg['ocrCharCount'] if pg['ocrCharCount'] is not None else '-'}字 / {pg['ocrImageCount'] if pg['ocrImageCount'] is not None else '-'}图 / {sc}"
                md_loc = f"`{pg['pageMdPath']}`" if pg["pageMdPath"] else "-"
                lines.append(f"| p.{pg['pageNumber']} | `{pre_str}` | `{ocr_str}` | {stats_str} | {md_loc} |")
            if len(prioritized) > len(shown):
                lines.append(
                    f"\n> 注：本书共 `{len(prioritized)}` 个记录页，上表已优先展示全部 OCR 事后告警页与前 `{len(shown)}` 条重点页；其余明细见 `{json_path}` 或 SQLite `v_low_quality_pages`。"
                )
            lines.append("")

    lines.extend(
        [
            "---",
            "",
            "## 二、待扫描低质量书籍（按预检分从低到高，扫完后自动回填产物路径）",
            "",
            "| ID | 预检分 | 判定 | 严重页数 | 告警页数 | 严重缺陷页码区间 | 书名 |",
            "| ---: | ---: | --- | ---: | ---: | --- | --- |",
        ]
    )
    for b in pending_books:
        sev_rng = _compress_page_ranges(b["preSeverePages"])
        if len(sev_rng) > 55:
            sev_rng = sev_rng[:52] + "..."
        lines.append(
            f"| {b['bookId']} | {b['preScore']} | `{b['preVerdict']}` | "
            f"{len(b['preSeverePages'])} | {len(b['preWarnPages'])} | `{sev_rng}` | {b['fileName']} |"
        )
    lines.append("")

    m_out = Path(md_path)
    m_out.parent.mkdir(parents=True, exist_ok=True)
    m_tmp = m_out.with_suffix(".md.tmp")
    m_tmp.write_text("\n".join(lines), encoding="utf-8")
    m_tmp.replace(m_out)
    return payload["summary"]


def _cmd_summary(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        print(f"=== 数据库总览: {db_path} ===")
        for row in conn.execute("SELECT * FROM v_scan_progress"):
            print(
                f"  status={row['status']:<10s} | 书籍={row['book_count']:>3d} "
                f"(标记={row['flagged_count']:>2d}) | 总页数={row['total_pages']:>6d} "
                f"| 分块={row['done_chunks']}/{row['total_chunks']}"
            )

        stats = conn.execute(
            """
            SELECT
                SUM(CASE WHEN use_doc_unwarping = 1 AND min_pixels IS NOT NULL THEN 1 ELSE 0 END) AS both_cnt,
                SUM(CASE WHEN use_doc_unwarping = 1 AND min_pixels IS NULL THEN 1 ELSE 0 END) AS unwarp_only,
                SUM(CASE WHEN use_doc_unwarping = 0 AND min_pixels IS NOT NULL THEN 1 ELSE 0 END) AS minpx_only,
                SUM(CASE WHEN visual_ocr_only = 1 THEN 1 ELSE 0 END) AS visual_only,
                (SELECT COUNT(*) FROM book_precheck_issues) AS issue_rows,
                (SELECT COUNT(*) FROM book_sampled_pages) AS page_rows
            FROM books
            """
        ).fetchone()
        print("\n=== 参数标记分布 ===")
        print(f"  双开 (useDocUnwarping + minPixels): {stats['both_cnt']} 本")
        print(f"  仅开启 useDocUnwarping:              {stats['unwarp_only']} 本")
        print(f"  仅设置 minPixels:                    {stats['minpx_only']} 本")
        print(f"  文本层乱码 (visual_ocr_only):        {stats['visual_only']} 本")
        print(f"  明细记录数: issues={stats['issue_rows']} 条, sampled_pages={stats['page_rows']} 页")
    finally:
        conn.close()


def _cmd_list(db_path: Path, flagged_only: bool) -> None:
    conn = connect(db_path)
    try:
        if flagged_only:
            rows = conn.execute("SELECT * FROM v_flagged_books").fetchall()
            print(f"=== 标记书籍清单（共 {len(rows)} 本）===")
            for r in rows:
                unwarp = "Y" if r["use_doc_unwarping"] else "-"
                minpx = str(r["min_pixels"]) if r["min_pixels"] is not None else "-"
                vis = "Y" if r["visual_ocr_only"] else "-"
                print(
                    f"  id={r['id']:>2d} | score={r['pre_score']:>2d} | unwarp={unwarp} | "
                    f"minPx={minpx:<6s} | visOnly={vis} | {r['non_page_issues']} | {r['file_name']}"
                )
        else:
            rows = conn.execute(
                "SELECT id, source_index, status, pre_score, page_count, is_flagged, use_doc_unwarping, min_pixels, file_name FROM books ORDER BY id"
            ).fetchall()
            print(f"=== 全部文件清单（共 {len(rows)} 个）===")
            for r in rows:
                print(
                    f"  id={r['id']:>2d} | {r['status']:<8s} | score={str(r['pre_score']):>4s} | "
                    f"pages={str(r['page_count']):>4s} | flag={r['is_flagged']} | {r['file_name']}"
                )
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="PDF 批量扫描状态 SQLite 数据库管理工具")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 数据库路径（默认 scan_state.db）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_import = sub.add_parser("import", help="初始化数据库并导入质检报告与参数标记")
    p_import.add_argument(
        "--quality-report",
        default="output/source_books_quality_report.json",
        help="预检汇总 JSON 路径",
    )
    p_import.add_argument(
        "--profiles",
        default="scan_profiles.json",
        help="参数标记 JSON 路径",
    )

    sub.add_parser("summary", help="查看数据库总体状态与参数分布")

    p_list = sub.add_parser("list", help="列出书籍记录")
    p_list.add_argument("--flagged", action="store_true", help="仅列出已标记的特殊书籍")

    p_set = sub.add_parser("set-override", help="修改单本书的 useDocUnwarping / minPixels 参数")
    p_set.add_argument("book_id", type=int, help="books 表中的 id")
    p_set.add_argument("--unwarp", choices=["true", "false"], default=None)
    p_set.add_argument("--min-pixels", type=int, default=None)
    p_set.add_argument("--clear-min-pixels", action="store_true")
    p_set.add_argument("--notes", default=None)

    sub.add_parser("backfill-pages", help="从已完成书籍的 zips/ 回填逐页 OCR 质检与产物路径到 scan_pages 表")

    p_exp = sub.add_parser("export-quality-index", help="导出低质量书籍问题页与产物位置索引 (MD + JSON)")
    p_exp.add_argument("--md", default="output/low_quality_pages_index.md", help="Markdown 索引输出路径")
    p_exp.add_argument("--json", default="output/low_quality_pages_index.json", help="JSON 索引输出路径")

    sub.add_parser("sync-alerts", help="重建/同步 book_quality_alerts 表（集中存放 reject+warn 书籍错误信息）")

    args = parser.parse_args()
    db_path = Path(args.db)

    if args.cmd == "import":
        res = import_from_reports(
            db_path=db_path,
            quality_report_path=args.quality_report,
            profiles_path=args.profiles,
        )
        print(f"[导入完成] {db_path}: {json.dumps(res, ensure_ascii=False)}")
        _cmd_summary(db_path)
        return 0

    if args.cmd == "summary":
        _cmd_summary(db_path)
        return 0

    if args.cmd == "list":
        _cmd_list(db_path, flagged_only=args.flagged)
        return 0

    if args.cmd == "set-override":
        unwarp_val = None if args.unwarp is None else (args.unwarp == "true")
        new_payload = update_book_overrides(
            db_path,
            args.book_id,
            use_doc_unwarping=unwarp_val,
            min_pixels=args.min_pixels,
            clear_min_pixels=args.clear_min_pixels,
            notes=args.notes,
        )
        print(f"[已更新] book_id={args.book_id} -> {json.dumps(new_payload, ensure_ascii=False)}")
        return 0

    if args.cmd == "backfill-pages":
        res = backfill_scan_pages_from_zips(db_path)
        print(f"[回填完成] {json.dumps(res, ensure_ascii=False)}")
        return 0

    if args.cmd == "export-quality-index":
        summary = export_low_quality_pages_index(db_path, md_path=args.md, json_path=args.json)
        print(f"[已导出] md={args.md}, json={args.json} | {json.dumps(summary, ensure_ascii=False)}")
        return 0

    if args.cmd == "sync-alerts":
        res = sync_book_quality_alerts(db_path)
        print(f"[已同步 book_quality_alerts] {json.dumps(res, ensure_ascii=False)}")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
