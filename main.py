from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from db import (
    build_chunk_ocr_payload,
    export_low_quality_pages_index,
    get_book_ocr_profile,
    list_books_for_batch,
    sync_book_scan_state,
)
from ocr_client import (
    AutoDlOcrClient,
    PdOcrClient,
    ScanClientError,
    build_effective_ocr_payload,
    merge_chunk_results,
)
from splitter import ChunkPlan, materialize_chunk_pdfs, plan_semantic_chunks

_INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DB_WRITE_LOCK = threading.Lock()


class _SubmitStagger:
    """Thread-safe minimum spacing between upstream job submissions to avoid burst 500s."""

    def __init__(self, min_interval_sec: float = 0.5) -> None:
        self.min_interval = max(0.0, float(min_interval_sec))
        self._lock = threading.Lock()
        self._last_ts = 0.0

    def wait_turn(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            gap = self._last_ts + self.min_interval - now
            if gap > 0:
                time.sleep(gap)
            self._last_ts = time.monotonic()


def _sync_db_locked(db_path: Path | None, *args: Any, **kwargs: Any) -> None:
    if db_path is None:
        return
    with _DB_WRITE_LOCK:
        sync_book_scan_state(db_path, *args, **kwargs)


def _read_quality_from_zip(zip_path: Path) -> dict[str, Any] | None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if "quality_report.json" in zf.namelist():
                return json.loads(zf.read("quality_report.json").decode("utf-8"))
    except Exception:
        return None
    return None


def _parse_page_range(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    parts = raw.strip().split("-", maxsplit=1)
    if len(parts) == 1:
        p = int(parts[0])
        return (p, p)
    start, end = int(parts[0]), int(parts[1])
    if start < 1 or end < start:
        raise argparse.ArgumentTypeError(f"Invalid page range: {raw!r}")
    return (start, end)


def _safe_short_stem(stem: str, max_len: int = 48) -> str:
    cleaned = _INVALID_WIN_CHARS.sub("_", stem)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned or "book"


def _resolve_book_output_dir(
    pdf_file: Path,
    *,
    output_arg: str | None,
    is_multi: bool,
    book_profile: dict[str, Any] | None,
) -> Path:
    if book_profile and book_profile.get("outputDir"):
        return Path(book_profile["outputDir"])
    if output_arg:
        base = Path(output_arg)
        if not is_multi:
            return base
    else:
        base = Path("output") / ("books" if is_multi else "")
    short = _safe_short_stem(pdf_file.stem, max_len=48)
    if book_profile and book_profile.get("bookId") is not None:
        folder = f"{int(book_profile['bookId']):03d}_{short}"
    else:
        folder = short
    return base / folder


def _load_scan_profiles(path: Path) -> dict[str, dict[str, Any]]:
    """Load per-book OCR overrides indexed by PDF filename from scan_profiles.json."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    by_name: dict[str, dict[str, Any]] = {}
    default_payload = dict(raw.get("defaultPayload") or {})
    for entry in raw.get("markedBooks", []):
        name = entry.get("name")
        if not name:
            continue
        payload = dict(entry.get("ocrPayload") or {})
        if not payload:
            payload = {**default_payload, **dict(entry.get("overrides") or {})}
        by_name[name] = {
            "payload": payload,
            "overrides": dict(entry.get("overrides") or {}),
            "tags": list(entry.get("tags") or []),
            "note": entry.get("note", ""),
        }
    return by_name


def _load_manifest(path: Path) -> dict[str, Any]:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"chunks": {}}


def _save_manifest(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _format_payload_tag(payload: dict[str, Any]) -> str:
    tags: list[str] = []
    if payload.get("useDocUnwarping"):
        tags.append("unwarp")
    if payload.get("minPixels"):
        tags.append(f"minPx={payload['minPixels']}")
    if payload.get("repetitionPenalty"):
        tags.append(f"repPen={payload['repetitionPenalty']}")
    return ",".join(tags) if tags else "normal"


def _print_split_plan(
    pdf_name: str,
    total_pages: int,
    plans: list[ChunkPlan],
    chunk_payloads: list[dict[str, Any]] | None = None,
) -> None:
    print(f"\n=== 语义切分方案: {pdf_name} (共 {total_pages} 页 -> {len(plans)} 块) ===", flush=True)
    for idx, p in enumerate(plans):
        overlap_note = f" [含前重叠 {p.overlap_leading_pages} 页]" if p.overlap_leading_pages else ""
        title_note = f" | 起始标题: {p.start_title}" if p.start_title else ""
        p_tag = f" | [{_format_payload_tag(chunk_payloads[idx])}]" if chunk_payloads else ""
        print(
            f"  Part {p.index:02d}: p.{p.start_page:>4d}-{p.end_page:<4d} "
            f"({p.page_count:>3d} 页){overlap_note}{p_tag} | 依据: {p.split_reason}{title_note}",
            flush=True,
        )


def _load_remote_stage(stage_dir: Path | None, book_id: int | None) -> dict[str, Any] | None:
    if stage_dir is None or book_id is None:
        return None
    marker = stage_dir / f"book_{int(book_id):03d}.json"
    if not marker.exists():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_saved_plans_from_db(
    db_path: Path | None,
    book_id: int | None,
    expected_pages: int | None,
) -> list[ChunkPlan] | None:
    """Restore previously saved chunk boundaries from scan_chunks so resumed books skip re-planning."""
    if db_path is None or book_id is None:
        return None
    import sqlite3

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        rows = conn.execute(
            """
            SELECT chunk_index, start_page, end_page, overlap_leading_pages, split_reason, start_title
            FROM scan_chunks
            WHERE book_id = ?
            ORDER BY chunk_index ASC
            """,
            (int(book_id),),
        ).fetchall()
    except Exception:
        return None
    finally:
        conn.close()

    if not rows:
        return None
    plans: list[ChunkPlan] = []
    prev_end = 0
    for idx_i, r in enumerate(rows, start=1):
        c_idx, s_p, e_p, ov, reason, title = (
            int(r[0]),
            int(r[1]),
            int(r[2]),
            int(r[3] or 0),
            str(r[4] or "db-restored"),
            r[5],
        )
        l_start = s_p + ov
        if c_idx != idx_i or l_start != prev_end + 1 or e_p < l_start:
            return None
        plans.append(
            ChunkPlan(
                index=c_idx,
                start_page=s_p,
                end_page=e_p,
                logical_start_page=l_start,
                logical_end_page=e_p,
                overlap_leading_pages=ov,
                split_reason=reason,
                start_title=title,
            )
        )
        prev_end = e_p
    if expected_pages is not None and prev_end != expected_pages:
        return None
    return plans


def _peek_staged_endpoint(stage_dir: Path | None, book_id: int | None) -> str | None:
    meta = _load_remote_stage(stage_dir, book_id)
    if not isinstance(meta, dict):
        return None
    ep = str(meta.get("endpoint") or "").rstrip("/")
    return ep or None


def _cleanup_remote_stage_async(stage_dir: Path | None, book_id: int | None) -> None:
    if stage_dir is None or book_id is None:
        return
    marker = stage_dir / f"book_{int(book_id):03d}.json"
    if not marker.exists():
        return
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except Exception:
        meta = None
    marker.unlink(missing_ok=True)
    if not isinstance(meta, dict):
        return
    ssh_host = meta.get("sshHost")
    remote_dir = meta.get("remoteDir")
    if ssh_host and remote_dir and str(remote_dir).startswith("/root/autodl-tmp/"):
        def _rm() -> None:
            try:
                ssh_bin = (
                    r"C:\Program Files\Git\usr\bin\ssh.exe"
                    if Path(r"C:\Program Files\Git\usr\bin\ssh.exe").exists()
                    else (shutil.which("ssh") or "ssh")
                )
                subprocess.run(
                    [ssh_bin, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", str(ssh_host), f"rm -rf {remote_dir}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                    check=False,
                )
            except Exception:
                pass
        threading.Thread(target=_rm, daemon=True).start()


def _process_single_chunk(
    *,
    client: PdOcrClient | AutoDlOcrClient,
    pdf_name: str,
    book_tag: str,
    plan: ChunkPlan,
    chunk_pdf: Path,
    chunk_payload: dict[str, Any],
    zips_dir: Path,
    manifest: dict[str, Any],
    manifest_path: Path,
    manifest_lock: threading.Lock,
    db_path: Path | None,
    poll_interval: float,
    force: bool,
    auto_retry_repetition: bool,
    chunk_retries: int = 3,
    inflight_sem: threading.Semaphore | None = None,
    submit_stagger: _SubmitStagger | None = None,
    book_id: int | None = None,
    stage_dir: Path | None = None,
) -> tuple[int, Path, dict[str, Any]]:
    chunk_key = f"part_{plan.index:02d}_p{plan.start_page:04d}-{plan.end_page:04d}"
    log_tag = f"{book_tag}{chunk_key}"
    zip_path = zips_dir / f"{chunk_key}.zip"

    with manifest_lock:
        cached = dict(manifest.get("chunks", {}).get(chunk_key, {}))

    if not force and cached.get("status") == "done" and zip_path.exists() and zipfile.is_zipfile(zip_path):
        print(f"[{log_tag}] 已命中本地缓存，跳过上传: {zip_path.name}", flush=True)
        _sync_db_locked(db_path, pdf_name, chunk_record=cached)
        return plan.index, zip_path, cached

    # Fast synchronous mini-batch path for AutoDL FastDeploy Gateway (/layout-parsing)
    if isinstance(client, AutoDlOcrClient):
        used_payload = dict(chunk_payload)
        retry_count = int(cached.get("retryCount") or 0)
        remote_stage = _load_remote_stage(stage_dir, book_id)
        mode_desc = (
            f"staged@{remote_stage['endpoint'].rsplit('://', 1)[-1]}"
            if remote_stage and str(remote_stage.get("endpoint") or "").rstrip("/") in client.base_urls
            else client.upload_mode
        )
        print(
            f"[{log_tag}] 开始处理 {chunk_pdf.name} "
            f"(p.{plan.start_page}-{plan.end_page}, {plan.page_count} 页, "
            f"[{_format_payload_tag(used_payload)}], mode={mode_desc}/img={client.md_images})...",
            flush=True,
        )
        try:
            direct_source = chunk_pdf.resolve() != (zips_dir.parent / "chunks" / f"{chunk_key}.pdf").resolve()
            job_id, ocr_quality, bw = client.process_chunk_to_zip(
                chunk_pdf,
                zip_path,
                optional_payload=used_payload,
                inflight_sem=inflight_sem,
                submit_stagger=submit_stagger,
                retries=1 + max(0, int(chunk_retries)),
                label=log_tag,
                remote_stage=remote_stage,
                global_start_page=plan.start_page,
                source_page_offset=(plan.start_page - 1) if direct_source else 0,
                chunk_page_count=plan.page_count if direct_source else None,
            )
        except Exception as exc:
            fail_rec = {
                "chunkKey": chunk_key,
                "plan": plan.to_dict(),
                "jobId": cached.get("jobId"),
                "status": "failed",
                "chunkPdfPath": str(chunk_pdf),
                "submittedPayload": used_payload,
                "retryCount": retry_count + 1,
                "errorMsg": str(exc),
            }
            with manifest_lock:
                manifest.setdefault("chunks", {})[chunk_key] = fail_rec
                _save_manifest(manifest_path, manifest)
            _sync_db_locked(db_path, pdf_name, chunk_record=fail_rec)
            raise

        up_desc = (
            f"staged@{bw['stagedEndpoint'].rsplit('://', 1)[-1]}(http={bw['uploadHttpBytes']/1024:.1f}KB)"
            if bw.get("staged")
            else f"{bw['uploadBinaryBytes']/1024/1024:.2f}MB(原{bw['rawPdfBytes']/1024/1024:.2f}MB,省{bw['savedPct']:+.1f}%)"
        )
        print(
            f"[{log_tag}] 完成: {zip_path.name} | "
            f"up={up_desc} "
            f"dn={bw['downloadHttpBytes']/1024:.0f}KB | "
            f"imgs={bw['localCroppedImages']}(local)/{bw['serverImages']}(srv) | "
            f"{bw['elapsedSec']:.1f}s ({bw['pagesPerSec']:.2f}p/s) | "
            f"verdict={ocr_quality['verdict']} score={ocr_quality['score']}",
            flush=True,
        )
        for issue in ocr_quality.get("issues", []):
            print(f"  - [{log_tag}][{issue['severity']}] {issue['code']}: {issue['message']}", flush=True)

        record = {
            "chunkKey": chunk_key,
            "plan": plan.to_dict(),
            "jobId": job_id,
            "model": "PaddleOCR-VL-1.6-FastDeploy",
            "status": "done",
            "chunkPdfPath": str(chunk_pdf),
            "zipPath": str(zip_path),
            "submittedPayload": used_payload,
            "retryCount": retry_count,
            "bandwidth": bw,
            "ocrQualitySummary": {
                "passed": ocr_quality["passed"],
                "verdict": ocr_quality["verdict"],
                "score": ocr_quality["score"],
                "summary": ocr_quality.get("summary"),
                "issues": ocr_quality.get("issues", []),
                "suggestions": ocr_quality.get("suggestions", []),
            },
        }
        with manifest_lock:
            manifest.setdefault("chunks", {})[chunk_key] = record
            _save_manifest(manifest_path, manifest)
        _sync_db_locked(db_path, pdf_name, chunk_record=record)
        return plan.index, zip_path, record

    def _run_attempt(
        payload_to_use: dict[str, Any],
        *,
        resume_job_id: str | None = None,
        retry_count: int = 0,
        target_zip_path: Path | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        dl_target = target_zip_path or zip_path
        job_id = resume_job_id
        model_name: str | None = cached.get("model") if resume_job_id else None

        if inflight_sem is not None:
            inflight_sem.acquire()
        try:
            if job_id:
                print(f"[{log_tag}] 恢复轮询已有任务: jobId={job_id}", flush=True)
            else:
                if submit_stagger is not None:
                    submit_stagger.wait_turn()
                print(
                    f"[{log_tag}] 上传 {chunk_pdf.name} "
                    f"(p.{plan.start_page}-{plan.end_page}, {plan.page_count} 页, [{_format_payload_tag(payload_to_use)}])...",
                    flush=True,
                )
                submit_resp = client.submit_upload_job(
                    chunk_pdf,
                    optional_payload=payload_to_use,
                    enable_quality_gate=False,
                )
                job_id = submit_resp["jobId"]
                model_name = submit_resp.get("model")
                print(f"[{log_tag}] 已受理: jobId={job_id}, model={model_name}", flush=True)
                submitted_rec = {
                    "chunkKey": chunk_key,
                    "plan": plan.to_dict(),
                    "jobId": job_id,
                    "model": model_name,
                    "status": "submitted",
                    "chunkPdfPath": str(chunk_pdf),
                    "zipPath": str(zip_path),
                    "submittedPayload": payload_to_use,
                    "retryCount": retry_count,
                }
                with manifest_lock:
                    manifest.setdefault("chunks", {})[chunk_key] = submitted_rec
                    _save_manifest(manifest_path, manifest)
                _sync_db_locked(db_path, pdf_name, chunk_record=submitted_rec)

            client.poll_until_done(
                job_id,
                poll_interval=poll_interval,
                label=log_tag,
            )

            # Single download call embeds quality_report.json inside ZIP (avoids duplicate upstream JSONL fetch!)
            dl_headers = client.download_zip(
                job_id,
                dl_target,
                include_merged_md=True,
                include_output_images=False,
                include_quality_report=True,
            )
            ocr_quality = _read_quality_from_zip(dl_target)
            if ocr_quality is None:
                ocr_quality = client.get_job_quality(job_id)

            print(
                f"[{log_tag}] 完成下载: {dl_target.name} | "
                f"passed={ocr_quality['passed']} verdict={ocr_quality['verdict']} score={ocr_quality['score']}",
                flush=True,
            )
            for issue in ocr_quality.get("issues", []):
                print(f"  - [{log_tag}][{issue['severity']}] {issue['code']}: {issue['message']}", flush=True)
            return job_id, ocr_quality, dl_headers
        finally:
            if inflight_sem is not None:
                inflight_sem.release()

    resume_id = cached.get("jobId") if (not force and cached.get("status") == "submitted") else None
    retry_count = int(cached.get("retryCount") or 0)
    used_payload = dict(chunk_payload)

    max_attempts = 1 + max(0, int(chunk_retries))
    last_exc: Exception | None = None
    job_id = ""
    ocr_quality: dict[str, Any] = {}

    for attempt in range(1, max_attempts + 1):
        try:
            job_id, ocr_quality, _ = _run_attempt(
                used_payload,
                resume_job_id=resume_id if attempt == 1 else None,
                retry_count=retry_count,
            )
            last_exc = None
            break
        except ScanClientError as exc:
            last_exc = exc
            # Do not retry hard 422 validation rejections
            if "HTTP 422" in str(exc) or attempt >= max_attempts:
                break
            retry_count += 1
            delay = min(45.0, 8.0 * attempt)
            print(
                f"[{log_tag}] 任务异常({attempt}/{max_attempts}): {exc}，{delay:.0f}s 后自动重新提交...",
                flush=True,
            )
            time.sleep(delay)

    if last_exc is not None:
        fail_rec = {
            "chunkKey": chunk_key,
            "plan": plan.to_dict(),
            "jobId": cached.get("jobId"),
            "status": "failed",
            "chunkPdfPath": str(chunk_pdf),
            "submittedPayload": used_payload,
            "retryCount": retry_count,
            "errorMsg": str(last_exc),
        }
        with manifest_lock:
            manifest.setdefault("chunks", {})[chunk_key] = fail_rec
            _save_manifest(manifest_path, manifest)
        _sync_db_locked(db_path, pdf_name, chunk_record=fail_rec)
        raise last_exc

    # Auto-retry once if upstream VLM suffered repetition loop hallucination and failed quality
    if auto_retry_repetition and not ocr_quality.get("passed", True):
        issue_codes = {i.get("code") for i in ocr_quality.get("issues", [])}
        if "REPETITION_LOOP_DETECTED" in issue_codes:
            print(
                f"[{log_tag}] 检测到重复幻觉 (REPETITION_LOOP_DETECTED)，自动调整 repetitionPenalty=1.2, temperature=0.1 重试一次...",
                flush=True,
            )
            retry_count += 1
            retry_payload = {**used_payload, "repetitionPenalty": 1.2, "temperature": 0.1}
            retry_zip = zip_path.with_suffix(".retry.zip")
            try:
                new_job_id, new_quality, _ = _run_attempt(
                    retry_payload,
                    resume_job_id=None,
                    retry_count=retry_count,
                    target_zip_path=retry_zip,
                )
                old_rank = (bool(ocr_quality.get("passed")), int(ocr_quality.get("score") or 0))
                new_rank = (bool(new_quality.get("passed")), int(new_quality.get("score") or 0))
                if new_rank > old_rank:
                    retry_zip.replace(zip_path)
                    job_id, ocr_quality, used_payload = new_job_id, new_quality, retry_payload
                    print(
                        f"[{log_tag}] 重试结果更优 ({old_rank} -> {new_rank})，已采用重试结果。",
                        flush=True,
                    )
                else:
                    retry_zip.unlink(missing_ok=True)
                    print(
                        f"[{log_tag}] 重试结果未优于首次 ({new_rank} <= {old_rank})，保留首次下载结果。",
                        flush=True,
                    )
            except ScanClientError as retry_exc:
                retry_zip.unlink(missing_ok=True)
                print(
                    f"[{log_tag}] 重复幻觉重试失败({retry_exc})，保留首次下载结果。",
                    flush=True,
                )

    record = {
        "chunkKey": chunk_key,
        "plan": plan.to_dict(),
        "jobId": job_id,
        "status": "done",
        "chunkPdfPath": str(chunk_pdf),
        "zipPath": str(zip_path),
        "submittedPayload": used_payload,
        "retryCount": retry_count,
        "ocrQualitySummary": {
            "passed": ocr_quality["passed"],
            "verdict": ocr_quality["verdict"],
            "score": ocr_quality["score"],
            "summary": ocr_quality.get("summary"),
            "issues": ocr_quality.get("issues", []),
            "suggestions": ocr_quality.get("suggestions", []),
        },
    }
    with manifest_lock:
        manifest.setdefault("chunks", {})[chunk_key] = record
        _save_manifest(manifest_path, manifest)
    _sync_db_locked(db_path, pdf_name, chunk_record=record)

    return plan.index, zip_path, record


def scan_single_pdf(
    client: PdOcrClient | AutoDlOcrClient,
    pdf_path: Path,
    output_dir: Path,
    *,
    max_pages: int = 100,
    overlap: int = 0,
    page_range: tuple[int, int] | None = None,
    poll_interval: float = 5.0,
    allow_reject: bool = False,
    dry_run: bool = False,
    force: bool = False,
    extra_payload: dict[str, Any] | None = None,
    cli_extra_payload: dict[str, Any] | None = None,
    db_path: Path | None = None,
    book_profile: dict[str, Any] | None = None,
    chunk_workers: int = 4,
    chunk_retries: int = 3,
    per_chunk_precision: bool = True,
    auto_retry_repetition: bool = True,
    delete_chunks_after_merge: bool = False,
    inflight_sem: threading.Semaphore | None = None,
    submit_stagger: _SubmitStagger | None = None,
    book_tag: str = "",
    auto_export_index: bool = True,
    stage_dir: Path | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    print(f"\n>>> 开始处理: {pdf_path.name}", flush=True)

    # 1. Reuse SQLite full-page precheck when available; otherwise run remote local quality check
    if book_profile and book_profile.get("preCheckedAt"):
        pre_quality = {
            "source": f"sqlite:{book_profile.get('inspectionMode')}",
            "passed": book_profile.get("prePassed"),
            "verdict": book_profile.get("preVerdict"),
            "score": book_profile.get("preScore"),
            "documentType": book_profile.get("documentType"),
            "pageCount": book_profile.get("pageCount"),
            "issues": book_profile.get("issues", []),
            "recommendedOcrPayload": book_profile.get("payload", {}),
        }
        print(
            f"[复用DB全页预检] id={book_profile['bookId']} status={book_profile['status']} "
            f"verdict={pre_quality['verdict']} score={pre_quality['score']} "
            f"type={pre_quality['documentType']} pages={pre_quality['pageCount']} "
            f"(unwarp页={len(book_profile.get('unwarpPages', ()))}, minPx页={len(book_profile.get('minPixelsPages', ()))})",
            flush=True,
        )
        if book_profile["status"] == "review_needed" and not allow_reject:
            raise ScanClientError(
                f"Book id={book_profile['bookId']} is marked review_needed. "
                "Release it or use --allow-reject to force scanning."
            )
    else:
        pre_quality = client.inspect_pdf_quality(pdf_path)
        print(
            f"[预检] passed={pre_quality['passed']} verdict={pre_quality['verdict']} "
            f"score={pre_quality['score']} type={pre_quality['documentType']} "
            f"pages={pre_quality['pageCount']}",
            flush=True,
        )
        for issue in pre_quality.get("issues", []):
            print(f"  - [{issue['severity']}] {issue['code']}: {issue['message']}", flush=True)

        if not pre_quality["passed"] and not allow_reject:
            raise ScanClientError(
                f"PDF pre-check rejected ({pre_quality['verdict']}, score={pre_quality['score']}). "
                "Use --allow-reject to force scanning."
            )

    effective_payload = build_effective_ocr_payload(
        recommended=pre_quality.get("recommendedOcrPayload"),
        extra=extra_payload,
    )

    # 2. Compute semantic-aware chunk plan (reuse saved DB plan when resuming; zero-raster fast split for AutoDL)
    book_id_val: int | None = (
        int(book_profile["bookId"])
        if book_profile and book_profile.get("bookId") is not None
        else None
    )
    expected_pages_val: int | None = (
        int(pre_quality.get("pageCount"))
        if pre_quality.get("pageCount") is not None
        else None
    )
    saved_plans = (
        _load_saved_plans_from_db(db_path, book_id_val, expected_pages_val)
        if (not force and page_range is None)
        else None
    )
    if saved_plans is not None and expected_pages_val is not None:
        total_pages, plans = expected_pages_val, saved_plans
    else:
        total_pages, plans = plan_semantic_chunks(
            pdf_path,
            max_pages=max_pages,
            overlap=overlap,
            page_range=page_range,
            fast_no_raster=isinstance(client, AutoDlOcrClient),
        )

    # Compute per-chunk precision payloads
    chunk_payloads: list[dict[str, Any]] = []
    for p in plans:
        c_payload, _ = build_chunk_ocr_payload(
            book_profile,
            p.start_page,
            p.end_page,
            fallback_payload=effective_payload,
            cli_extra=cli_extra_payload,
            per_chunk_precision=per_chunk_precision,
        )
        chunk_payloads.append(c_payload)

    _print_split_plan(pdf_path.name, total_pages, plans, chunk_payloads)

    if dry_run:
        return {
            "dryRun": True,
            "sourcePdf": str(pdf_path),
            "outputDir": str(output_dir),
            "preQuality": {k: v for k, v in pre_quality.items() if k != "pages"},
            "effectivePayload": effective_payload,
            "plans": [
                {**p.to_dict(), "chunkPayload": cp}
                for p, cp in zip(plans, chunk_payloads, strict=True)
            ],
        }

    # 3. Materialize chunk PDFs (lossless slice) if needed
    output_dir.mkdir(parents=True, exist_ok=True)
    sync_db_path = db_path if page_range is None else None
    if db_path is not None and page_range is not None:
        print("[提示] 指定了 --pages 局部页码测试，本次不回写 SQLite 整书完成状态。", flush=True)
    if sync_db_path is not None:
        _sync_db_locked(
            sync_db_path,
            pdf_path.name,
            status="scanning",
            output_dir=str(output_dir),
            plans=[p.to_dict() for p in plans],
            last_error=None,
        )
    if isinstance(client, AutoDlOcrClient):
        # AutoDlOcrClient reads/crops page ranges directly from source PDF (zero chunk-PDF slicing stall!)
        chunk_pdf_paths = [pdf_path for _ in plans]
    elif len(plans) == 1 and page_range is None:
        chunk_pdf_paths = [pdf_path]
    else:
        chunk_pdf_paths = materialize_chunk_pdfs(
            pdf_path,
            plans,
            output_dir / "chunks",
            force=force,
        )

    manifest_path = output_dir / "manifest.json"
    manifest = {"chunks": {}} if force else _load_manifest(manifest_path)
    zips_dir = output_dir / "zips"
    zips_dir.mkdir(parents=True, exist_ok=True)
    manifest_lock = threading.Lock()

    # 4. Submit, poll, quality-check, and download chunks (concurrently up to chunk_workers)
    book_id_val: int | None = int(book_profile["bookId"]) if book_profile and book_profile.get("bookId") is not None else None
    workers = max(1, min(int(chunk_workers), len(plans)))
    results_by_index: dict[int, tuple[Path, dict[str, Any]]] = {}

    if workers == 1:
        for plan, chunk_pdf, c_payload in zip(plans, chunk_pdf_paths, chunk_payloads, strict=True):
            idx, z_path, rec = _process_single_chunk(
                client=client,
                pdf_name=pdf_path.name,
                book_tag=book_tag,
                plan=plan,
                chunk_pdf=chunk_pdf,
                chunk_payload=c_payload,
                zips_dir=zips_dir,
                manifest=manifest,
                manifest_path=manifest_path,
                manifest_lock=manifest_lock,
                db_path=sync_db_path,
                poll_interval=poll_interval,
                force=force,
                auto_retry_repetition=auto_retry_repetition,
                chunk_retries=chunk_retries,
                inflight_sem=inflight_sem,
                submit_stagger=submit_stagger,
                book_id=book_id_val,
                stage_dir=stage_dir,
            )
            results_by_index[idx] = (z_path, rec)
    else:
        first_error: Exception | None = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _process_single_chunk,
                    client=client,
                    pdf_name=pdf_path.name,
                    book_tag=book_tag,
                    plan=plan,
                    chunk_pdf=chunk_pdf,
                    chunk_payload=c_payload,
                    zips_dir=zips_dir,
                    manifest=manifest,
                    manifest_path=manifest_path,
                    manifest_lock=manifest_lock,
                    db_path=sync_db_path,
                    poll_interval=poll_interval,
                    force=force,
                    auto_retry_repetition=auto_retry_repetition,
                    chunk_retries=chunk_retries,
                    inflight_sem=inflight_sem,
                    submit_stagger=submit_stagger,
                    book_id=book_id_val,
                    stage_dir=stage_dir,
                )
                for plan, chunk_pdf, c_payload in zip(plans, chunk_pdf_paths, chunk_payloads, strict=True)
            ]
            for fut in as_completed(futures):
                try:
                    idx, z_path, rec = fut.result()
                    results_by_index[idx] = (z_path, rec)
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error

    chunk_zip_paths = [results_by_index[p.index][0] for p in plans]
    chunk_summaries = [results_by_index[p.index][1] for p in plans]

    # 5. Merge all chunk ZIPs into unified document.md + pages/ + imgs/
    print(f">>> [{book_tag}{pdf_path.name}] 正在合并 {len(plans)} 个分块结果...", flush=True)
    merge_info = merge_chunk_results(plans, chunk_zip_paths, output_dir)

    elapsed = time.monotonic() - t0
    page_records = merge_info.get("pageRecords") or []
    ocr_problem_pages = [
        {
            "pageNumber": pr["pageNumber"],
            "chunkKey": pr["chunkKey"],
            "issues": pr["issues"],
            "charCount": pr["charCount"],
            "imageCount": pr["imageCount"],
            "avgLayoutScore": pr["avgLayoutScore"],
            "pageMdPath": pr["pageMdPath"],
        }
        for pr in page_records
        if pr.get("issues") or pr.get("isEmpty") or pr.get("hasRepetitionLoop") or pr.get("hasBrokenMarkdown")
    ]
    final_report = {
        "sourcePdf": str(pdf_path),
        "outputDir": str(output_dir),
        "elapsedSeconds": round(elapsed, 2),
        "effectivePayload": effective_payload,
        "preQuality": {k: v for k, v in pre_quality.items() if k != "pages"},
        "plans": [p.to_dict() for p in plans],
        "chunks": chunk_summaries,
        "merge": {
            "documentMd": merge_info["documentMd"],
            "pagesDir": merge_info["pagesDir"],
            "totalMergedPages": merge_info["totalMergedPages"],
            "totalAssets": merge_info["totalAssets"],
            "boundaryChecks": merge_info["boundaryChecks"],
        },
        "ocrProblemPages": ocr_problem_pages,
    }
    report_path = output_dir / "report.json"
    report_path.write_text(json.dumps(final_report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Optional cleanup of temporary sliced PDF chunks after successful merge
    chunks_dir = output_dir / "chunks"
    if delete_chunks_after_merge and chunks_dir.exists():
        shutil.rmtree(chunks_dir, ignore_errors=True)
    _cleanup_remote_stage_async(stage_dir, book_id_val)

    if sync_db_path is not None:
        _sync_db_locked(
            sync_db_path,
            pdf_path.name,
            status="done",
            output_dir=str(output_dir),
            merged_md_path=merge_info["documentMd"],
            page_records=page_records,
            total_merged_pages=merge_info["totalMergedPages"],
            total_assets=merge_info["totalAssets"],
            last_error=None,
        )
        if auto_export_index:
            with _DB_WRITE_LOCK:
                export_low_quality_pages_index(sync_db_path)

    print(
        f"[完成] {pdf_path.name} | 合并 {merge_info['totalMergedPages']} 页 | "
        f"资源 {merge_info['totalAssets']} 个 | 耗时 {elapsed:.1f}s -> {merge_info['documentMd']}",
        flush=True,
    )
    for bc in merge_info["boundaryChecks"]:
        if bc["warnings"]:
            print(
                f"  - 边界告警 p.{bc['betweenPages'][0]} -> p.{bc['betweenPages'][1]} "
                f"({bc['splitReason']}): {', '.join(bc['warnings'])}",
                flush=True,
            )

    return final_report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PaddleOCR-VL-1.6 PDF 批量扫描工具（支持全页质检复用、按块精准补救参数、语义章节拆页、并发与断点续跑）"
    )
    parser.add_argument("target", help="目标 PDF 文件路径或包含 PDF 的文件夹路径")
    parser.add_argument("-o", "--output", help="输出目录（默认: ./output/books/<id>_<书名>）")
    parser.add_argument(
        "--backend",
        choices=["auto", "pd-ocr", "autodl"],
        default="auto",
        help="OCR 后端类型（auto=按 /health 自动识别，pd-ocr=旧版异步网关，autodl=FastDeploy /layout-parsing 同步网关）",
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8080",
        help="OCR 服务地址（支持逗号分隔多节点负载均衡，例如 http://127.0.0.1:8080,http://127.0.0.1:8081）",
    )
    parser.add_argument("--api-key", default=None, help="可选 X-API-Key 请求头（pd-ocr 后端）")
    parser.add_argument("--batch-pages", type=int, default=6, help="autodl 单次 /layout-parsing 请求页数（默认 6）")
    parser.add_argument(
        "--upload-mode",
        choices=["jpeg", "auto", "pdf"],
        default="jpeg",
        help="autodl 上传带宽优化模式：jpeg=本地渲染压缩灰度JPEG(默认，省60-85%%流量且加速服务端)，auto=小PDF直传/大PDF转JPEG，pdf=原始PDF直传",
    )
    parser.add_argument("--render-dpi", type=int, default=144, help="autodl JPEG 渲染 DPI（默认 144；低DPI质检块自动提升至 180）")
    parser.add_argument("--max-long-edge", type=int, default=1800, help="autodl JPEG 长边像素上限（默认 1800）")
    parser.add_argument("--jpeg-quality", type=int, default=75, help="autodl JPEG 上传压缩质量 35-95（默认 75）")
    parser.add_argument("--render-color", action="store_true", help="autodl 上传使用 RGB 彩色 JPEG（默认灰度以节省带宽）")
    parser.add_argument(
        "--md-images",
        choices=["local", "server", "none"],
        default="local",
        help="autodl 插图提取方式：local=零下载流量本地从原PDF彩色裁图(默认)，server=服务端回传Base64，none=不保存插图",
    )
    parser.add_argument(
        "--sub-workers",
        type=int,
        default=0,
        help="autodl 单块内小批次并发数（默认 0=自动匹配全部健康节点的 gpu_workers 总和，受 --max-inflight 约束）",
    )
    parser.add_argument(
        "--no-pruned-result",
        action="store_true",
        help="autodl 关闭 returnPrunedResult（默认开启，用于计算逐页版面检测置信度 avgLayoutScore/minLayoutScore）",
    )
    parser.add_argument(
        "--allow-doc-preprocessor",
        action="store_true",
        help="autodl 允许透传 useDocOrientationClassify/useDocUnwarping（需服务端已初始化对应预处理模型）",
    )
    parser.add_argument(
        "--stage-dir",
        default="output/_staged",
        help="预上传暂存索引目录（配合 preupload.py 使用，存在 book_<id>.json 时直接走远端本地路径零上传扫描）",
    )
    parser.add_argument("--max-pages", type=int, default=100, help="单次提交最大页数（默认 100）")
    parser.add_argument("--overlap", type=int, default=0, help="相邻分块重叠页数（默认 0）")
    parser.add_argument(
        "--pages",
        default=None,
        help="仅扫描指定页码范围（1-based 闭区间），例如 26-30",
    )
    parser.add_argument("--poll-interval", type=float, default=3.0, help="状态轮询间隔秒数（默认 3.0）")
    parser.add_argument("--book-workers", type=int, default=1, help="同时并行处理的书籍数量（默认 1，批量推荐 3-4）")
    parser.add_argument("--chunk-workers", type=int, default=4, help="单本书内部并发提交/轮询的分块数（默认 4）")
    parser.add_argument(
        "--max-inflight",
        type=int,
        default=None,
        help="全局同时在云端运行的最大分块任务总数（跨书共享，默认不额外限制）",
    )
    parser.add_argument(
        "--submit-stagger",
        type=float,
        default=0.5,
        help="相邻分块上传提交的最小错峰间隔秒数（默认 0.5）",
    )
    parser.add_argument(
        "--export-every",
        type=int,
        default=3,
        help="批量模式下每完成多少本书刷新一次问题页索引（默认 3，批量结束必刷新）",
    )
    parser.add_argument("--chunk-retries", type=int, default=3, help="单个分块遇到上游失败时的自动重试次数（默认 3）")
    parser.add_argument("--allow-reject", action="store_true", help="预检为 reject/review_needed 时仍强制扫描")
    parser.add_argument("--dry-run", action="store_true", help="仅打印切分方案与每块参数，不调用上游 OCR")
    parser.add_argument("--force", action="store_true", help="忽略本地断点缓存和 DB done 状态，重新扫描")
    parser.add_argument("--retry-failed", action="store_true", help="批量模式下同时重试 DB 中 status=failed 的书籍")
    parser.add_argument("--stop-on-error", action="store_true", help="批量模式下遇到单本失败立即中止（默认继续下一本）")
    parser.add_argument("--no-per-chunk-precision", action="store_true", help="禁用按分块精准开启 unwarp/minPixels，改用整书级参数")
    parser.add_argument("--no-auto-retry-repetition", action="store_true", help="禁用重复幻觉自动调参重试")
    parser.add_argument(
        "--delete-chunks-after-merge",
        action="store_true",
        help="每本书合并完成后清理临时 chunks/*.pdf 以节省磁盘空间（保留 zips/pages/imgs/document.md）",
    )
    parser.add_argument("--limit", type=int, default=None, help="本次最多扫描的书籍数量")
    parser.add_argument("--book-ids", default=None, help="仅扫描指定 DB book_id 列表（逗号分隔，例如 4,96,119）")
    parser.add_argument(
        "--order-by",
        choices=["id", "pages-asc", "pages-desc", "size-asc", "name"],
        default="id",
        help="批量扫描顺序（默认 id）",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite 状态库路径（例如 scan_state.db）；自动复用全页质检与逐页参数并回写进度",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="每本书的 OCR 参数配置文件路径（例如 scan_profiles.json）",
    )
    parser.add_argument(
        "--extra-payload",
        default=None,
        help="附加 JSON 字符串形式的 optionalPayload（优先级高于 db/profile；注：图表/美化/公式编号始终强制关闭）",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="每轮扫描结束后继续轮询 DB，自动接续扫描新通过质检入库的书籍（配合 book-quality 并发运行）",
    )

    args = parser.parse_args()
    page_range = _parse_page_range(args.pages)
    cli_extra_payload = json.loads(args.extra_payload) if args.extra_payload else None
    filter_ids: set[int] | None = (
        {int(x.strip()) for x in args.book_ids.split(",") if x.strip()}
        if args.book_ids
        else None
    )

    db_path: Path | None = None
    if args.db:
        db_path = Path(args.db)
        if not db_path.exists():
            print(f"错误: SQLite 数据库不存在: {db_path}", file=sys.stderr)
            return 1
        print(f"[数据库] 已启用状态库: {db_path}", flush=True)

    profiles_by_name: dict[str, dict[str, Any]] = {}
    if args.profile:
        profile_path = Path(args.profile)
        if not profile_path.exists():
            print(f"错误: 配置文件不存在: {profile_path}", file=sys.stderr)
            return 1
        profiles_by_name = _load_scan_profiles(profile_path)
        print(f"[配置] 已加载 {profile_path}，含 {len(profiles_by_name)} 本标记书籍参数。", flush=True)

    target_path = Path(args.target)
    if not target_path.exists():
        print(f"错误: 路径不存在: {target_path}", file=sys.stderr)
        return 1

    is_multi = target_path.is_dir()
    book_id_by_path: dict[Path, int] = {}

    def _load_next_queue() -> list[Path]:
        if is_multi and db_path is not None:
            statuses = ["pending", "scanning"]
            if args.retry_failed:
                statuses.append("failed")
            if args.force:
                statuses.append("done")
            if args.allow_reject:
                statuses.append("review_needed")
            db_books = list_books_for_batch(
                db_path,
                statuses=tuple(statuses),
                book_ids=filter_ids,
                order_by=args.order_by,
            )
            target_resolved = target_path.resolve()
            found: list[Path] = []
            for b in db_books:
                p = Path(b["file_path"])
                if p.exists() and (target_resolved in p.resolve().parents or p.resolve().parent == target_resolved):
                    found.append(p)
                    bid = b.get("id")
                    if bid is not None:
                        book_id_by_path[p] = int(bid)
            if args.limit is not None and args.limit > 0:
                found = found[: args.limit]
            return found
        found = sorted(target_path.glob("*.pdf")) if is_multi else [target_path]
        if args.limit is not None and args.limit > 0:
            found = found[: args.limit]
        return found

    pdf_files = _load_next_queue()
    if is_multi and db_path is not None:
        print(
            f"[任务队列] 从 DB 筛选待扫书籍 {len(pdf_files)} 本 "
            f"(order={args.order_by}, book_workers={args.book_workers}, "
            f"chunk_workers={args.chunk_workers}, max_inflight={args.max_inflight or 'auto'}, watch={args.watch})",
            flush=True,
        )

    if not pdf_files and not args.watch:
        print(f"[完成] 没有需要扫描的 PDF 文件: {target_path}", flush=True)
        return 0

    # Detect or construct OCR client (supports comma-separated multi-node URLs for autodl)
    raw_urls = [u.strip().rstrip("/") for u in args.base_url.split(",") if u.strip()]
    if not raw_urls:
        raw_urls = ["http://127.0.0.1:8080"]

    healthy_nodes: list[tuple[str, dict[str, Any]]] = []
    probe_errors: list[tuple[str, str]] = []
    for u in raw_urls:
        try:
            h_res = PdOcrClient(base_url=u, api_key=args.api_key).health()
            healthy_nodes.append((u, h_res))
            print(f"[健康检查] {u} -> {json.dumps(h_res, ensure_ascii=False)}", flush=True)
        except Exception as exc:
            probe_errors.append((u, str(exc)))
            print(f"[健康检查告警] {u} 不可用，已跳过: {exc}", file=sys.stderr, flush=True)

    if not healthy_nodes:
        raise ScanClientError(f"所有 OCR 节点均不可用: {probe_errors}")

    primary_url, health = healthy_nodes[0]
    resolved_backend = args.backend
    if resolved_backend == "auto":
        if "gpu_workers" in health or "vlm_backend" in health or len(healthy_nodes) > 1:
            resolved_backend = "autodl"
        else:
            resolved_backend = "pd-ocr"

    client: PdOcrClient | AutoDlOcrClient
    if resolved_backend == "autodl":
        healthy_urls = [u for u, _ in healthy_nodes]
        total_gpu_workers = sum(int(h.get("gpu_workers") or 6) for _, h in healthy_nodes)
        effective_max_inflight = (
            max(1, int(args.max_inflight))
            if args.max_inflight is not None and args.max_inflight > 0
            else total_gpu_workers + 2 * len(healthy_urls)
        )
        per_node_inflight = (
            max(1, (effective_max_inflight + len(healthy_urls) - 1) // len(healthy_urls))
            if len(healthy_urls) > 1
            else effective_max_inflight
        )
        effective_sub_workers = min(
            args.sub_workers if args.sub_workers > 0 else total_gpu_workers,
            effective_max_inflight,
        )
        client = AutoDlOcrClient(
            base_urls=healthy_urls,
            batch_pages=args.batch_pages,
            upload_mode=args.upload_mode,
            render_dpi=args.render_dpi,
            max_long_edge=args.max_long_edge,
            jpeg_quality=args.jpeg_quality,
            grayscale=not args.render_color,
            md_images=args.md_images,
            sub_workers=max(1, effective_sub_workers),
            return_pruned_result=not args.no_pruned_result,
            allow_doc_preprocessor=args.allow_doc_preprocessor,
            max_inflight_per_node=per_node_inflight,
        )
        print(
            f"[后端] autodl (nodes={len(healthy_urls)}: {', '.join(healthy_urls)} | "
            f"gpu_workers={total_gpu_workers}, max_inflight={effective_max_inflight} "
            f"(per_node={per_node_inflight}), "
            f"sub_workers={client.sub_workers}, batch_pages={client.batch_pages}, "
            f"upload={client.upload_mode} dpi={client.render_dpi}/q={client.jpeg_quality}/"
            f"{'gray' if client.grayscale else 'rgb'}, md_images={client.md_images}, "
            f"pruned={client.return_pruned_result}, doc_preproc={client.allow_doc_preprocessor})",
            flush=True,
        )
        inflight_sem = threading.Semaphore(effective_max_inflight)
        submit_stagger = _SubmitStagger(0.03 if args.submit_stagger == 0.5 else args.submit_stagger)
    else:
        client = PdOcrClient(base_url=primary_url, api_key=args.api_key)
        inflight_sem = (
            threading.Semaphore(max(1, int(args.max_inflight)))
            if args.max_inflight is not None and args.max_inflight > 0
            else None
        )
        submit_stagger = _SubmitStagger(args.submit_stagger)

    batch_t0 = time.monotonic()
    stats_lock = threading.Lock()
    ok_count = 0
    fail_count = 0
    skip_count = 0
    failed_books: list[tuple[str, str]] = []

    book_workers = max(1, min(int(args.book_workers), len(pdf_files))) if is_multi else 1
    export_every = max(1, int(args.export_every))

    def _run_one_book(book_idx: int, pdf_file: Path) -> None:
        nonlocal ok_count, fail_count, skip_count
        book_profile: dict[str, Any] | None = None
        book_extra: dict[str, Any] | None = None

        if db_path is not None:
            with _DB_WRITE_LOCK:
                book_profile = get_book_ocr_profile(db_path, pdf_file.name)
            if book_profile is not None:
                if not args.force and book_profile["status"] == "done":
                    print(f"[{book_idx:03d}/{len(pdf_files):03d}] 已完成跳过: {pdf_file.name}", flush=True)
                    with stats_lock:
                        skip_count += 1
                    return
                book_extra = dict(book_profile["payload"])
        if pdf_file.name in profiles_by_name:
            prof = profiles_by_name[pdf_file.name]
            book_extra = {**(book_extra or {}), **dict(prof["payload"])}
        if cli_extra_payload:
            book_extra = {**(book_extra or {}), **cli_extra_payload}

        out_dir = _resolve_book_output_dir(
            pdf_file,
            output_arg=args.output,
            is_multi=is_multi,
            book_profile=book_profile,
        )
        b_tag = (
            f"B{int(book_profile['bookId']):03d}|"
            if (book_workers > 1 and book_profile and book_profile.get("bookId") is not None)
            else (f"B{book_idx:03d}|" if book_workers > 1 else "")
        )

        with stats_lock:
            cur_ok, cur_fail = ok_count, fail_count
        print(
            f"\n==================== [{book_idx:03d}/{len(pdf_files):03d}] "
            f"(已完成={cur_ok} 失败={cur_fail}) {pdf_file.name} ====================",
            flush=True,
        )
        try:
            scan_single_pdf(
                client,
                pdf_file,
                out_dir,
                max_pages=args.max_pages,
                overlap=args.overlap,
                page_range=page_range,
                poll_interval=args.poll_interval,
                allow_reject=args.allow_reject,
                dry_run=args.dry_run,
                force=args.force,
                extra_payload=book_extra,
                cli_extra_payload=cli_extra_payload,
                db_path=db_path,
                book_profile=book_profile,
                chunk_workers=args.chunk_workers,
                chunk_retries=args.chunk_retries,
                per_chunk_precision=not args.no_per_chunk_precision,
                auto_retry_repetition=not args.no_auto_retry_repetition,
                delete_chunks_after_merge=args.delete_chunks_after_merge,
                inflight_sem=inflight_sem,
                submit_stagger=submit_stagger,
                book_tag=b_tag,
                auto_export_index=(not is_multi),
                stage_dir=Path(args.stage_dir) if args.stage_dir else None,
            )
            should_export = False
            with stats_lock:
                ok_count += 1
                if is_multi and db_path is not None and not args.dry_run and (ok_count % export_every == 0):
                    should_export = True
            if should_export and db_path is not None:
                with _DB_WRITE_LOCK:
                    export_low_quality_pages_index(db_path)
        except Exception as exc:
            with stats_lock:
                fail_count += 1
                failed_books.append((pdf_file.name, str(exc)))
            print(f"[失败] {b_tag}{pdf_file.name}: {exc}", file=sys.stderr, flush=True)
            if db_path is not None and not args.dry_run:
                _sync_db_locked(
                    db_path,
                    pdf_file.name,
                    status="failed",
                    last_error=str(exc),
                )
            if args.stop_on_error or not is_multi:
                raise

    round_num = 0
    seen_failed_names: set[str] = set()
    while True:
        round_num += 1
        if round_num > 1:
            pdf_files = [p for p in _load_next_queue() if p.name not in seen_failed_names]
            if not pdf_files:
                if not args.watch:
                    break
                # Poll briefly in case book-quality is still pre-checking new books into DB
                waited = 0
                while waited < 120:
                    time.sleep(15.0)
                    waited += 15
                    pdf_files = [p for p in _load_next_queue() if p.name not in seen_failed_names]
                    if pdf_files:
                        break
                if not pdf_files:
                    break
            print(
                f"\n[续扫监听 Round {round_num}] 发现新入库待扫书籍 {len(pdf_files)} 本，继续扫描...",
                flush=True,
            )

        cur_book_workers = max(1, min(int(args.book_workers), len(pdf_files))) if is_multi and pdf_files else 1
        if cur_book_workers == 1:
            for book_idx, pdf_file in enumerate(pdf_files, start=1):
                _run_one_book(book_idx, pdf_file)
        elif isinstance(client, AutoDlOcrClient) and len(client.base_urls) > 1 and args.stage_dir:
            stage_dir_path = Path(args.stage_dir)
            pending_books: list[tuple[int, Path, int | None]] = [
                (book_idx, pdf_file, book_id_by_path.get(pdf_file))
                for book_idx, pdf_file in enumerate(pdf_files, start=1)
            ]
            sched_lock = threading.Lock()
            active_per_ep: dict[str, int] = {u: 0 for u in client.base_urls}
            stop_event = threading.Event()
            first_book_err: list[Exception] = []

            def _balanced_book_worker() -> None:
                while not stop_event.is_set():
                    with sched_lock:
                        if not pending_books:
                            return
                        min_active = min(active_per_ep.values())
                        preferred_eps = {u for u, c in active_per_ep.items() if c == min_active}
                        lookahead = min(len(pending_books), 80)
                        chosen_i: int | None = None
                        chosen_ep: str | None = None
                        fallback_unstaged_i: int | None = None
                        for i in range(lookahead):
                            _, _, bid = pending_books[i]
                            ep = _peek_staged_endpoint(stage_dir_path, bid)
                            if ep in preferred_eps:
                                chosen_i = i
                                chosen_ep = ep
                                break
                            if ep is None and fallback_unstaged_i is None:
                                fallback_unstaged_i = i
                        if chosen_i is None:
                            if fallback_unstaged_i is not None:
                                chosen_i = fallback_unstaged_i
                                chosen_ep = min(active_per_ep, key=lambda u: active_per_ep[u])
                            else:
                                chosen_i = 0
                                _, _, bid0 = pending_books[0]
                                ep0 = _peek_staged_endpoint(stage_dir_path, bid0)
                                chosen_ep = ep0 if ep0 in active_per_ep else None
                        b_idx, b_path, _ = pending_books.pop(chosen_i)
                        if chosen_ep in active_per_ep:
                            active_per_ep[chosen_ep] += 1

                    try:
                        _run_one_book(b_idx, b_path)
                    except Exception as exc:
                        with sched_lock:
                            if not first_book_err:
                                first_book_err.append(exc)
                        stop_event.set()
                        return
                    finally:
                        if chosen_ep in active_per_ep:
                            with sched_lock:
                                active_per_ep[chosen_ep] = max(0, active_per_ep[chosen_ep] - 1)

            threads = [
                threading.Thread(target=_balanced_book_worker, name=f"book-w{i + 1}")
                for i in range(cur_book_workers)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if first_book_err:
                raise first_book_err[0]
        else:
            with ThreadPoolExecutor(max_workers=cur_book_workers) as book_pool:
                futs = [
                    book_pool.submit(_run_one_book, book_idx, pdf_file)
                    for book_idx, pdf_file in enumerate(pdf_files, start=1)
                ]
                for fut in as_completed(futs):
                    fut.result()

        with stats_lock:
            for fname, _ in failed_books:
                seen_failed_names.add(fname)

        if not args.watch or not is_multi or db_path is None:
            break

    if is_multi and db_path is not None and not args.dry_run and ok_count > 0:
        with _DB_WRITE_LOCK:
            export_low_quality_pages_index(db_path)

    batch_elapsed = time.monotonic() - batch_t0
    print(
        f"\n==================== 批量扫描结束 ====================\n"
        f"总耗时: {batch_elapsed:.1f}s | 成功: {ok_count} | 跳过: {skip_count} | 失败: {fail_count}",
        flush=True,
    )
    if isinstance(client, AutoDlOcrClient) and client.stats["pages"] > 0:
        st = client.stats
        saved_pct = (1.0 - st["upload_binary_bytes"] / max(1, st["raw_pdf_bytes"])) * 100.0
        print(
            f"[带宽统计] 总页数: {st['pages']} ({st['pages']/max(batch_elapsed,0.1):.2f} p/s) | "
            f"原始PDF: {st['raw_pdf_bytes']/1024/1024:.1f} MB -> 实际上传: {st['upload_binary_bytes']/1024/1024:.1f} MB "
            f"(HTTP JSON: {st['upload_http_bytes']/1024/1024:.1f} MB, 省 {saved_pct:+.1f}%) | "
            f"下载: {st['download_http_bytes']/1024/1024:.2f} MB | "
            f"插图: 本地彩色裁图 {st['local_cropped_images']} 张 / 服务端 {st['server_images']} 张",
            flush=True,
        )
        if len(client.base_urls) > 1:
            node_parts = [
                f"{u.rsplit('://', 1)[-1]}={est['pages']}p/{est['requests']}req(err={est['errors']})"
                for u, est in client.endpoint_stats.items()
            ]
            print(f"[节点负载] {' | '.join(node_parts)}", flush=True)
    if failed_books:
        print("失败清单:", flush=True)
        for name, err in failed_books:
            print(f"  - {name}: {err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
