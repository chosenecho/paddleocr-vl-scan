from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from book_quality.config import PipelineConfig, QualityPolicy
from book_quality.page_ranges import format_page_ranges
from book_quality.pipeline import import_quality_json_to_store, run_quality_pipeline
from book_quality.preview import render_problem_pages
from book_quality.reporter import export_all_reports
from book_quality.store import DEFAULT_DB_PATH, QualityStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="book-quality",
        description="独立的 PDF 书籍质量判断流水线（发现 → 预检 → 规则标记 → SQLite 持久化 → 报告/配置导出）",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help="SQLite 状态库路径（默认: scan_state.db）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # 1. run
    p_run = sub.add_parser("run", help="执行完整质量检测流水线（默认本地逐页全检，支持单本 PDF 或整个目录，增量跳过已检测文件）")
    p_run.add_argument("target", help="目标 PDF 文件或书籍目录路径")
    p_run.add_argument(
        "--mode",
        choices=["full", "api"],
        default="full",
        help="检测模式：full=本地逐页全检每本书的每一页（默认）；api=调用 pd-ocr HTTP 抽样接口",
    )
    p_run.add_argument("--workers", type=int, default=8, help="逐页全检并发进程数（默认 8）")
    p_run.add_argument("--base-url", default="http://127.0.0.1:8000", help="pd-ocr 服务地址（仅 --mode api 使用）")
    p_run.add_argument("--api-key", default=None, help="可选 X-API-Key")
    p_run.add_argument("--timeout", type=float, default=300.0, help="单文件 HTTP 超时秒数")
    p_run.add_argument("--out-dir", default="output", help="Markdown 报告输出目录")
    p_run.add_argument("--profiles-json", default="scan_profiles.json", help="导出的参数配置 JSON 路径")
    p_run.add_argument("--force", action="store_true", help="忽略 SQLite 缓存，强制重新检测所有 PDF")
    p_run.add_argument("--max-pages", type=int, default=None, help="覆盖预检 maxPages 阈值")
    p_run.add_argument("--sample-pages", type=int, default=None, help="覆盖预检抽样页数 maxSamplePages")
    p_run.add_argument("--render-dpi", type=int, default=None, help="覆盖本地渲染 DPI")
    p_run.add_argument("--min-pixels", type=int, default=602112, help="低 DPI 书籍推荐的 minPixels 值")
    p_run.add_argument(
        "--force-both",
        action="store_true",
        help="对所有触发质量告警的书籍统一同时开启 useDocUnwarping 与 minPixels",
    )

    # 2. import-json
    p_imp = sub.add_parser("import-json", help="从已有的质量检测 JSON 报告导入 SQLite 并重新生成报告")
    p_imp.add_argument("json_path", help="预检报告 JSON 文件路径")
    p_imp.add_argument("--out-dir", default="output", help="Markdown 报告输出目录")
    p_imp.add_argument("--profiles-json", default="scan_profiles.json", help="导出的参数配置 JSON 路径")
    p_imp.add_argument("--min-pixels", type=int, default=602112, help="低 DPI 书籍推荐的 minPixels 值")
    p_imp.add_argument("--force-both", action="store_true", help="所有告警书籍统一双开")

    # 3. report
    p_rep = sub.add_parser("report", help="从 SQLite 重新导出质量报告与参数配置文件（不调用检测接口）")
    p_rep.add_argument("--out-dir", default="output", help="Markdown 报告输出目录")
    p_rep.add_argument("--profiles-json", default="scan_profiles.json", help="导出的参数配置 JSON 路径")

    # 4. status
    p_status = sub.add_parser("status", help="查看 SQLite 质量检测与标记总体统计")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    # 5. list
    p_list = sub.add_parser("list", help="按条件查询书籍质量与标记状态")
    p_list.add_argument("--flagged", action="store_true", help="仅显示重点标记书籍")
    p_list.add_argument("--verdict", choices=["pass", "warn", "reject"], default=None, help="按预检判定筛选")
    p_list.add_argument("--issue", default=None, help="按问题编码筛选（如 LOW_DPI / LOW_SHARPNESS）")
    p_list.add_argument("--unwarp", action="store_true", help="仅显示开启 useDocUnwarping 的书籍")
    p_list.add_argument("--min-pixels", action="store_true", help="仅显示设置了 minPixels 的书籍")
    p_list.add_argument("--status", default=None, help="按扫描状态筛选（pending / skipped / scanning / done / failed）")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    # 6. show
    p_show = sub.add_parser("show", help="查看单本书的详细指标、问题页码与最终 OCR 参数")
    p_show.add_argument("identifier", help="书籍 ID、完整文件名或书名关键字")
    p_show.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    # 7. tag
    p_tag = sub.add_parser("tag", help="手动修改单本书的 OCR 补救参数或状态（自动更新有效参数并留痕）")
    p_tag.add_argument("book_id", type=int, help="books 表中的书籍 ID")
    p_tag.add_argument("--unwarp", choices=["true", "false"], default=None, help="设置 useDocUnwarping")
    p_tag.add_argument("--min-pixels", type=int, default=None, help="设置 minPixels 数值")
    p_tag.add_argument("--clear-min-pixels", action="store_true", help="清除 minPixels")
    p_tag.add_argument(
        "--status",
        choices=["pending", "skipped", "planned", "scanning", "done", "failed", "review_needed"],
        default=None,
        help="更新生命周期状态",
    )
    p_tag.add_argument("--notes", default=None, help="更新备注")
    p_tag.add_argument("--sync-reports", action="store_true", help="修改后同步重新导出报告和 scan_profiles.json")
    p_tag.add_argument("--out-dir", default="output", help="Markdown 报告输出目录")
    p_tag.add_argument("--profiles-json", default="scan_profiles.json", help="导出的参数配置 JSON 路径")

    # 8. preview
    p_prev = sub.add_parser("preview", help="将某本书触发告警的抽样页渲染为 PNG 便于人工抽查")
    p_prev.add_argument("identifier", help="书籍 ID、完整文件名或书名关键字")
    p_prev.add_argument("--out-dir", default="output/previews", help="预览图片保存目录")
    p_prev.add_argument("--dpi", type=int, default=150, help="渲染 DPI（默认 150）")
    p_prev.add_argument("--max-pages", type=int, default=6, help="最多导出页数（默认 6）")

    # 9. pages
    p_pages = sub.add_parser("pages", help="查看某本书逐页质量评估结果与问题页码清单")
    p_pages.add_argument("identifier", help="书籍 ID、完整文件名或书名关键字")
    p_pages.add_argument("--only-problems", action="store_true", help="仅显示存在质量问题的页面")
    p_pages.add_argument(
        "--verdict",
        choices=["pass", "warn", "reject", "blank"],
        default=None,
        help="按单页判定筛选",
    )
    p_pages.add_argument("--issue", default=None, help="按单页问题编码筛选（如 SEVERE_BLUR / LOW_DPI）")
    p_pages.add_argument("--limit", type=int, default=100, help="最多打印明细行数（0=不限制，默认 100）")
    p_pages.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    return parser


