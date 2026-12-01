from __future__ import annotations

import argparse
import hashlib
import json
import os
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
    ScanClientError,
    build_effective_ocr_payload,
    is_better_quality,
    merge_chunk_results,
    repetition_retry_payload,
    should_retry_repetition,
)
from splitter import ChunkPlan, plan_semantic_chunks

_INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DB_WRITE_LOCK = threading.Lock()


class _SubmitStagger:
    """Thread-safe minimum spacing between upstream job submissions."""

    def __init__(self, min_interval_sec: float = 0.03) -> None:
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


def _stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _sync_db_locked(db_path: Path | None, *args: Any, **kwargs: Any) -> None:
    if db_path is None:
        return
    with _DB_WRITE_LOCK:
        sync_book_scan_state(db_path, *args, **kwargs)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _parse_page_range(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    parts = raw.strip().split("-", maxsplit=1)
    if len(parts) == 1:
        p = int(parts[0])
        if p < 1:
            raise argparse.ArgumentTypeError(f"Invalid page range: {raw!r}")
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


def _load_stage_marker(stage_dir: Path | None, book_id: int | None) -> dict[str, Any] | None:
    if stage_dir is None or book_id is None:
        return None
    marker = stage_dir / f"book_{int(book_id):03d}.json"
    data = _load_json_dict(marker)
    return data or None


def _match_compatible_stage(
    stage_dir: Path | None,
    book_id: int | None,
    *,
    file_size_bytes: int,
    file_mtime_ns: int,
    total_pages: int,
    client: AutoDlOcrClient,
    plans: list[ChunkPlan],
    chunk_payloads: list[dict[str, Any]],
) -> dict[str, Any] | None:
    meta = _load_stage_marker(stage_dir, book_id)
    if not meta:
        return None
    if (
        meta.get("fileSizeBytes") != file_size_bytes
        or meta.get("fileMtimeNs") != file_mtime_ns
        or meta.get("pageCount") != total_pages
        or meta.get("renderDpi") != client.render_dpi
        or meta.get("maxLongEdge") != client.max_long_edge
        or meta.get("jpegQuality") != client.jpeg_quality
        or meta.get("grayscale") != client.grayscale
    ):
        return None
    hi_pages = set(meta.get("hiResPages") or [])
    book_min_px = bool(meta.get("bookMinPixels"))
    compatible = [
        p.index
        for p, payload in zip(plans, chunk_payloads, strict=True)
        if all((book_min_px or n in hi_pages) == bool(payload.get("minPixels")) for n in range(p.start_page, p.end_page + 1))
    ]
    if not compatible:
        return None
    return {**meta, "_compatibleChunkIndices": compatible}


def _resolve_ssh_bin() -> str:
    if os.name == "nt":
        git_ssh = r"C:\Program Files\Git\usr\bin\ssh.exe"
        if os.path.exists(git_ssh):
            return git_ssh
    return shutil.which("ssh") or "ssh"


def _cleanup_stage_best_effort(stage_dir: Path | None, meta: dict[str, Any] | None) -> None:
    if stage_dir is None or not meta:
        return
    bid = meta.get("bookId")
    ssh_host = meta.get("sshHost")
    remote_dir = meta.get("remoteDir")

    def _run() -> None:
        if ssh_host and remote_dir and str(remote_dir).startswith("/"):
            try:
                subprocess.run(
                    [_resolve_ssh_bin(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", str(ssh_host), f"rm -rf -- {remote_dir!r}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                    check=False,
                )
            except Exception:
                pass
        if bid is not None:
            try:
                (stage_dir / f"book_{int(bid):03d}.json").unlink(missing_ok=True)
            except Exception:
                pass

    threading.Thread(target=_run, name=f"cleanup-b{bid}", daemon=True).start()


def _process_single_chunk(
    *,
    client: AutoDlOcrClient,
    pdf_name: str,
    book_tag: str,
    plan: ChunkPlan,
    source_pdf: Path,
    chunk_payload: dict[str, Any],
    zips_dir: Path,
    manifest: dict[str, Any],
    manifest_path: Path,
    manifest_lock: threading.Lock,
    sync_db_path: Path | None,
    force: bool,
    auto_retry_repetition: bool,
    chunk_retries: int,
    inflight_sem: threading.Semaphore | None,
    submit_stagger: _SubmitStagger | None,
    stage_meta: dict[str, Any] | None,
) -> tuple[int, Path, dict[str, Any]]:
    chunk_key = f"part_{plan.index:02d}_p{plan.start_page:04d}-{plan.end_page:04d}"
    log_tag = f"{book_tag}{chunk_key}"
    zip_path = zips_dir / f"{chunk_key}.zip"
    payload_hash = _stable_hash({"plan": plan.to_dict(), "payload": chunk_payload})

    def _persist(record: dict[str, Any]) -> None:
        record["payloadHash"] = payload_hash
        with manifest_lock:
            manifest.setdefault("chunks", {})[chunk_key] = record
            _atomic_write_json(manifest_path, manifest)
        _sync_db_locked(sync_db_path, pdf_name, chunk_record=record)

    with manifest_lock:
        cached = dict(manifest.get("chunks", {}).get(chunk_key, {}))
    if (
        not force
        and cached.get("status") == "done"
        and cached.get("payloadHash") == payload_hash
        and zip_path.exists()
        and zipfile.is_zipfile(zip_path)
    ):
        print(f"[{log_tag}] 命中断点缓存，跳过: {zip_path.name}", flush=True)
        _persist(cached)
        return plan.index, zip_path, cached

    used_payload = dict(chunk_payload)
    retry_count = int(cached.get("retryCount") or 0)
    remote_stage = (
        stage_meta if stage_meta and plan.index in stage_meta.get("_compatibleChunkIndices", []) else None
    )
    mode_desc = (
        f"staged@{remote_stage['endpoint'].rsplit('://', 1)[-1]}"
        if remote_stage and str(remote_stage.get("endpoint") or "").rstrip("/") in client.base_urls
        else client.upload_mode
    )
    print(
        f"[{log_tag}] 开始处理 {source_pdf.name} "
        f"(p.{plan.start_page}-{plan.end_page}, {plan.page_count} 页, "
        f"[{_format_payload_tag(used_payload)}], mode={mode_desc}/img={client.md_images})...",
        flush=True,
    )

    def _run_direct(payload: dict[str, Any], target: Path) -> tuple[str, dict[str, Any], dict[str, Any]]:
        return client.process_chunk_to_zip(
            source_pdf,
            target,
            optional_payload=payload,
            inflight_sem=inflight_sem,
            submit_stagger=submit_stagger,
            retries=1 + max(0, int(chunk_retries)),
            label=log_tag,
            remote_stage=remote_stage,
            global_start_page=plan.start_page,
            source_page_offset=plan.start_page - 1,
            chunk_page_count=plan.page_count,
        )

    try:
        job_id, ocr_quality, bw = _run_direct(used_payload, zip_path)
        if should_retry_repetition(ocr_quality, enabled=auto_retry_repetition):
            print(
                f"[{log_tag}] 检测到重复幻觉 (REPETITION_LOOP_DETECTED)，自动重试一次...",
                flush=True,
            )
            retry_count += 1
            retry_payload = repetition_retry_payload(used_payload)
            retry_zip = zip_path.with_suffix(".retry.zip")
            try:
                retry_job, retry_quality, retry_bw = _run_direct(retry_payload, retry_zip)
                if is_better_quality(retry_quality, ocr_quality):
                    retry_zip.replace(zip_path)
                    job_id, ocr_quality, bw, used_payload = retry_job, retry_quality, retry_bw, retry_payload
                    print(f"[{log_tag}] 重试结果更优，已替换。", flush=True)
            except ScanClientError as retry_exc:
                print(f"[{log_tag}] 重复幻觉重试失败({retry_exc})，保留首次结果。", flush=True)
            finally:
                retry_zip.unlink(missing_ok=True)
    except Exception as exc:
        _persist(
            {
                "chunkKey": chunk_key,
                "plan": plan.to_dict(),
                "status": "failed",
                "chunkPdfPath": str(source_pdf),
                "submittedPayload": used_payload,
                "retryCount": retry_count,
                "errorMsg": str(exc),
            }
        )
        raise

    summary = {
        "passed": ocr_quality.get("passed"),
        "verdict": ocr_quality.get("verdict"),
        "score": ocr_quality.get("score"),
        "issues": ocr_quality.get("issues", []),
    }
    done_rec = {
        "chunkKey": chunk_key,
        "plan": plan.to_dict(),
        "jobId": job_id,
        "status": "done",
        "chunkPdfPath": str(source_pdf),
        "submittedPayload": used_payload,
        "zipPath": str(zip_path),
        "retryCount": retry_count,
        "errorMsg": None,
        "ocrQualitySummary": summary,
        "bandwidth": bw,
    }
    _persist(done_rec)
    print(
        f"[{log_tag}] 完成 ({bw.get('elapsedSec', 0):.1f}s, {bw.get('pagesPerSec', 0):.2f} p/s) | "
        f"verdict={ocr_quality.get('verdict')} score={ocr_quality.get('score')}",
        flush=True,
    )
    return plan.index, zip_path, done_rec


def scan_single_pdf(
    client: AutoDlOcrClient,
    pdf_path: Path,
    output_dir: Path,
    *,
    max_pages: int = 100,
    overlap: int = 0,
    page_range: tuple[int, int] | None = None,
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
    inflight_sem: threading.Semaphore | None = None,
    submit_stagger: _SubmitStagger | None = None,
    book_tag: str = "",
    auto_export_index: bool = True,
    stage_dir: Path | None = None,
) -> dict[str, Any]:
    """Run quality resolution, semantic chunking, AutoDL OCR, ZIP merge, and DB sync."""
    t0 = time.monotonic()
    pdf_path = Path(pdf_path)
    root = Path(output_dir).resolve()
    target_dir = (
        root / f"preview_p{page_range[0]}-{page_range[1]}"
        if page_range is not None
        else root
    )

    st = pdf_path.stat()
    file_size = int(st.st_size)
    file_mtime = int(st.st_mtime_ns)

    profile = dict(book_profile) if book_profile is not None else None
    if profile and (
        profile.get("fileSizeBytes") != file_size
        or (profile.get("fileMtimeNs") is not None and profile.get("fileMtimeNs") != file_mtime)
    ):
        # Clear stale precheck flags if the PDF changed since inspection; keep explicit caller extras.
        profile.update(
            preCheckedAt=None,
            inspectionMode=None,
            payload={},
            unwarpPages=set(),
            minPixelsPages=set(),
            severePages=set(),
        )

    if profile and profile.get("preCheckedAt"):
        pre_quality = {
            "source": f"sqlite:{profile.get('inspectionMode')}",
            "passed": profile.get("prePassed"),
            "verdict": profile.get("preVerdict"),
            "score": profile.get("preScore"),
            "documentType": profile.get("documentType"),
            "pageCount": profile.get("pageCount"),
            "issues": profile.get("issues", []),
            "recommendedOcrPayload": profile.get("payload", {}),
        }
        if profile["status"] == "review_needed" and not allow_reject:
            raise ScanClientError(
                f"Book id={profile['bookId']} is marked review_needed. Use --allow-reject to force."
            )
    else:
        pre_quality = client.inspect_pdf_quality(pdf_path)

    effective_payload = build_effective_ocr_payload(
        recommended=pre_quality.get("recommendedOcrPayload"),
        extra=extra_payload,
    )

    total_pages, plans = plan_semantic_chunks(
        pdf_path,
        max_pages=max_pages,
        overlap=overlap,
        page_range=page_range,
        fast_no_raster=True,
    )
    chunk_payloads = [
        build_chunk_ocr_payload(
            profile,
            p.start_page,
            p.end_page,
            fallback_payload=effective_payload,
            cli_extra=cli_extra_payload,
            per_chunk_precision=per_chunk_precision,
        )[0]
        for p in plans
    ]

    _print_split_plan(pdf_path.name, total_pages, plans, chunk_payloads)

    if dry_run:
        return {
            "dryRun": True,
            "sourcePdf": str(pdf_path),
            "outputDir": str(target_dir),
            "preQuality": {k: v for k, v in pre_quality.items() if k != "pages"},
            "effectivePayload": effective_payload,
            "totalPages": total_pages,
            "plans": [{**p.to_dict(), "chunkPayload": cp} for p, cp in zip(plans, chunk_payloads, strict=True)],
        }

    cfg_hash = _stable_hash(
        {
            "renderDpi": client.render_dpi,
            "maxLongEdge": client.max_long_edge,
            "jpegQuality": client.jpeg_quality,
            "grayscale": client.grayscale,
            "uploadMode": client.upload_mode,
            "mdImages": client.md_images,
            "allowDocPreprocessor": client.allow_doc_preprocessor,
            "effectivePayload": effective_payload,
            "cliExtra": cli_extra_payload or {},
            "perChunkPrecision": per_chunk_precision,
            "pageRange": list(page_range) if page_range else None,
        }
    )
    plan_hash = _stable_hash([p.to_dict() for p in plans])

    report_path = target_dir / "report.json"
    if not force and page_range is None and (target_dir / "document.md").is_file() and report_path.is_file():
        existing_rep = _load_json_dict(report_path)
        if (
            existing_rep.get("fileSizeBytes") == file_size
            and existing_rep.get("fileMtimeNs") == file_mtime
            and existing_rep.get("configHash") == cfg_hash
            and existing_rep.get("planHash") == plan_hash
            and (profile is None or profile.get("status") == "done")
        ):
            print(f"[已完成跳过] {pdf_path.name}", flush=True)
            return {**existing_rep, "skipped": True}

    manifest_path = target_dir / "manifest.json"
    manifest = {} if force else _load_json_dict(manifest_path)
    if (
        manifest.get("fileSizeBytes") != file_size
        or manifest.get("fileMtimeNs") != file_mtime
        or manifest.get("configHash") != cfg_hash
        or manifest.get("planHash") != plan_hash
    ):
        manifest = {
            "fileSizeBytes": file_size,
            "fileMtimeNs": file_mtime,
            "configHash": cfg_hash,
            "planHash": plan_hash,
            "chunks": {},
        }

    zips_dir = target_dir / "zips"
    zips_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(manifest_path, manifest)

    sync_db_path = db_path if page_range is None else None
    if db_path is not None and page_range is not None:
        print("[提示] 指定了 --pages 局部预览，输出写入预览子目录且不覆盖 DB 状态。", flush=True)

    book_id_val = int(profile["bookId"]) if profile and profile.get("bookId") is not None else None
    stage_meta = _match_compatible_stage(
        stage_dir,
        book_id_val,
        file_size_bytes=file_size,
        file_mtime_ns=file_mtime,
        total_pages=total_pages,
        client=client,
        plans=plans,
        chunk_payloads=chunk_payloads,
    )

    _sync_db_locked(
        sync_db_path,
        pdf_path.name,
        status="scanning",
        output_dir=str(target_dir),
        plans=[p.to_dict() for p in plans],
        last_error=None,
    )

    manifest_lock = threading.Lock()
    workers = max(1, min(int(chunk_workers), len(plans)))
    results_by_index: dict[int, tuple[Path, dict[str, Any]]] = {}

    try:
        if workers == 1:
            for plan, c_payload in zip(plans, chunk_payloads, strict=True):
                idx, z_path, rec = _process_single_chunk(
                    client=client,
                    pdf_name=pdf_path.name,
                    book_tag=book_tag,
                    plan=plan,
                    source_pdf=pdf_path,
                    chunk_payload=c_payload,
                    zips_dir=zips_dir,
                    manifest=manifest,
                    manifest_path=manifest_path,
                    manifest_lock=manifest_lock,
                    sync_db_path=sync_db_path,
                    force=force,
                    auto_retry_repetition=auto_retry_repetition,
                    chunk_retries=chunk_retries,
                    inflight_sem=inflight_sem,
                    submit_stagger=submit_stagger,
                    stage_meta=stage_meta,
                )
                results_by_index[idx] = (z_path, rec)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(
                        _process_single_chunk,
                        client=client,
                        pdf_name=pdf_path.name,
                        book_tag=book_tag,
                        plan=plan,
                        source_pdf=pdf_path,
                        chunk_payload=c_payload,
                        zips_dir=zips_dir,
                        manifest=manifest,
                        manifest_path=manifest_path,
                        manifest_lock=manifest_lock,
                        sync_db_path=sync_db_path,
                        force=force,
                        auto_retry_repetition=auto_retry_repetition,
                        chunk_retries=chunk_retries,
                        inflight_sem=inflight_sem,
                        submit_stagger=submit_stagger,
                        stage_meta=stage_meta,
                    )
                    for plan, c_payload in zip(plans, chunk_payloads, strict=True)
                ]
                for fut in as_completed(futs):
                    idx, z_path, rec = fut.result()
                    results_by_index[idx] = (z_path, rec)
    except Exception as exc:
        _sync_db_locked(sync_db_path, pdf_path.name, status="failed", last_error=str(exc))
        raise

    chunk_zip_paths = [results_by_index[p.index][0] for p in plans]
    chunk_summaries = [results_by_index[p.index][1] for p in plans]
    print(f">>> [{book_tag}{pdf_path.name}] 正在合并 {len(plans)} 个分块结果...", flush=True)
    merge_info = merge_chunk_results(plans, chunk_zip_paths, target_dir)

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
        "fileSizeBytes": file_size,
        "fileMtimeNs": file_mtime,
        "configHash": cfg_hash,
        "planHash": plan_hash,
        "outputDir": str(target_dir),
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
    _atomic_write_json(report_path, final_report)

    if sync_db_path is not None:
        _sync_db_locked(
            sync_db_path,
            pdf_path.name,
            status="done",
            output_dir=str(target_dir),
            merged_md_path=merge_info["documentMd"],
            page_records=page_records,
            total_merged_pages=merge_info["totalMergedPages"],
            total_assets=merge_info["totalAssets"],
            last_error=None,
        )
        if stage_meta is not None:
            _cleanup_stage_best_effort(stage_dir, stage_meta)
        if auto_export_index:
            try:
                with _DB_WRITE_LOCK:
                    export_low_quality_pages_index(sync_db_path)
            except Exception as exc:
                print(f"[索引导出告警] {exc}", file=sys.stderr, flush=True)

    print(
        f"[完成] {pdf_path.name} | 合并 {merge_info['totalMergedPages']} 页 | "
        f"资源 {merge_info['totalAssets']} 个 | 耗时 {elapsed:.1f}s -> {merge_info['documentMd']}",
        flush=True,
    )
    return final_report


def _peek_staged_endpoint(stage_dir: Path | None, book_id: int | None) -> str | None:
    meta = _load_stage_marker(stage_dir, book_id)
    if not isinstance(meta, dict):
        return None
    ep = str(meta.get("endpoint") or "").rstrip("/")
    return ep or None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PaddleOCR-VL-1.6 PDF 批量扫描工具（语义拆页 + AutoDL 高吞吐网关 + 断点续跑）"
    )
    parser.add_argument("target", help="目标 PDF 文件路径或包含 PDF 的文件夹路径")
    parser.add_argument("-o", "--output", help="输出目录（默认: ./output/books/<id>_<书名>）")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8080",
        help="OCR 服务地址（支持逗号分隔多节点负载均衡）",
    )
    parser.add_argument("--batch-pages", type=int, default=6, help="单次 /layout-parsing 请求页数（默认 6）")
    parser.add_argument("--upload-mode", choices=["jpeg", "auto", "pdf"], default="jpeg")
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-long-edge", type=int, default=1800)
    parser.add_argument("--jpeg-quality", type=int, default=75)
    parser.add_argument("--render-color", action="store_true")
    parser.add_argument("--md-images", choices=["local", "server", "none"], default="local")
    parser.add_argument("--sub-workers", type=int, default=0)
    parser.add_argument("--no-pruned-result", action="store_true")
    parser.add_argument("--allow-doc-preprocessor", action="store_true")
    parser.add_argument("--stage-dir", default="output/_staged")
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--overlap", type=int, default=0)
    parser.add_argument("--pages", default=None, help="仅扫描指定页码范围，例如 26-30")
    parser.add_argument("--book-workers", type=int, default=1)
    parser.add_argument("--chunk-workers", type=int, default=4)
    parser.add_argument("--max-inflight", type=int, default=None)
    parser.add_argument("--submit-stagger", type=float, default=0.03)
    parser.add_argument("--export-every", type=int, default=3)
    parser.add_argument("--chunk-retries", type=int, default=3)
    parser.add_argument("--allow-reject", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument("--no-per-chunk-precision", action="store_true")
    parser.add_argument("--no-auto-retry-repetition", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--book-ids", default=None)
    parser.add_argument("--order-by", choices=["id", "pages-asc", "pages-desc", "size-asc", "name"], default="id")
    parser.add_argument("--db", default=None)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--extra-payload", default=None)
    parser.add_argument("--watch", action="store_true")

    args = parser.parse_args()
    page_range = _parse_page_range(args.pages)
    cli_extra_payload = json.loads(args.extra_payload) if args.extra_payload else None
    filter_ids = {int(x.strip()) for x in args.book_ids.split(",") if x.strip()} if args.book_ids else None

    db_path: Path | None = None
    if args.db:
        db_path = Path(args.db)
        if not db_path.exists():
            print(f"错误: SQLite 数据库不存在: {db_path}", file=sys.stderr)
            return 1
        print(f"[数据库] 已启用状态库: {db_path}", flush=True)

    profiles_by_name = _load_scan_profiles(Path(args.profile)) if args.profile else {}
    target_path = Path(args.target)
    if not target_path.exists():
        print(f"错误: 路径不存在: {target_path}", file=sys.stderr)
        return 1

    is_multi = target_path.is_dir()
    book_id_by_path: dict[Path, int] = {}
    initial_queue = True

    def _load_next_queue() -> list[Path]:
        nonlocal initial_queue
        if is_multi and db_path is not None:
            statuses = ["pending", "scanning"]
            if initial_queue:
                statuses.append("done")
            initial_queue = False
            if args.retry_failed:
                statuses.append("failed")
            if args.allow_reject:
                statuses.append("review_needed")
            db_books = list_books_for_batch(
                db_path, statuses=tuple(statuses), book_ids=filter_ids, order_by=args.order_by
            )
            target_resolved = target_path.resolve()
            found: list[Path] = []
            for b in db_books:
                p = Path(b["file_path"])
                if p.exists() and (target_resolved in p.resolve().parents or p.resolve().parent == target_resolved):
                    found.append(p)
                    if b.get("id") is not None:
                        book_id_by_path[p] = int(b["id"])
            return found[: args.limit] if args.limit and args.limit > 0 else found
        found = sorted(target_path.glob("*.pdf")) if is_multi else [target_path]
        return found[: args.limit] if args.limit and args.limit > 0 else found

    pdf_files = _load_next_queue()
    if not pdf_files and not args.watch:
        print(f"[完成] 没有需要扫描的 PDF 文件: {target_path}", flush=True)
        return 0

    raw_urls = [u.strip().rstrip("/") for u in args.base_url.split(",") if u.strip()] or ["http://127.0.0.1:8080"]
    probe_client = AutoDlOcrClient(base_urls=raw_urls, max_retries=1)
    healthy_nodes: list[tuple[str, dict[str, Any]]] = []
    for u in raw_urls:
        try:
            h_res = probe_client.health(u)
            healthy_nodes.append((u, h_res))
            print(f"[健康检查] {u} -> {json.dumps(h_res, ensure_ascii=False)}", flush=True)
        except Exception as exc:
            print(f"[健康检查告警] {u} 不可用，已跳过: {exc}", file=sys.stderr, flush=True)

    if not healthy_nodes:
        raise ScanClientError(f"所有 OCR 节点均不可用: {raw_urls}")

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
    effective_sub_workers = min(args.sub_workers if args.sub_workers > 0 else total_gpu_workers, effective_max_inflight)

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
    inflight_sem = threading.Semaphore(effective_max_inflight)
    submit_stagger = _SubmitStagger(args.submit_stagger)

    stats_lock = threading.Lock()
    ok_count = 0
    skip_count = 0
    fail_count = 0
    failed_books: list[tuple[str, str]] = []
    export_every = max(1, int(args.export_every))
    batch_t0 = time.monotonic()

    def _run_one_book(book_idx: int, pdf_file: Path) -> None:
        nonlocal ok_count, skip_count, fail_count
        book_profile = None
        book_extra = None
        if db_path is not None:
            with _DB_WRITE_LOCK:
                book_profile = get_book_ocr_profile(db_path, pdf_file.name)
        if pdf_file.name in profiles_by_name:
            book_extra = dict(profiles_by_name[pdf_file.name]["payload"])
        if cli_extra_payload:
            book_extra = {**(book_extra or {}), **cli_extra_payload}

        out_dir = _resolve_book_output_dir(
            pdf_file, output_arg=args.output, is_multi=is_multi, book_profile=book_profile
        )
        b_tag = (
            f"B{int(book_profile['bookId']):03d}|"
            if (args.book_workers > 1 and book_profile and book_profile.get("bookId") is not None)
            else (f"B{book_idx:03d}|" if args.book_workers > 1 else "")
        )
        try:
            result = scan_single_pdf(
                client,
                pdf_file,
                out_dir,
                max_pages=args.max_pages,
                overlap=args.overlap,
                page_range=page_range,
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
                inflight_sem=inflight_sem,
                submit_stagger=submit_stagger,
                book_tag=b_tag,
                auto_export_index=(not is_multi),
                stage_dir=Path(args.stage_dir) if args.stage_dir else None,
            )
            if result.get("skipped"):
                with stats_lock:
                    skip_count += 1
                return
            should_export = False
            with stats_lock:
                ok_count += 1
                if is_multi and db_path is not None and not args.dry_run and page_range is None and (ok_count % export_every == 0):
                    should_export = True
            if should_export and db_path is not None:
                try:
                    with _DB_WRITE_LOCK:
                        export_low_quality_pages_index(db_path)
                except Exception as exc:
                    print(f"[索引导出告警] {exc}", file=sys.stderr, flush=True)
        except Exception as exc:
            with stats_lock:
                fail_count += 1
                failed_books.append((pdf_file.name, str(exc)))
            print(f"[失败] {b_tag}{pdf_file.name}: {exc}", file=sys.stderr, flush=True)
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
                for _ in range(8):
                    time.sleep(15.0)
                    pdf_files = [p for p in _load_next_queue() if p.name not in seen_failed_names]
                    if pdf_files:
                        break
                if not pdf_files:
                    break

        cur_book_workers = max(1, min(int(args.book_workers), len(pdf_files))) if is_multi and pdf_files else 1
        if cur_book_workers == 1:
            for idx, pdf_file in enumerate(pdf_files, start=1):
                _run_one_book(idx, pdf_file)
        elif len(client.base_urls) > 1 and args.stage_dir:
            stage_dir_path = Path(args.stage_dir)
            pending_books = [(idx, p, book_id_by_path.get(p)) for idx, p in enumerate(pdf_files, start=1)]
            sched_lock = threading.Lock()
            active_per_ep: dict[str, int] = {u: 0 for u in client.base_urls}
            stop_event = threading.Event()
            first_book_err: list[Exception] = []

            def _balanced_worker() -> None:
                while not stop_event.is_set():
                    with sched_lock:
                        if not pending_books:
                            return
                        min_active = min(active_per_ep.values())
                        preferred_eps = {u for u, c in active_per_ep.items() if c == min_active}
                        chosen_i: int | None = None
                        chosen_ep: str | None = None
                        fallback_i: int | None = None
                        for i in range(min(len(pending_books), 80)):
                            ep = _peek_staged_endpoint(stage_dir_path, pending_books[i][2])
                            if ep in preferred_eps:
                                chosen_i, chosen_ep = i, ep
                                break
                            if ep is None and fallback_i is None:
                                fallback_i = i
                        if chosen_i is None:
                            chosen_i = fallback_i if fallback_i is not None else 0
                            ep0 = _peek_staged_endpoint(stage_dir_path, pending_books[chosen_i][2])
                            chosen_ep = ep0 if ep0 in active_per_ep else min(active_per_ep, key=lambda u: active_per_ep[u])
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

            threads = [threading.Thread(target=_balanced_worker, name=f"book-w{i+1}") for i in range(cur_book_workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if first_book_err:
                raise first_book_err[0]
        else:
            with ThreadPoolExecutor(max_workers=cur_book_workers) as book_pool:
                for fut in as_completed([book_pool.submit(_run_one_book, idx, p) for idx, p in enumerate(pdf_files, start=1)]):
                    fut.result()

        with stats_lock:
            for fname, _ in failed_books:
                seen_failed_names.add(fname)
        if not args.watch or not is_multi or db_path is None:
            break

    if is_multi and db_path is not None and not args.dry_run and page_range is None and ok_count > 0:
        try:
            with _DB_WRITE_LOCK:
                export_low_quality_pages_index(db_path)
        except Exception as exc:
            print(f"[索引导出告警] {exc}", file=sys.stderr, flush=True)

    batch_elapsed = time.monotonic() - batch_t0
    print(
        f"\n==================== 批量扫描结束 ====================\n"
        f"总耗时: {batch_elapsed:.1f}s | 成功: {ok_count} | 跳过: {skip_count} | 失败: {fail_count}",
        flush=True,
    )
    return 1 if failed_books else 0


if __name__ == "__main__":
    raise SystemExit(main())
