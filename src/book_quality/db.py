from __future__ import annotations

import argparse
import json
import sqlite3
import zipfile
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from book_quality.config import FORCED_DISABLED_OPTIONS
from book_quality.page_ranges import format_page_ranges
from book_quality.rules import compute_effective_payload
from book_quality.store import DEFAULT_DB_PATH, QualityStore, SCHEMA_SQL, connect, init_db

# Re-exported so callers importing from db find them cleanly.
__all__ = [
    "DEFAULT_DB_PATH",
    "SCHEMA_SQL",
    "connect",
    "init_db",
    "compute_effective_payload",
    "get_book_ocr_profile",
    "build_chunk_ocr_payload",
    "list_books_for_batch",
    "update_book_overrides",
    "sync_book_scan_state",
    "sync_book_quality_alerts",
    "backfill_scan_pages_from_zips",
    "export_low_quality_pages_index",
]


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def get_book_ocr_profile(db_path: Path | str, file_name: str) -> dict[str, Any] | None:
    """Fetch a book's recorded OCR payload, precheck metadata, and per-page flags from SQLite."""
    conn = connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(books)")}
        if not cols:
            return None
        insp_col = "inspection_mode" if "inspection_mode" in cols else "'full_page' AS inspection_mode"
        mtime_col = "file_mtime_ns" if "file_mtime_ns" in cols else "NULL AS file_mtime_ns"
        policy_col = "precheck_policy_hash" if "precheck_policy_hash" in cols else "NULL AS precheck_policy_hash"
        row = conn.execute(
            f"""
            SELECT
                id, file_name, file_path, file_size_bytes, status, is_flagged, tags_json,
                page_count, document_type, pre_passed, pre_verdict, pre_score,
                pre_checked_at, {insp_col}, {mtime_col}, {policy_col},
                use_doc_orientation_classify, use_doc_unwarping,
                min_pixels, max_pixels, visual_ocr_only,
                extra_ocr_payload_json, effective_ocr_payload_json, notes, output_dir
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
            "fileSizeBytes": row["file_size_bytes"],
            "fileMtimeNs": row["file_mtime_ns"],
            "precheckPolicyHash": row["precheck_policy_hash"],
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
    """Compute optimal OCR optionalPayload for a specific [start_page, end_page] chunk."""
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
    """Delegate parameter override updates to QualityStore.update_tags."""
    return QualityStore(db_path).update_tags(
        book_id,
        use_doc_unwarping=use_doc_unwarping,
        min_pixels=min_pixels,
        clear_min_pixels=clear_min_pixels,
        notes=notes,
    )


def _replace_plans_in_tx(
    conn: sqlite3.Connection,
    book_id: int,
    plans: list[dict[str, Any]],
    now: str,
) -> None:
    conn.execute("DELETE FROM scan_chunks WHERE book_id = ?", (book_id,))
    if plans:
        rows = []
        for p in plans:
            idx = int(p["index"])
            sp = int(p.get("start_page", p.get("startPage")))
            ep = int(p.get("end_page", p.get("endPage")))
            cnt = int(p.get("page_count", p.get("pageCount") or (ep - sp + 1)))
            ov = int(p.get("overlap_leading_pages", p.get("overlapLeadingPages") or 0))
            reason = p.get("split_reason", p.get("splitReason"))
            title = p.get("start_title", p.get("startTitle"))
            rows.append((book_id, idx, f"part_{idx:02d}_p{sp:04d}-{ep:04d}", sp, ep, cnt, ov, reason, title, now))
        conn.executemany(
            """
            INSERT INTO scan_chunks (
                book_id, chunk_index, chunk_key, start_page, end_page, page_count,
                overlap_leading_pages, split_reason, start_title, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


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
    _connection: sqlite3.Connection | None = None,
) -> None:
    """Update chunk/page/book scan state in SQLite inside a single transaction."""
    owns_connection = _connection is None
    conn = connect(db_path) if owns_connection else _connection
    now = _now_iso()
    try:
        if owns_connection:
            conn.execute("BEGIN IMMEDIATE")
        elif not conn.in_transaction:
            raise ValueError("Caller connection requires an active write transaction")

        row = conn.execute("SELECT id, started_at FROM books WHERE file_name = ?", (file_name,)).fetchone()
        if row is None:
            return
        book_id = int(row["id"])

        with conn if owns_connection else nullcontext():
            if plans is not None:
                _replace_plans_in_tx(conn, book_id, plans, now)

            if chunk_record is not None:
                plan = chunk_record["plan"]
                idx = int(plan["index"])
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
                        updated_at = ?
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
                    "UPDATE books SET total_chunks = ?, done_chunks = ?, failed_chunks = ?, updated_at = ? WHERE id = ?",
                    (counts["total_c"] or 0, counts["done_c"] or 0, counts["fail_c"] or 0, now, book_id),
                )

            if status == "done" and total_merged_pages is not None:
                conn.execute("DELETE FROM scan_pages WHERE book_id=? AND page_number>?", (book_id, total_merged_pages))
            if page_records:
                conn.executemany(
                    """
                    INSERT INTO scan_pages (
                        book_id, page_number, chunk_index, chunk_key, local_page_number,
                        page_md_path, merged_md_path, zip_path,
                        ocr_char_count, ocr_image_count, ocr_is_empty, ocr_garbled_ratio,
                        ocr_has_repetition, ocr_has_broken_md,
                        ocr_avg_layout_score, ocr_min_layout_score, ocr_detected_angle,
                        ocr_issues_json, has_ocr_issues, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id, page_number) DO UPDATE SET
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
                        )
                        for pr in page_records
                    ],
                )

            if status is not None or output_dir is not None or merged_md_path is not None or last_error is not None:
                started_at = row["started_at"] or (now if status == "scanning" else None)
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
                _refresh_book_quality_alerts_in_tx(conn, book_id=book_id, now=now)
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
                (bid, b["file_name"], "ocr", verdict, ch["ocr_score"], c_idx, code, format_page_ranges(g_pages) or "-", str(iss.get("message") or ""), ts)
            )

    pre_rej_ids = [bid for bid, b in books.items() if b["pre_verdict"] == "reject" or b["pre_passed"] == 0]
    if pre_rej_ids:
        ph = ",".join("?" for _ in pre_rej_ids)
        pre_map: dict[int, list[sqlite3.Row]] = {}
        for ir in conn.execute(
            f"SELECT book_id, code, message, affected_pages_json FROM book_precheck_issues WHERE is_page_limit_only = 0 AND book_id IN ({ph})",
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
                    (bid, b["file_name"], "precheck", "reject", b["pre_score"], 0, code, format_page_ranges(pgs) or "-", str(ir["message"] or ""), ts)
                )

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
    QualityStore(db_path).init_schema()
    conn = connect(db_path)
    try:
        with conn:
            return _refresh_book_quality_alerts_in_tx(conn, book_id=book_id)
    finally:
        conn.close()


def backfill_scan_pages_from_zips(db_path: Path | str) -> dict[str, int]:
    """Backfill scan_pages table for already-completed books from their chunk ZIPs."""
    QualityStore(db_path).init_schema()
    conn = connect(db_path)
    books_done = 0
    pages_upserted = 0
    try:
        books = conn.execute(
            "SELECT id, file_name, output_dir, merged_md_path FROM books WHERE status = 'done' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    for b in books:
        out_dir = Path(b["output_dir"]) if b["output_dir"] else None
        if out_dir is None or not out_dir.exists():
            continue
        merged_md = b["merged_md_path"] or str(out_dir / "document.md")
        conn2 = connect(db_path)
        try:
            chunks = conn2.execute(
                """
                SELECT chunk_index, chunk_key, start_page, end_page, page_count, overlap_leading_pages, zip_path
                FROM scan_chunks WHERE book_id = ? AND status = 'done' ORDER BY chunk_index
                """,
                (b["id"],),
            ).fetchall()
        finally:
            conn2.close()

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
                qp = qr_pages_by_local.get(local_idx) or {}
                page_records.append(
                    {
                        "pageNumber": global_p,
                        "chunkIndex": int(ch["chunk_index"]),
                        "chunkKey": str(ch["chunk_key"]),
                        "localPageNumber": local_idx + 1,
                        "pageMdPath": str(out_dir / "pages" / f"page_{global_p:04d}.md"),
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


def export_low_quality_pages_index(
    db_path: Path | str,
    *,
    md_path: Path | str = Path("output/low_quality_pages_index.md"),
    json_path: Path | str = Path("output/low_quality_pages_index.json"),
) -> dict[str, Any]:
    """Export unified low-quality page & output-artifact location ledger (MD + JSON)."""
    QualityStore(db_path).init_schema()
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM v_low_quality_pages
            ORDER BY
                CASE WHEN scan_status = 'done' THEN 0 ELSE 1 END,
                COALESCE(pre_score, 100) ASC,
                book_id ASC,
                page_number ASC
            """
        ).fetchall()
        total_books_row = conn.execute(
            "SELECT COUNT(*) AS total_pdfs, SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_pdfs FROM books WHERE file_ext = '.pdf'"
        ).fetchone()
    finally:
        conn.close()

    by_book: dict[int, dict[str, Any]] = {}
    for r in rows:
        bid = int(r["book_id"])
        entry = by_book.setdefault(
            bid,
            {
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
            },
        )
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
                "preIssues": json.loads(r["pre_issues_json"] or "[]"),
                "effectiveDpi": r["effective_dpi"],
                "sharpnessScore": r["sharpness_score"],
                "contrast": r["contrast"],
                "preGarbledRatio": r["pre_garbled_ratio"],
                "ocrIssues": json.loads(r["ocr_issues_json"] or "[]"),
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
        f"- **已扫描书中的问题页**：`{len(done_books)}` 本（OCR 事后告警页 `{payload['summary']['totalOcrIssuePageRows']}` 页）",
        f"- **待扫描书中的预检低质量书**：`{len(pending_books)}` 本",
        "",
        "---",
        "",
        "## 一、已扫描完成书籍",
        "",
    ]
    if not done_books:
        lines.extend(["_暂无已扫描完成的含问题页书籍。_", ""])
    else:
        for b in done_books:
            lines.extend([
                f"### [{b['bookId']}] {b['fileName']}",
                f"- **整书状态**：`{b['scanStatus']}` | 预检=`{b['preVerdict']}` (score=`{b['preScore']}`)",
                f"- **源 PDF**：`{b['sourcePdfPath']}`",
                f"- **整书合并产物**：`{b['mergedMdPath']}`",
                f"- **预检严重缺陷页 ({len(b['preSeverePages'])})**：`{format_page_ranges(b['preSeverePages']) or '-'}`",
                f"- **预检告警页 ({len(b['preWarnPages'])})**：`{format_page_ranges(b['preWarnPages']) or '-'}`",
                f"- **OCR 事后告警页 ({len(b['ocrIssuePages'])})**：`{format_page_ranges(b['ocrIssuePages']) or '-'}`",
                "",
                "| 原书页码 | 预检问题 | OCR 事后告警 | 字数/图数/置信度 | 对应单页产物位置 |",
                "| ---: | --- | --- | --- | --- |",
            ])
            prioritized = sorted(
                b["pages"],
                key=lambda x: (0 if x["ocrIssues"] else (1 if x["prePageVerdict"] == "reject" else 2), x["pageNumber"]),
            )
            for pg in prioritized[:60]:
                pre_str = ", ".join(pg["preIssues"]) if pg["preIssues"] else "-"
                ocr_str = ", ".join(pg["ocrIssues"]) if pg["ocrIssues"] else "clean"
                sc = f"{pg['ocrAvgLayoutScore']:.2f}" if pg["ocrAvgLayoutScore"] is not None else "-"
                stats_str = f"{pg['ocrCharCount'] if pg['ocrCharCount'] is not None else '-'}字 / {pg['ocrImageCount'] if pg['ocrImageCount'] is not None else '-'}图 / {sc}"
                md_loc = f"`{pg['pageMdPath']}`" if pg["pageMdPath"] else "-"
                lines.append(f"| p.{pg['pageNumber']} | `{pre_str}` | `{ocr_str}` | {stats_str} | {md_loc} |")
            lines.append("")

    lines.extend([
        "---",
        "",
        "## 二、待扫描低质量书籍",
        "",
        "| ID | 预检分 | 判定 | 严重页数 | 告警页数 | 严重缺陷页码区间 | 书名 |",
        "| ---: | ---: | --- | ---: | ---: | --- | --- |",
    ])
    for b in pending_books:
        sev_rng = format_page_ranges(b["preSeverePages"]) or "-"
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PDF 批量扫描状态 SQLite 数据库管理工具")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="SQLite 数据库路径（默认 scan_state.db）")
    sub = parser.add_subparsers(dest="cmd", required=True)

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

    sub.add_parser("sync-alerts", help="重建/同步 book_quality_alerts 表")

    args = parser.parse_args(argv)
    db_path = Path(args.db)

    if args.cmd == "summary":
        summary = QualityStore(db_path).get_summary()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list":
        rows = QualityStore(db_path).query_books(flagged_only=args.flagged)
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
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
        print(f"[回填完成] {json.dumps(backfill_scan_pages_from_zips(db_path), ensure_ascii=False)}")
        return 0

    if args.cmd == "export-quality-index":
        summary = export_low_quality_pages_index(db_path, md_path=args.md, json_path=args.json)
        print(f"[已导出] md={args.md}, json={args.json} | {json.dumps(summary, ensure_ascii=False)}")
        return 0

    if args.cmd == "sync-alerts":
        print(f"[已同步 book_quality_alerts] {json.dumps(sync_book_quality_alerts(db_path), ensure_ascii=False)}")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
