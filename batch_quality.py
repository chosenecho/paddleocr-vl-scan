from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import fitz

from ocr_client import PdOcrClient


def _inspect_toc_meta(pdf_path: Path) -> dict[str, Any]:
    try:
        with fitz.open(pdf_path) as doc:
            toc = doc.get_toc(simple=True)
            return {
                "tocEntries": len(toc),
                "hasToc": len(toc) > 0,
            }
    except Exception as exc:
        return {"tocEntries": 0, "hasToc": False, "tocError": str(exc)}


def _format_issue_codes(issues: list[dict[str, Any]]) -> str:
    if not issues:
        return "-"
    parts = []
    for item in issues:
        code = item.get("code", "UNKNOWN")
        sev = item.get("severity", "")
        parts.append(f"{code}({sev})" if sev else code)
    return ", ".join(parts)


def _render_markdown_report(
    source_dir: Path,
    results: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    generated_at: str,
) -> str:
    total_pdfs = len(results)
    ok_results = [r for r in results if not r.get("error")]
    err_results = [r for r in results if r.get("error")]

    verdict_counts = {"pass": 0, "warn": 0, "reject": 0}
    doc_type_counts: dict[str, int] = {}
    issue_counts: dict[str, int] = {}
    non_page_limit_warn_or_reject: list[dict[str, Any]] = []

    for r in ok_results:
        q = r["quality"]
        v = q.get("verdict", "unknown")
        if v in verdict_counts:
            verdict_counts[v] += 1
        dt = q.get("documentType", "unknown")
        doc_type_counts[dt] = doc_type_counts.get(dt, 0) + 1
        issues = q.get("issues") or []
        for iss in issues:
            code = iss.get("code", "UNKNOWN")
            issue_counts[code] = issue_counts.get(code, 0) + 1
        non_limit_issues = [
            iss for iss in issues if iss.get("code") != "PAGE_COUNT_EXCEEDS_LIMIT"
        ]
        if v == "reject" or non_limit_issues:
            non_page_limit_warn_or_reject.append(r)

    lines: list[str] = [
        f"# `source_books` PDF 质量检测报告",
        "",
        f"- **检测目录**：`{source_dir}`",
        f"- **生成时间**：`{generated_at}`",
        f"- **文件总数**：`{total_pdfs + len(skipped)}`（PDF `{total_pdfs}` 本，非 PDF 跳过 `{len(skipped)}` 个）",
        "",
        "## 1. 总体统计",
        "",
        "| 维度 | 统计 |",
        "| :--- | :--- |",
        f"| 判定结果 (`verdict`) | `pass`: **{verdict_counts['pass']}** / `warn`: **{verdict_counts['warn']}** / `reject`: **{verdict_counts['reject']}** / 接口失败: **{len(err_results)}** |",
        "| 文档类型 (`documentType`) | "
        + ", ".join(f"`{k}`: **{v}**" for k, v in sorted(doc_type_counts.items()))
        + " |",
        f"| 含非页数类问题（或 `reject`）的书籍 | **{len(non_page_limit_warn_or_reject)}** 本 |",
        f"| 带 PDF 书签目录 (`hasToc`) | **{sum(1 for r in ok_results if r.get('toc', {}).get('hasToc'))}** / {len(ok_results)} 本 |",
        "",
    ]

    if issue_counts:
        lines.extend(
            [
                "### 问题编码分布",
                "",
                "| 问题编码 (`code`) | 触发书籍数 |",
                "| :--- | ---: |",
            ]
        )
        for code, cnt in sorted(issue_counts.items(), key=lambda x: (-x[1], x[0])):
            lines.append(f"| `{code}` | {cnt} |")
        lines.append("")

    # Focus section: rejected / error / non-page-limit issues
    lines.extend(["## 2. 重点关注清单（`reject` / 接口报错 / 除超 100 页外的质量问题）", ""])
    if not non_page_limit_warn_or_reject and not err_results:
        lines.append("无重点异常书籍。")
        lines.append("")
    else:
        lines.extend(
            [
                "| 书名 | 大小(MB) | 页数 | 类型 | 判定 | 评分 | 最小DPI | 最小清晰度 | 最小对比度 | 问题项 |",
                "| :--- | ---: | ---: | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for r in err_results:
            lines.append(
                f"| {r['name']} | {r['sizeMB']:.1f} | - | - | `error` | - | - | - | - | `{r['error']}` |"
            )
        for r in sorted(
            non_page_limit_warn_or_reject,
            key=lambda x: (
                0 if x["quality"].get("verdict") == "reject" else 1,
                x["quality"].get("score", 0),
                x["name"],
            ),
        ):
            q = r["quality"]
            s = q.get("summary") or {}
            min_dpi = s.get("minEffectiveDpi")
            min_sharp = s.get("minSharpnessScore")
            min_contrast = s.get("minContrast")
            lines.append(
                f"| {r['name']} | {r['sizeMB']:.1f} | {q.get('pageCount', '-')} | "
                f"`{q.get('documentType', '-')}` | `{q.get('verdict', '-')}` | {q.get('score', '-')} | "
                f"{f'{min_dpi:.1f}' if min_dpi is not None else '-'} | "
                f"{f'{min_sharp:.1f}' if min_sharp is not None else '-'} | "
                f"{f'{min_contrast:.1f}' if min_contrast is not None else '-'} | "
                f"{_format_issue_codes(q.get('issues') or [])} |"
            )
        lines.append("")

    if skipped:
        lines.extend(["## 3. 非 PDF 文件（已跳过）", ""])
        for sk in skipped:
            lines.append(
                f"- `{sk['name']}` ({sk['extension']}, {sk['sizeMB']:.1f} MB) — {sk['reason']}"
            )
        lines.append("")

    lines.extend(
        [
            "## 4. 全量检测明细（按评分升序）",
            "",
            "| # | 书名 | 大小(MB) | 页数 | 目录 | 类型 | 判定 | 评分 | 最小DPI | 平均清晰度 | 最小对比度 | 问题项 |",
            "| ---: | :--- | ---: | ---: | :---: | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
        ]
    )

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
        if item.get("error"):
            return (0, -1, item["name"])
        q = item["quality"]
        v = q.get("verdict")
        rank = {"reject": 1, "warn": 2, "pass": 3}.get(v, 4)
        return (rank, int(q.get("score", 0)), item["name"])

    for idx, r in enumerate(sorted(results, key=_sort_key), start=1):
        if r.get("error"):
            lines.append(
                f"| {idx} | {r['name']} | {r['sizeMB']:.1f} | - | - | - | `error` | - | - | - | - | `{r['error']}` |"
            )
            continue
        q = r["quality"]
        s = q.get("summary") or {}
        toc_flag = "有" if r.get("toc", {}).get("hasToc") else "无"
        min_dpi = s.get("minEffectiveDpi")
        avg_sharp = s.get("avgSharpnessScore")
        min_contrast = s.get("minContrast")
        lines.append(
            f"| {idx} | {r['name']} | {r['sizeMB']:.1f} | {q.get('pageCount', '-')} | "
            f"{toc_flag} | `{q.get('documentType', '-')}` | `{q.get('verdict', '-')}` | {q.get('score', '-')} | "
            f"{f'{min_dpi:.1f}' if min_dpi is not None else '-'} | "
            f"{f'{avg_sharp:.1f}' if avg_sharp is not None else '-'} | "
            f"{f'{min_contrast:.1f}' if min_contrast is not None else '-'} | "
            f"{_format_issue_codes(q.get('issues') or [])} |"
        )

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="批量对目录中的书籍执行 PDF 质量检测")
    parser.add_argument("target_dir", help="包含书籍的目录路径")
    parser.add_argument(
        "--base-url", default="http://127.0.0.1:8000", help="pd-ocr 服务地址"
    )
    parser.add_argument("--api-key", default=None, help="可选 X-API-Key")
    parser.add_argument(
        "--out-json",
        default="output/source_books_quality_report.json",
        help="输出 JSON 报告路径",
    )
    parser.add_argument(
        "--out-md",
        default="output/source_books_quality_report.md",
        help="输出 Markdown 报告路径",
    )
    parser.add_argument(
        "--timeout", type=float, default=300.0, help="单文件 HTTP 请求超时秒数"
    )
    args = parser.parse_args()

    source_dir = Path(args.target_dir)
    if not source_dir.is_dir():
        print(f"错误: 目录不存在: {source_dir}", file=sys.stderr)
        return 1

    client = PdOcrClient(
        base_url=args.base_url, api_key=args.api_key, timeout=args.timeout
    )
    health = client.health()
    print(f"[健康检查] {json.dumps(health, ensure_ascii=False)}", flush=True)

    all_files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    pdf_files = [p for p in all_files if p.suffix.lower() == ".pdf"]
    other_files = [p for p in all_files if p.suffix.lower() != ".pdf"]

    skipped = [
        {
            "name": p.name,
            "path": str(p),
            "extension": p.suffix.lower(),
            "sizeBytes": p.stat().st_size,
            "sizeMB": round(p.stat().st_size / (1024 * 1024), 2),
            "reason": "非 PDF 文件，pd-ocr 预检接口仅支持 PDF",
        }
        for p in other_files
    ]

    print(
        f"[扫描] 共发现 {len(all_files)} 个文件：PDF {len(pdf_files)} 本，其他格式 {len(skipped)} 个。",
        flush=True,
    )

    results: list[dict[str, Any]] = []
    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)

    t_all = time.monotonic()
    for i, pdf_path in enumerate(pdf_files, start=1):
        size_bytes = pdf_path.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)
        t0 = time.monotonic()
        entry: dict[str, Any] = {
            "index": i,
            "name": pdf_path.name,
            "path": str(pdf_path),
            "sizeBytes": size_bytes,
            "sizeMB": size_mb,
            "toc": _inspect_toc_meta(pdf_path),
        }
        try:
            quality = client.inspect_pdf_quality(pdf_path)
            # Strip bulky per-page details only if needed? Keep compact summary + flagged pages in report
            # Actually keep full quality report except non-issue pages? No, 96 * 20 pages is only ~2MB JSON, keep full!
            elapsed = round(time.monotonic() - t0, 2)
            entry["elapsedSec"] = elapsed
            entry["quality"] = quality
            issues_str = _format_issue_codes(quality.get("issues") or [])
            print(
                f"[{i:02d}/{len(pdf_files)}] {quality.get('verdict', '?'):>6s} "
                f"score={quality.get('score', -1):>3} type={quality.get('documentType', '?'):<7s} "
                f"pages={quality.get('pageCount', 0):>4d} ({size_mb:>6.1f}MB, {elapsed:>4.1f}s) "
                f"| {pdf_path.name} | {issues_str}",
                flush=True,
            )
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 2)
            entry["elapsedSec"] = elapsed
            entry["error"] = f"{type(exc).__name__}: {exc}"
            print(
                f"[{i:02d}/{len(pdf_files)}]  ERROR ({size_mb:>6.1f}MB, {elapsed:>4.1f}s) "
                f"| {pdf_path.name} | {entry['error']}",
                flush=True,
            )
        results.append(entry)

    total_elapsed = round(time.monotonic() - t_all, 2)
    generated_at = datetime.now().isoformat(timespec="seconds")

    payload = {
        "sourceDir": str(source_dir),
        "generatedAt": generated_at,
        "elapsedSec": total_elapsed,
        "totalFiles": len(all_files),
        "pdfCount": len(pdf_files),
        "skippedCount": len(skipped),
        "skipped": skipped,
        "results": results,
    }
    out_json.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md_text = _render_markdown_report(source_dir, results, skipped, generated_at)
    out_md.write_text(md_text, encoding="utf-8")

    print(
        f"\n[完成] 耗时 {total_elapsed:.1f}s。JSON: {out_json} | Markdown: {out_md}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
