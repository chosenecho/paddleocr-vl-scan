from __future__ import annotations

import json
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from book_quality.config import PRECHECK_RULES_VERSION, PipelineConfig
from scan_core.fingerprints import InputChangedError, config_fingerprint, file_fingerprint
from book_quality.discovery import DiscoveredBook, discover_books, inspect_toc
from book_quality.inspector import QualityInspectorClient
from book_quality.local_inspector import evaluate_pdf_full_pages
from book_quality.reporter import export_all_reports
from book_quality.rules import evaluate_quality_report
from book_quality.store import QualityStore


@dataclass(slots=True)
class PipelineRunStats:
    total_files: int = 0
    pdf_files: int = 0
    skipped_files: int = 0
    checked_now: int = 0
    cached_skipped: int = 0
    errors: int = 0
    elapsed_sec: float = 0.0
    exported_files: dict[str, Path] | None = None


def _format_issues(issues: list[dict[str, Any]]) -> str:
    non_limit = [i for i in issues if i.get("code") != "PAGE_COUNT_EXCEEDS_LIMIT"]
    if not non_limit:
        return "clean"
    parts: list[str] = []
    for i in non_limit:
        code = i.get("code", "")
        pgs = i.get("pages") or []
        if pgs:
            parts.append(f"{code}({len(pgs)}p)")
        else:
            parts.append(f"{code}({i.get('severity', '')})")
    return ", ".join(parts)


def _worker_full_page_inspect(
    pdf_path_str: str,
    quality_config: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool, int, str | None, float]:
    """Top-level picklable worker for multi-process full-page PDF inspection."""
    t0 = time.monotonic()
    path = Path(pdf_path_str)
    has_toc, toc_entries, toc_err = inspect_toc(path)
    quality = evaluate_pdf_full_pages(path, quality_config=quality_config)
    elapsed = round(time.monotonic() - t0, 2)
    return quality, has_toc, toc_entries, toc_err, elapsed


def _print_book_result(
    done_idx: int,
    total: int,
    book: DiscoveredBook,
    quality: dict[str, Any],
    tags: list[str],
    elapsed: float,
) -> None:
    s = quality.get("summary") or {}
    tag_str = ",".join(tags) if tags else "normal"
    verdict = quality.get("verdict", "?")
    score = quality.get("score", -1)
    pages = quality.get("pageCount", 0)
    if quality.get("inspectionMode") == "full_page":
        ok_p = s.get("cleanPages", 0)
        wn_p = s.get("warnPages", 0)
        sv_p = s.get("severePages", 0)
        bl_p = s.get("blankPages", 0)
        pr_pct = (s.get("problemPageRatio") or 0.0) * 100.0
        print(
            f"[{done_idx:03d}/{total:03d}] {verdict:>6s} score={score:>3} "
            f"p={pages:>4d} (ok={ok_p:<4d} warn={wn_p:<4d} sev={sv_p:<3d} blk={bl_p:<3d} prob={pr_pct:>5.1f}%) "
            f"({elapsed:>5.1f}s) [{tag_str}] | {book.name} | {_format_issues(quality.get('issues') or [])}",
            flush=True,
        )
    else:
        print(
            f"[{done_idx:03d}/{total:03d}] {verdict:>6s} "
            f"score={score:>3} type={quality.get('documentType', '?'):<7s} "
            f"pages={pages:>4d} ({book.size_mb:>6.1f}MB, {elapsed:>4.1f}s) "
            f"[{tag_str}] | {book.name} | {_format_issues(quality.get('issues') or [])}",
            flush=True,
        )


def precheck_policy_fingerprint(config: PipelineConfig) -> str:
    """Cache only inspection semantics; worker count and report paths are irrelevant."""
    return config_fingerprint({
        "policy": asdict(config.policy),
        "mode": config.inspection_mode,
        "rulesVersion": PRECHECK_RULES_VERSION,
    })