def _print_status(store: QualityStore, as_json: bool) -> None:
    summary = store.get_summary()
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    flags = summary["flags"]
    v = summary["verdicts"]
    dt = summary["docTypes"]
    print(f"=== 书籍质量流水线状态 ({store.db_path}) ===")
    print(
        f"  文件总数: {(flags['pdf_total'] or 0) + (flags['skipped_total'] or 0)} "
        f"(PDF {flags['pdf_total'] or 0} 本, 非 PDF 跳过 {flags['skipped_total'] or 0} 个)"
    )
    print(
        f"  预检判定: pass={v.get('pass', 0)} / warn={v.get('warn', 0)} / reject={v.get('reject', 0)}"
    )
    print(
        "  文档类型: " + ", ".join(f"{k}={cnt}" for k, cnt in sorted(dt.items()))
    )
    print(f"  带目录书: {flags['has_toc_total'] or 0} / {flags['pdf_total'] or 0} 本")
    print(
        f"  检测覆盖: 逐页全检={flags.get('full_page_books') or 0} 本 | "
        f"抽样检测={flags.get('api_sample_books') or 0} 本"
    )
    print(
        f"  逐页分布: 已入库={flags['sampled_page_rows'] or 0} 页 "
        f"(正常={flags.get('total_clean_pages') or 0} / "
        f"告警={flags.get('total_warn_pages') or 0} / "
        f"严重={flags.get('total_severe_pages') or 0} / "
        f"空白={flags.get('total_blank_pages') or 0})"
    )
    print("\n=== 生命周期进度 ===")
    for row in summary["progress"]:
        print(
            f"  status={row['status']:<13s} | 书籍={row['book_count']:>3d} "
            f"(标记={row['flagged_count']:>2d}) | 总页数={row['total_pages']:>6d} "
            f"| 分块={row['done_chunks']}/{row['total_chunks']}"
        )
    print("\n=== OCR 参数标记分布 ===")
    print(f"  重点标记总计:                         {flags['flagged_total'] or 0} 本")
    print(f"  - 双开 (useDocUnwarping + minPixels): {flags['both_cnt'] or 0} 本")
    print(f"  - 仅开启 useDocUnwarping:             {flags['unwarp_only'] or 0} 本")
    print(f"  - 仅设置 minPixels:                   {flags['minpx_only'] or 0} 本")
    print(f"  - 文本层乱码 (visual_ocr_only):       {flags['visual_only'] or 0} 本")
    print(
        f"  明细记录: issues={flags['issue_rows'] or 0} 条, sampled_pages={flags['sampled_page_rows'] or 0} 页"
    )


