from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from book_quality.config import PRECHECK_RULES_VERSION, PipelineConfig
from book_quality.discovery import DiscoveredBook, discover_books, inspect_toc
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
        parts.append(f"{code}({len(pgs)}p)" if pgs else f"{code}({i.get('severity', '')})")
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
    return quality, has_toc, toc_entries, toc_err, round(time.monotonic() - t0, 2)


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


def precheck_policy_hash(config: PipelineConfig) -> str:
    """Hash inspection semantics only; worker count and report paths are ignored."""
    payload = json.dumps(
        {"policy": asdict(config.policy), "rulesVersion": PRECHECK_RULES_VERSION},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def run_quality_pipeline(
    target: Path,
    config: PipelineConfig,
) -> PipelineRunStats:
    """Execute the standalone local book quality judgment pipeline."""
    t_start = time.monotonic()

    store = QualityStore(config.db_path)
    store.init_schema()

    pdf_books, skipped_books = discover_books(target)
    stats = PipelineRunStats(
        total_files=len(pdf_books) + len(skipped_books),
        pdf_files=len(pdf_books),
        skipped_files=len(skipped_books),
    )
    print(
        f"[1/5 发现文件] 目标={target} | 共 {stats.total_files} 个文件：PDF {stats.pdf_files} 本，非 PDF 跳过 {stats.skipped_files} 个。",
        flush=True,
    )

    for sk in skipped_books:
        store.upsert_skipped_file(sk)

    to_inspect: list[DiscoveredBook] = []
    file_mtimes: dict[str, int] = {}
    policy_hash = precheck_policy_hash(config)

    for book in pdf_books:
        try:
            mtime_ns = int(book.path.stat().st_mtime_ns)
        except OSError as exc:
            store.upsert_pdf_error(book, f"{type(exc).__name__}: {exc}")
            stats.errors += 1
            continue
        file_mtimes[book.name] = mtime_ns
        cached_row = (
            None
            if config.force_recheck
            else store.is_up_to_date(
                book.name,
                book.size_bytes,
                file_mtime_ns=mtime_ns,
                precheck_policy_hash=policy_hash,
            )
        )
        if cached_row is not None:
            existing_path = Path(str(cached_row["file_path"] or ""))
            if not existing_path.exists() and (
                cached_row["file_path"] != str(book.path)
                or cached_row["source_index"] != book.index
            ):
                store.refresh_cached_location(int(cached_row["id"]), book.path, book.index)
            stats.cached_skipped += 1
        else:
            to_inspect.append(book)

    if stats.cached_skipped or to_inspect:
        print(
            f"[2/5 增量缓存] 已命中 SQLite 缓存 {stats.cached_skipped} 本，本次需检测 {len(to_inspect)} 本。",
            flush=True,
        )

    qcfg = config.policy.to_quality_config()

    def _record_result(
        idx: int,
        book: DiscoveredBook,
        quality: dict[str, Any],
        has_toc: bool,
        toc_entries: int,
        toc_err: str | None,
        elapsed: float,
    ) -> None:
        book.has_toc = has_toc
        book.toc_entries = toc_entries
        book.toc_error = toc_err
        decision = evaluate_quality_report(quality, policy=config.policy)
        store.upsert_pdf_result(
            book,
            quality,
            decision,
            elapsed_sec=elapsed,
            file_mtime_ns=file_mtimes[book.name],
            precheck_policy_hash=policy_hash,
        )
        stats.checked_now += 1
        _print_book_result(idx, len(to_inspect), book, quality, decision.tags, elapsed)

    if to_inspect:
        workers = max(1, min(int(config.workers), len(to_inspect)))
        print(
            f"[3/5 逐页全检] 启动本地多进程逐页评估 (workers={workers}, render_dpi={config.policy.render_dpi or 120})...",
            flush=True,
        )
        if workers == 1:
            for done_idx, book in enumerate(to_inspect, start=1):
                try:
                    quality, has_toc, toc_entries, toc_err, elapsed = _worker_full_page_inspect(
                        str(book.path), qcfg
                    )
                    _record_result(done_idx, book, quality, has_toc, toc_entries, toc_err, elapsed)
                except Exception as exc:
                    err_text = f"{type(exc).__name__}: {exc}"
                    store.upsert_pdf_error(book, err_text)
                    stats.errors += 1
                    print(f"[{done_idx:03d}/{len(to_inspect):03d}]  ERROR | {book.name} | {err_text}", flush=True)
        else:
            done_idx = 0
            with ProcessPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(_worker_full_page_inspect, str(book.path), qcfg): book
                    for book in to_inspect
                }
                for fut in as_completed(future_map):
                    done_idx += 1
                    book = future_map[fut]
                    try:
                        quality, has_toc, toc_entries, toc_err, elapsed = fut.result()
                        _record_result(done_idx, book, quality, has_toc, toc_entries, toc_err, elapsed)
                    except Exception as exc:
                        err_text = f"{type(exc).__name__}: {exc}"
                        store.upsert_pdf_error(book, err_text)
                        stats.errors += 1
                        print(f"[{done_idx:03d}/{len(to_inspect):03d}]  ERROR | {book.name} | {err_text}", flush=True)

    stats.elapsed_sec = round(time.monotonic() - t_start, 2)
    store.record_event(
        "pipeline_run",
        {
            "target": str(target),
            "workers": config.workers,
            "checkedNow": stats.checked_now,
            "cachedSkipped": stats.cached_skipped,
            "skippedNonPdf": stats.skipped_files,
            "errors": stats.errors,
            "elapsedSec": stats.elapsed_sec,
        },
    )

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