def run_quality_pipeline(
    target: Path,
    config: PipelineConfig,
) -> PipelineRunStats:
    """Execute the standalone 5-stage book quality judgment pipeline."""
    t_start = time.monotonic()

    # Stage 0: Initialize / migrate SQLite store
    store = QualityStore(config.db_path)
    store.init_schema()

    # Stage 1: Discovery
    pdf_books, skipped_books = discover_books(target)
    stats = PipelineRunStats(
        total_files=len(pdf_books) + len(skipped_books),
        pdf_files=len(pdf_books),
        skipped_files=len(skipped_books),
    )
    print(
        f"[1/5 发现文件] 目标={target} | 模式={config.inspection_mode} | "
        f"共 {stats.total_files} 个文件：PDF {stats.pdf_files} 本，非 PDF 跳过 {stats.skipped_files} 个。",
        flush=True,
    )

    for sk in skipped_books:
        store.upsert_skipped_file(sk)

    # Stage 2: Incremental cache (mode-aware so full_page upgrades old api_sample records)
    required_mode = "full_page" if config.inspection_mode == "full_page" else None
    to_inspect: list[DiscoveredBook] = []
    source_snapshots: dict[str, str] = {}
    policy_fingerprint = precheck_policy_fingerprint(config)
    for book in pdf_books:
        try:
            source_snapshots[book.name] = file_fingerprint(book.path)
        except (OSError, InputChangedError) as exc:
            store.mark_input_changed(book.name)
            store.upsert_pdf_error(book, f"{type(exc).__name__}: {exc}")
            stats.errors += 1
            continue
        cached_row = (
            None
            if config.force_recheck
            else store.is_up_to_date(
                book.name, book.size_bytes, required_mode=required_mode,
                source_fingerprint=source_snapshots[book.name],
                precheck_policy_fingerprint=policy_fingerprint,
            )
        )
        if cached_row is not None:
            existing_path = Path(str(cached_row["file_path"] or ""))
            if not existing_path.exists() and (cached_row["file_path"] != str(book.path) or cached_row["source_index"] != book.index):
                store.refresh_cached_location(int(cached_row["id"]), book.path, book.index)
            stats.cached_skipped += 1
        else:
            to_inspect.append(book)

    if stats.cached_skipped or to_inspect:
        print(
            f"[2/5 增量缓存] 已命中 SQLite({config.inspection_mode}) 缓存 {stats.cached_skipped} 本，"
            f"本次需检测 {len(to_inspect)} 本。",
            flush=True,
        )

    # Stage 3-4: Inspect -> Evaluate Rules -> Persist
    api_qcfg = config.policy.to_api_quality_config()

    if to_inspect and config.inspection_mode == "full_page":
        workers = max(1, min(int(config.workers), len(to_inspect)))
        print(
            f"[3/5 逐页全检] 启动本地多进程逐页评估 (workers={workers}, render_dpi={config.policy.render_dpi or 120})...",
            flush=True,
        )

        if workers == 1:
            for done_idx, book in enumerate(to_inspect, start=1):
                try:
                    quality, has_toc, toc_entries, toc_err, elapsed = _worker_full_page_inspect(
                        str(book.path), api_qcfg
                    )
                    book.has_toc = has_toc
                    book.toc_entries = toc_entries
                    book.toc_error = toc_err
                    decision = evaluate_quality_report(quality, policy=config.policy)
                    store.upsert_pdf_result(
                        book, quality, decision, elapsed_sec=elapsed,
                        source_fingerprint=source_snapshots[book.name],
                        precheck_policy_fingerprint=policy_fingerprint,
                    )
                    stats.checked_now += 1
                    _print_book_result(done_idx, len(to_inspect), book, quality, decision.tags, elapsed)
                except Exception as exc:
                    err_text = f"{type(exc).__name__}: {exc}"
                    store.upsert_pdf_error(book, err_text)
                    stats.errors += 1
                    print(
                        f"[{done_idx:03d}/{len(to_inspect):03d}]  ERROR | {book.name} | {err_text}",
                        flush=True,
                    )
        else:
            done_idx = 0
            with ProcessPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(_worker_full_page_inspect, str(book.path), api_qcfg): book
                    for book in to_inspect
                }
                for fut in as_completed(future_map):
                    done_idx += 1
                    book = future_map[fut]
                    try:
                        quality, has_toc, toc_entries, toc_err, elapsed = fut.result()
                        book.has_toc = has_toc
                        book.toc_entries = toc_entries
                        book.toc_error = toc_err
                        decision = evaluate_quality_report(quality, policy=config.policy)
                        store.upsert_pdf_result(
                            book, quality, decision, elapsed_sec=elapsed,
                            source_fingerprint=source_snapshots[book.name],
                            precheck_policy_fingerprint=policy_fingerprint,
                        )
                        stats.checked_now += 1
                        _print_book_result(
                            done_idx, len(to_inspect), book, quality, decision.tags, elapsed
                        )
                    except Exception as exc:
                        err_text = f"{type(exc).__name__}: {exc}"
                        store.upsert_pdf_error(book, err_text)
                        stats.errors += 1
                        print(
                            f"[{done_idx:03d}/{len(to_inspect):03d}]  ERROR | {book.name} | {err_text}",
                            flush=True,
                        )

    elif to_inspect:
        client = QualityInspectorClient(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=config.timeout,
        )
        health = client.health()
        print(f"[健康检查] {json.dumps(health, ensure_ascii=False)}", flush=True)

        for i, book in enumerate(to_inspect, start=1):
            t0 = time.monotonic()
            has_toc, toc_entries, toc_err = inspect_toc(book.path)
            book.has_toc = has_toc
            book.toc_entries = toc_entries
            book.toc_error = toc_err

            try:
                quality = client.inspect_pdf(book.path, quality_config=api_qcfg)
                quality.setdefault("inspectionMode", "api_sample")
                decision = evaluate_quality_report(quality, policy=config.policy)
                elapsed = round(time.monotonic() - t0, 2)
                store.upsert_pdf_result(
                    book,
                    quality,
                    decision,
                    elapsed_sec=elapsed,
                    source_fingerprint=source_snapshots[book.name],
                    precheck_policy_fingerprint=policy_fingerprint,
                )
                stats.checked_now += 1
                _print_book_result(i, len(to_inspect), book, quality, decision.tags, elapsed)
            except Exception as exc:
                elapsed = round(time.monotonic() - t0, 2)
                err_text = f"{type(exc).__name__}: {exc}"
                store.upsert_pdf_error(book, err_text)
                stats.errors += 1
                print(
                    f"[{i:03d}/{len(to_inspect):03d}]  ERROR ({book.size_mb:>6.1f}MB, {elapsed:>4.1f}s) "
                    f"| {book.name} | {err_text}",
                    flush=True,
                )

    stats.elapsed_sec = round(time.monotonic() - t_start, 2)
    store.record_event(
        "pipeline_run",
        {
            "target": str(target),
            "inspectionMode": config.inspection_mode,
            "workers": config.workers,
            "checkedNow": stats.checked_now,
            "cachedSkipped": stats.cached_skipped,
            "skippedNonPdf": stats.skipped_files,
            "errors": stats.errors,
            "elapsedSec": stats.elapsed_sec,
        },
    )

    # Stage 5: Export reports & parameter profiles from SQLite
    exported = export_all_reports(
        store,
        output_dir=config.output_dir,
        profiles_json_path=config.profiles_json_path,
    )
    stats.exported_files = exported
    print(
        f"\n[5/5 流水线完成] 耗时 {stats.elapsed_sec:.1f}s | "
        f"本次检测={stats.checked_now}, 缓存跳过={stats.cached_skipped}, 失败={stats.errors}",
        flush=True,
    )
    print(f"  - SQLite 状态库:   {config.db_path}")
    print(f"  - 参数配置文件:    {exported['profilesJson']}")
    print(f"  - 标记清单 MD:     {exported['profilesMd']}")
    print(f"  - 质量总报告 MD:   {exported['qualityMd']}")
    print(f"  - 逐页问题账本 MD: {exported['problemPagesMd']}")
    return stats