def _print_list(rows: list[dict], as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    print(f"共匹配 {len(rows)} 条记录：")
    for r in rows:
        uw = "Y" if r["use_doc_unwarping"] else "-"
        mp = str(r["min_pixels"]) if r["min_pixels"] is not None else "-"
        vis = "Y" if r["visual_ocr_only"] else "-"
        score = str(r["pre_score"]) if r["pre_score"] is not None else "-"
        pages = str(r["page_count"]) if r["page_count"] is not None else "-"
        issues = r.get("non_page_issues") or "-"
        print(
            f"  id={r['id']:>2d} | {r['status']:<8s} | {str(r['pre_verdict'] or '-'):<6s} "
            f"| score={score:>3s} | p={pages:>4s} | unwarp={uw} | minPx={mp:<6s} | vis={vis} "
            f"| {issues} | {r['file_name']}"
        )


def _print_show(detail: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(detail, ensure_ascii=False, indent=2))
        return
    b = detail["book"]
    mode_s = "逐页全检" if b.get("inspection_mode") == "full_page" else f"抽样({b.get('sampled_pages')}页)"
    print(f"=== 书籍详情 [id={b['id']}] ===")
    print(f"  文件名:   {b['file_name']}")
    print(f"  路径:     {b['file_path']}")
    print(
        f"  基本信息: status={b['status']} | {b['file_size_mb']} MB | "
        f"页数={b['page_count']} | 检测={mode_s} | 目录={'有' if b['has_toc'] else '无'}({b['toc_entries']})"
    )
    print(
        f"  预检结论: passed={bool(b['pre_passed'])} | verdict={b['pre_verdict']} | "
        f"score={b['pre_score']} | type={b['document_type']}"
    )
    if b.get("problem_pages") is not None:
        ratio_pct = (b.get("problem_page_ratio") or 0.0) * 100.0
        print(
            f"  逐页统计: 正常={b.get('clean_pages')} | 告警={b.get('warn_pages')} | "
            f"严重={b.get('severe_pages')} | 空白={b.get('blank_pages')} | "
            f"问题页={b.get('problem_pages')}/{b.get('sampled_pages')} ({ratio_pct:.1f}%)"
        )
    print(
        f"  关键指标: minDPI={b['min_effective_dpi']} | "
        f"minSharpness={b['min_sharpness_score']} | minContrast={b['min_contrast']}"
    )
    print(f"  标记参数: {b['effective_ocr_payload_json']}")
    if b["notes"]:
        print(f"  备注:     {b['notes']}")

    print("\n  触发问题（含精确页码区间）:")
    if not detail["issues"]:
        print("    (无)")
    for iss in detail["issues"]:
        pgs = json.loads(iss["affected_pages_json"] or "[]")
        rng = format_page_ranges(pgs, max_segments=12) if pgs else "-"
        print(
            f"    - [{iss['severity']}] {iss['code']} ({len(pgs)}页): {iss['message']}\n"
            f"      页码: {rng}"
        )

    bad_pages = [
        pg for pg in detail["sampledPages"] if json.loads(pg["issues_json"] or "[]")
    ]
    # Sort severe pages first for compact display
    rank_map = {"reject": 0, "warn": 1, "blank": 2, "pass": 3}
    bad_pages_sorted = sorted(
        bad_pages,
        key=lambda pg: (rank_map.get(pg.get("page_verdict") or "warn", 1), pg["page_number"]),
    )
    print(f"\n  问题页明细 ({len(bad_pages)} / {len(detail['sampledPages'])} 页，按严重程度优先展示前 25 页):")
    for pg in bad_pages_sorted[:25]:
        print(
            f"    - p.{pg['page_number']:>4d} [{str(pg.get('page_verdict') or '-'):<6s}] ({pg['page_type']:<7s}) "
            f"DPI={pg['effective_dpi']} sharp={pg['sharpness_score']} "
            f"contrast={pg['contrast']} issues={pg['issues_json']}"
        )
    if len(bad_pages) > 25:
        print(
            f"    ... 其余 {len(bad_pages) - 25} 页已省略，执行 "
            f"`python -m book_quality pages {b['id']} --only-problems --limit 0` 查看全部"
        )


def _print_pages(data: dict, *, limit: int, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    b = data["book"]
    pages = data["pages"]
    page_nums = [int(pg["page_number"]) for pg in pages]
    print(f"=== 逐页明细 [id={b['id']}] {b['file_name']} ===")
    print(
        f"  匹配页数: {len(pages)} / {b.get('page_count')} 页 | "
        f"页码区间: {format_page_ranges(page_nums)}"
    )
    shown = pages if (limit <= 0 or len(pages) <= limit) else pages[:limit]
    for pg in shown:
        uw = "U" if pg.get("need_unwarp") else "-"
        mp = "M" if pg.get("need_min_pixels") else "-"
        vo = "V" if pg.get("visual_ocr_only") else "-"
        print(
            f"  p.{pg['page_number']:>4d} | {str(pg.get('page_verdict') or '-'):<6s} | "
            f"{str(pg.get('page_type') or '-'):<7s} | flags={uw}{mp}{vo} | "
            f"DPI={str(pg.get('effective_dpi')):<5s} | sharp={str(pg.get('sharpness_score')):<8s} | "
            f"contrast={str(pg.get('contrast')):<5s} | issues={pg['issues_json']}"
        )
    if limit > 0 and len(pages) > limit:
        print(f"  ... 已截断显示前 {limit} 页（共 {len(pages)} 页），加 `--limit 0` 可查看全部")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db)

    if args.command == "run":
        policy = QualityPolicy(
            max_pages=args.max_pages,
            max_sample_pages=args.sample_pages,
            render_dpi=args.render_dpi,
            recommended_min_pixels=args.min_pixels,
            force_both_unwarp_and_min_pixels_on_flagged=args.force_both,
        )
        cfg = PipelineConfig(
            base_url=args.base_url,
            api_key=args.api_key,
            timeout=args.timeout,
            db_path=db_path,
            output_dir=Path(args.out_dir),
            profiles_json_path=Path(args.profiles_json),
            force_recheck=args.force,
            inspection_mode="full_page" if args.mode == "full" else "api_sample",
            workers=args.workers,
            policy=policy,
        )
        stats = run_quality_pipeline(Path(args.target), cfg)
        return 0 if stats.errors == 0 else 2

    if args.command == "import-json":
        policy = QualityPolicy(
            recommended_min_pixels=args.min_pixels,
            force_both_unwarp_and_min_pixels_on_flagged=args.force_both,
        )
        cfg = PipelineConfig(
            db_path=db_path,
            output_dir=Path(args.out_dir),
            profiles_json_path=Path(args.profiles_json),
            policy=policy,
        )
        res = import_quality_json_to_store(Path(args.json_path), cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    store = QualityStore(db_path)
    if not db_path.exists():
        print(f"错误: 数据库不存在: {db_path}（请先执行 `uv run book-quality run <目录>`）", file=sys.stderr)
        return 1
    store.init_schema()

    if args.command == "report":
        exported = export_all_reports(
            store,
            output_dir=Path(args.out_dir),
            profiles_json_path=Path(args.profiles_json),
        )
        for k, v in exported.items():
            print(f"  - {k}: {v}")
        return 0

    if args.command == "status":
        _print_status(store, as_json=args.as_json)
        return 0

    if args.command == "list":
        rows = store.query_books(
            flagged_only=args.flagged,
            verdict=args.verdict,
            issue_code=args.issue,
            unwarp_only=args.unwarp,
            min_pixels_only=args.min_pixels,
            status=args.status,
        )
        _print_list(rows, as_json=args.as_json)
        return 0

    if args.command == "show":
        detail = store.get_book_detail(args.identifier)
        if detail is None:
            print(f"未找到匹配的书籍: {args.identifier}", file=sys.stderr)
            return 1
        _print_show(detail, as_json=args.as_json)
        return 0

    if args.command == "tag":
        unwarp_val = None if args.unwarp is None else (args.unwarp == "true")
        new_payload = store.update_tags(
            args.book_id,
            use_doc_unwarping=unwarp_val,
            min_pixels=args.min_pixels,
            clear_min_pixels=args.clear_min_pixels,
            status=args.status,
            notes=args.notes,
        )
        print(f"[已更新] book_id={args.book_id} -> {json.dumps(new_payload, ensure_ascii=False)}")
        if args.sync_reports:
            exported = export_all_reports(
                store,
                output_dir=Path(args.out_dir),
                profiles_json_path=Path(args.profiles_json),
            )
            print(f"[已同步报告] {', '.join(str(p) for p in exported.values())}")
        return 0

    if args.command == "preview":
        paths = render_problem_pages(
            store,
            args.identifier,
            output_root=Path(args.out_dir),
            dpi=args.dpi,
            max_pages=args.max_pages,
        )
        print(f"[已导出 {len(paths)} 张问题页预览]")
        for p in paths:
            print(f"  - {p}")
        return 0

    if args.command == "pages":
        data = store.query_book_pages(
            args.identifier,
            only_problems=args.only_problems,
            verdict=args.verdict,
            issue_code=args.issue,
        )
        if data is None:
            print(f"未找到匹配的书籍: {args.identifier}", file=sys.stderr)
            return 1
        _print_pages(data, limit=args.limit, as_json=args.as_json)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