def import_quality_json_to_store(
    json_path: Path,
    config: PipelineConfig,
) -> dict[str, Any]:
    """Ingest an existing batch quality JSON report into SQLite and regenerate outputs."""
    store = QualityStore(config.db_path)
    store.init_schema()

    report = json.loads(json_path.read_text(encoding="utf-8"))
    checked_at = report.get("generatedAt") or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    imported_pdfs = 0
    imported_skipped = 0

    for item in report.get("results", []):
        toc = item.get("toc") or {}
        book = DiscoveredBook(
            index=item.get("index"),
            name=item["name"],
            path=Path(item["path"]),
            extension=Path(item["name"]).suffix.lower() or ".pdf",
            size_bytes=item.get("sizeBytes", 0),
            size_mb=item.get("sizeMB", 0.0),
            is_pdf=True,
            has_toc=bool(toc.get("hasToc")),
            toc_entries=int(toc.get("tocEntries", 0)),
        )
        if item.get("error"):
            store.upsert_pdf_error(book, item["error"])
        else:
            quality = item["quality"]
            quality.setdefault("inspectionMode", "api_sample")
            decision = evaluate_quality_report(quality, policy=config.policy)
            store.upsert_pdf_result(
                book,
                quality,
                decision,
                elapsed_sec=item.get("elapsedSec"),
                checked_at=checked_at,
            )
        imported_pdfs += 1

    for sk in report.get("skipped", []):
        book = DiscoveredBook(
            index=None,
            name=sk["name"],
            path=Path(sk["path"]),
            extension=sk.get("extension", Path(sk["name"]).suffix.lower()),
            size_bytes=sk.get("sizeBytes", 0),
            size_mb=sk.get("sizeMB", 0.0),
            is_pdf=False,
            skip_reason=sk.get("reason", "非 PDF 文件"),
        )
        store.upsert_skipped_file(book)
        imported_skipped += 1

    store.record_event(
        "json_imported",
        {
            "sourceJson": str(json_path),
            "importedPdfs": imported_pdfs,
            "importedSkipped": imported_skipped,
        },
    )
    exported = export_all_reports(
        store,
        output_dir=config.output_dir,
        profiles_json_path=config.profiles_json_path,
    )
    return {
        "importedPdfs": imported_pdfs,
        "importedSkipped": imported_skipped,
        "exported": {k: str(v) for k, v in exported.items()},
    }
