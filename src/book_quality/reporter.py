from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from book_quality.config import FORCED_DISABLED_OPTIONS
from book_quality.page_ranges import compress_page_ranges, format_page_ranges
from book_quality.store import QualityStore


def _fmt(val: float | None) -> str:
    return "-" if val is None else f"{val:.1f}"


def _pct(num: int | None, den: int | None) -> str:
    if num is None or not den:
        return "-"
    return f"{(num / den) * 100:.1f}%"


def export_all_reports(
    store: QualityStore,
    *,
    output_dir: Path = Path("output"),
    profiles_json_path: Path = Path("scan_profiles.json"),
) -> dict[str, Path]:
    """Generate quality report, profile checklist, page-level problem ledger, and scan_profiles.json."""
    output_dir.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    summary = store.get_summary()
    all_books = store.query_books()
    pdf_books = [b for b in all_books if b["file_ext"] == ".pdf"]
    skipped_books = [b for b in all_books if b["file_ext"] != ".pdf"]
    flagged_books = [b for b in pdf_books if b["is_flagged"]]

    # Fetch issues and per-book remediation page sets in two fast queries
    conn = store.connect()
    try:
        issues_by_book: dict[int, list[dict[str, Any]]] = {}
        for r in conn.execute(
            "SELECT * FROM book_precheck_issues ORDER BY book_id, is_page_limit_only, id"
        ):
            pages = json.loads(r["affected_pages_json"] or "[]")
            issues_by_book.setdefault(r["book_id"], []).append(
                {
                    "code": r["code"],
                    "severity": r["severity"],
                    "message": r["message"],
                    "pages": pages,
                    "pageCount": len(pages),
                    "pageRanges": compress_page_ranges(pages),
                    "pageRangesText": format_page_ranges(pages),
                    "isPageLimitOnly": bool(r["is_page_limit_only"]),
                }
            )

        remediation_by_book: dict[int, dict[str, list[int]]] = {}
        for r in conn.execute(
            """
            SELECT book_id, page_number, page_verdict, need_unwarp, need_min_pixels, visual_ocr_only
            FROM book_sampled_pages
            WHERE has_issues = 1
            ORDER BY book_id ASC, page_number ASC
            """
        ):
            rec = remediation_by_book.setdefault(
                r["book_id"],
                {
                    "problem": [],
                    "severe": [],
                    "warn": [],
                    "blank": [],
                    "unwarp": [],
                    "minPixels": [],
                    "visualOnly": [],
                },
            )
            pn = int(r["page_number"])
            rec["problem"].append(pn)
            pv = r["page_verdict"]
            if pv == "reject":
                rec["severe"].append(pn)
            elif pv == "warn":
                rec["warn"].append(pn)
            elif pv == "blank":
                rec["blank"].append(pn)
            if r["need_unwarp"]:
                rec["unwarp"].append(pn)
            if r["need_min_pixels"]:
                rec["minPixels"].append(pn)
            if r["visual_ocr_only"]:
                rec["visualOnly"].append(pn)
    finally:
        conn.close()

    def _build_page_remediation_obj(book_id: int) -> dict[str, Any]:
        rec = remediation_by_book.get(book_id)
        if not rec:
            return {
                "problemPageCount": 0,
                "problemPageRanges": [],
                "severePageCount": 0,
                "severePageRanges": [],
                "warnPageCount": 0,
                "warnPageRanges": [],
                "blankPageCount": 0,
                "blankPageRanges": [],
                "unwarpPageCount": 0,
                "unwarpPageRanges": [],
                "minPixelsPageCount": 0,
                "minPixelsPageRanges": [],
                "visualOcrOnlyPageCount": 0,
                "visualOcrOnlyPageRanges": [],
            }
        return {
            "problemPageCount": len(rec["problem"]),
            "problemPageRanges": compress_page_ranges(rec["problem"]),
            "severePageCount": len(rec["severe"]),
            "severePageRanges": compress_page_ranges(rec["severe"]),
            "warnPageCount": len(rec["warn"]),
            "warnPageRanges": compress_page_ranges(rec["warn"]),
            "blankPageCount": len(rec["blank"]),
            "blankPageRanges": compress_page_ranges(rec["blank"]),
            "unwarpPageCount": len(rec["unwarp"]),
            "unwarpPageRanges": compress_page_ranges(rec["unwarp"]),
            "minPixelsPageCount": len(rec["minPixels"]),
            "minPixelsPageRanges": compress_page_ranges(rec["minPixels"]),
            "visualOcrOnlyPageCount": len(rec["visualOnly"]),
            "visualOcrOnlyPageRanges": compress_page_ranges(rec["visualOnly"]),
        }

    # 1. Export scan_profiles.json (version 2: includes full per-page ranges)
    default_payload = {
        "useDocOrientationClassify": True,
        **FORCED_DISABLED_OPTIONS,
    }
    marked_entries: list[dict[str, Any]] = []
    standard_entries: list[dict[str, Any]] = []

    for b in pdf_books:
        total_p = b["page_count"] or 0
        b_issues = [i for i in issues_by_book.get(b["id"], []) if not i["isPageLimitOnly"]]
        page_stats = {
            "inspectionMode": b["inspection_mode"] or "api_sample",
            "inspectedPages": b["sampled_pages"] or 0,
            "cleanPages": b["clean_pages"],
            "warnPages": b["warn_pages"],
            "severePages": b["severe_pages"],
            "blankPages": b["blank_pages"],
            "problemPages": b["problem_pages"],
            "problemPageRatio": b["problem_page_ratio"],
            "problemPageRanges": b["problem_page_ranges"] or "-",
        }
        page_rem = _build_page_remediation_obj(b["id"])

        if not b["is_flagged"]:
            standard_entries.append(
                {
                    "id": b["id"],
                    "index": b["source_index"],
                    "name": b["file_name"],
                    "pageCount": total_p,
                    "documentType": b["document_type"],
                    "score": b["pre_score"],
                    "verdict": b["pre_verdict"],
                    "hasToc": bool(b["has_toc"]),
                    "pageStats": page_stats,
                    "pageRemediation": page_rem,
                }
            )
            continue

        overrides: dict[str, Any] = {}
        if b["use_doc_unwarping"]:
            overrides["useDocUnwarping"] = True
        if b["min_pixels"] is not None:
            overrides["minPixels"] = b["min_pixels"]
        if b["max_pixels"] is not None:
            overrides["maxPixels"] = b["max_pixels"]
        overrides.update(json.loads(b["extra_ocr_payload_json"] or "{}"))

        marked_entries.append(
            {
                "id": b["id"],
                "index": b["source_index"],
                "name": b["file_name"],
                "path": b["file_path"],
                "status": b["status"],
                "verdict": b["pre_verdict"],
                "score": b["pre_score"],
                "documentType": b["document_type"],
                "pageCount": total_p,
                "hasToc": bool(b["has_toc"]),
                "pageStats": page_stats,
                "issues": [
                    {
                        "code": i["code"],
                        "severity": i["severity"],
                        "pageCount": i["pageCount"],
                        "pageRatio": round(i["pageCount"] / total_p, 4) if total_p else 0.0,
                        "pageRanges": i["pageRanges"],
                    }
                    for i in b_issues
                ],
                "pageRemediation": page_rem,
                "metrics": {
                    "minEffectiveDpi": b["min_effective_dpi"],
                    "minSharpnessScore": b["min_sharpness_score"],
                    "minContrast": b["min_contrast"],
                },
                "tags": json.loads(b["tags_json"] or "[]"),
                "overrides": overrides,
                "ocrPayload": json.loads(b["effective_ocr_payload_json"] or "{}"),
                "note": b["notes"] or "",
            }
        )

    def _marked_sort_key(e: dict[str, Any]) -> tuple[int, int, int]:
        u = bool(e["overrides"].get("useDocUnwarping"))
        m = "minPixels" in e["overrides"]
        grp = 0 if (u and m) else (1 if u else (2 if m else 3))
        return (grp, e["score"] if e["score"] is not None else -1, e["id"])

    marked_entries.sort(key=_marked_sort_key)

    flags = summary["flags"]
    profiles_payload = {
        "version": 2,
        "generatedAt": generated_at,
        "generatedFrom": str(store.db_path).replace("\\", "/"),
        "defaultPayload": default_payload,
        "summary": {
            "totalPdfs": flags["pdf_total"] or 0,
            "fullPageInspectedPdfs": flags["full_page_books"] or 0,
            "apiSampleInspectedPdfs": flags["api_sample_books"] or 0,
            "totalInspectedPages": flags["sampled_page_rows"] or 0,
            "totalCleanPages": flags["total_clean_pages"] or 0,
            "totalWarnPages": flags["total_warn_pages"] or 0,
            "totalSeverePages": flags["total_severe_pages"] or 0,
            "totalBlankPages": flags["total_blank_pages"] or 0,
            "totalProblemPages": flags["total_problem_pages"] or 0,
            "markedTotal": len(marked_entries),
            "bothUnwarpAndMinPixels": flags["both_cnt"] or 0,
            "unwarpOnly": flags["unwarp_only"] or 0,
            "minPixelsOnly": flags["minpx_only"] or 0,
            "visualOcrOnlyNote": flags["visual_only"] or 0,
            "standardPdfs": len(standard_entries),
            "skippedNonPdf": len(skipped_books),
        },
        "markedBooks": marked_entries,
        "standardBooks": standard_entries,
        "skippedFiles": [
            {
                "name": sk["file_name"],
                "path": sk["file_path"],
                "extension": sk["file_ext"],
                "sizeBytes": sk["file_size_bytes"],
                "sizeMB": sk["file_size_mb"],
                "reason": sk["skip_reason"],
            }
            for sk in skipped_books
        ],
    }
    profiles_json_path.parent.mkdir(parents=True, exist_ok=True)
    profiles_json_path.write_text(
        json.dumps(profiles_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 2. Export output/scan_profiles.md
    both_list = [
        e for e in marked_entries if e["overrides"].get("useDocUnwarping") and "minPixels" in e["overrides"]
    ]
    unwarp_list = [
        e for e in marked_entries if e["overrides"].get("useDocUnwarping") and "minPixels" not in e["overrides"]
    ]
    minpx_list = [
        e for e in marked_entries if not e["overrides"].get("useDocUnwarping") and "minPixels" in e["overrides"]
    ]
    other_list = [e for e in marked_entries if not e["overrides"]]

    profile_md_lines = [
        "# 特殊书籍 OCR 参数标记清单",
        "",
        f"- **生成时间**：`{generated_at}`",
        f"- **状态库**：`{store.db_path}`",
        f"- **配置文件**：`{profiles_json_path}`",
        f"- **检测覆盖**：逐页全检 `{flags['full_page_books'] or 0}` 本 / 抽样检测 `{flags['api_sample_books'] or 0}` 本（累计入库 `{flags['sampled_page_rows'] or 0}` 页）",
        "- **全局基础参数**：`useDocOrientationClassify=true`，强制关闭 `useChartRecognition=false`、`prettifyMarkdown=false`、`showFormulaNumber=false`",
        "",
        "## 统计总览",
        "",
        "| 分类 | 书籍数 | 附加参数配置 |",
        "| :--- | ---: | :--- |",
        f"| **双开（清晰度/对比度 + 低 DPI）** | **{len(both_list)}** | `useDocUnwarping=true`, `minPixels=602112` |",
        f"| **仅开启曲面矫正（清晰度/对比度告警）** | **{len(unwarp_list)}** | `useDocUnwarping=true` |",
        f"| **仅提高最小像素（低 DPI 告警）** | **{len(minpx_list)}** | `minPixels=602112` |",
        f"| **仅标记强制视觉 OCR（文本层乱码等）** | **{len(other_list)}** | 默认参数（走视觉 OCR） |",
        f"| **常规高清书籍** | **{len(standard_entries)}** | 默认参数 |",
        f"| **非 PDF 跳过** | **{len(skipped_books)}** | 跳过 |",
        "",
    ]

    def _append_profile_table(title: str, items: list[dict[str, Any]]) -> None:
        profile_md_lines.extend(
            [
                f"## {title}（{len(items)} 本）",
                "",
                "| ID | 书名 | 评分 | 页数 | 问题页(严重) | 问题占比 | 触发问题与页码 |",
                "| ---: | :--- | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for e in items:
            ps = e["pageStats"]
            prob_cnt = ps.get("problemPages") or 0
            sev_cnt = ps.get("severePages") or 0
            ratio_s = _pct(prob_cnt, e["pageCount"])
            iss_parts = []
            for i in e["issues"]:
                r_segs = i["pageRanges"]
                if len(r_segs) > 4:
                    r_txt = ", ".join(r_segs[:4]) + f", ...(+{len(r_segs) - 4}段)"
                else:
                    r_txt = ", ".join(r_segs) if r_segs else "-"
                iss_parts.append(f"`{i['code']}`({i['pageCount']}p: {r_txt})")
            iss_str = "; ".join(iss_parts) or "-"
            profile_md_lines.append(
                f"| {e['id']} | {e['name']} | {e['score']} | {e['pageCount']} | "
                f"{prob_cnt} ({sev_cnt}) | {ratio_s} | {iss_str} |"
            )
        profile_md_lines.append("")

    _append_profile_table("一、同时开启 `useDocUnwarping=true` 且设置 `minPixels`", both_list)
    _append_profile_table("二、仅开启 `useDocUnwarping=true`", unwarp_list)
    _append_profile_table("三、仅设置 `minPixels`", minpx_list)
    _append_profile_table("四、其他特殊标记", other_list)

    profiles_md_path = output_dir / "scan_profiles.md"
    profiles_md_path.write_text("\n".join(profile_md_lines), encoding="utf-8")

    # 3. Export output/quality_report.md
    v = summary["verdicts"]
    dt_str = ", ".join(f"`{k}`: **{cnt}**" for k, cnt in sorted(summary["docTypes"].items()))
    inspected_pages = flags["sampled_page_rows"] or 0
    quality_md_lines = [
        "# PDF 质量评估总报告（来自 SQLite 状态库）",
        "",
        f"- **生成时间**：`{generated_at}`",
        f"- **状态库**：`{store.db_path}`",
        f"- **文件总数**：`{len(all_books)}`（PDF `{len(pdf_books)}` 本，非 PDF 跳过 `{len(skipped_books)}` 个）",
        f"- **检测覆盖**：逐页全检 `{flags['full_page_books'] or 0}` 本 / 抽样检测 `{flags['api_sample_books'] or 0}` 本",
        "",
        "## 1. 总体统计",
        "",
        "| 维度 | 统计 |",
        "| :--- | :--- |",
        f"| 整书判定 (`verdict`) | `pass`: **{v.get('pass', 0)}** / `warn`: **{v.get('warn', 0)}** / `reject`: **{v.get('reject', 0)}** |",
        f"| 文档类型 (`documentType`) | {dt_str} |",
        f"| 逐页质量分布（共 `{inspected_pages}` 页） | 正常 `pass`: **{flags['total_clean_pages'] or 0}** / 轻度 `warn`: **{flags['total_warn_pages'] or 0}** / 严重 `reject`: **{flags['total_severe_pages'] or 0}** / 空白 `blank`: **{flags['total_blank_pages'] or 0}** |",
        f"| 重点标记书籍 (`is_flagged=1`) | **{len(flagged_books)}** 本 |",
        f"| 带 PDF 书签目录 (`has_toc=1`) | **{flags['has_toc_total'] or 0}** / {len(pdf_books)} 本 |",
        "",
        "### 问题编码分布",
        "",
        "| 问题编码 (`code`) | 触发书籍数 |",
        "| :--- | ---: |",
    ]
    for item in summary["issues"]:
        quality_md_lines.append(f"| `{item['code']}` | {item['book_count']} |")

    quality_md_lines.extend(
        [
            "",
            "## 2. 全量书籍明细（按风险与评分升序）",
            "",
            "| ID | 书名 | 模式 | 页数 | 正常页 | 告警页 | 严重页 | 空白页 | 问题占比 | 判定 | 评分 | 标记 |",
            "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- | ---: | :--- |",
        ]
    )
    for b in pdf_books:
        mode_s = "全页" if b["inspection_mode"] == "full_page" else "抽样"
        pc = b["page_count"] or 0
        prob_s = _pct(b["problem_pages"], b["sampled_pages"] or pc)
        tags_s = ", ".join(json.loads(b["tags_json"] or "[]")) or "-"
        quality_md_lines.append(
            f"| {b['id']} | {b['file_name']} | {mode_s} | {pc or '-'} | "
            f"{b['clean_pages'] if b['clean_pages'] is not None else '-'} | "
            f"{b['warn_pages'] if b['warn_pages'] is not None else '-'} | "
            f"{b['severe_pages'] if b['severe_pages'] is not None else '-'} | "
            f"{b['blank_pages'] if b['blank_pages'] is not None else '-'} | "
            f"{prob_s} | `{b['pre_verdict'] or '-'}` | "
            f"{b['pre_score'] if b['pre_score'] is not None else '-'} | {tags_s} |"
        )
    quality_md_lines.append("")

    quality_md_path = output_dir / "quality_report.md"
    quality_md_path.write_text("\n".join(quality_md_lines), encoding="utf-8")

    # 4. Export output/problem_pages.md (Dedicated page-level problem ledger!)
    books_with_problems = [
        b
        for b in pdf_books
        if (b["problem_pages"] or 0) > 0 or bool(remediation_by_book.get(b["id"], {}).get("problem"))
    ]
    books_with_problems.sort(
        key=lambda b: (
            -(b["severe_pages"] or 0),
            -(b["problem_page_ratio"] or 0.0),
            b["pre_score"] if b["pre_score"] is not None else 999,
            b["id"],
        )
    )

    prob_md_lines = [
        "# 逐页质量问题账本（精确到每本书的问题页码）",
        "",
        f"- **生成时间**：`{generated_at}`",
        f"- **状态库**：`{store.db_path}`",
        f"- **含问题页书籍数**：`{len(books_with_problems)}` / `{len(pdf_books)}` 本 PDF",
        f"- **累计问题页**：`{flags['total_problem_pages'] or 0}` 页（其中严重页 `reject`: **{flags['total_severe_pages'] or 0}** 页，告警页 `warn`: **{flags['total_warn_pages'] or 0}** 页，空白页 `blank`: **{flags['total_blank_pages'] or 0}** 页）",
        "",
        "> 说明：页码区间采用无损压缩格式（如 `1-3, 15, 20-25`），完整逐页指标（DPI / 清晰度 / 对比度 / 乱码率）均保存在 SQLite `book_sampled_pages` 表与 `v_problem_pages` 视图中，可通过 `python -m book_quality pages <book_id> --only-problems` 查询。",
        "",
    ]

    for b in books_with_problems:
        bid = b["id"]
        pc = b["page_count"] or 0
        inspected = b["sampled_pages"] or pc
        rec = remediation_by_book.get(bid, {})
        b_issues = [i for i in issues_by_book.get(bid, []) if not i["isPageLimitOnly"]]
        mode_tag = "全页检测" if b["inspection_mode"] == "full_page" else f"抽样{inspected}页"

        prob_md_lines.append(f"## [{bid}] {b['file_name']}")
        prob_md_lines.append(
            f"- **概况**：`{mode_tag}` | 整书判定=`{b['pre_verdict']}` | 评分=`{b['pre_score']}` | "
            f"总页数=`{pc}` | 正常=`{b['clean_pages']}` | 告警=`{b['warn_pages']}` | "
            f"严重=`{b['severe_pages']}` | 空白=`{b['blank_pages']}` | "
            f"问题页占比=`{_pct(b['problem_pages'], inspected)}`"
        )
        if rec.get("severe"):
            prob_md_lines.append(
                f"- **严重缺陷页 ({len(rec['severe'])} 页)**：`{format_page_ranges(rec['severe'])}`"
            )
        if rec.get("unwarp"):
            prob_md_lines.append(
                f"- **需曲面矫正页 `useDocUnwarping` ({len(rec['unwarp'])} 页)**：`{format_page_ranges(rec['unwarp'])}`"
            )
        if rec.get("minPixels"):
            prob_md_lines.append(
                f"- **需提高像素页 `minPixels` ({len(rec['minPixels'])} 页)**：`{format_page_ranges(rec['minPixels'])}`"
            )
        if rec.get("visualOnly"):
            prob_md_lines.append(
                f"- **文本层乱码页 `visualOcrOnly` ({len(rec['visualOnly'])} 页)**：`{format_page_ranges(rec['visualOnly'])}`"
            )
        if rec.get("blank"):
            prob_md_lines.append(
                f"- **空白页 ({len(rec['blank'])} 页)**：`{format_page_ranges(rec['blank'])}`"
            )
        if b_issues:
            prob_md_lines.append("- **按问题类型明细**：")
            for i in b_issues:
                prob_md_lines.append(
                    f"  - `{i['code']}` (`{i['severity']}`, {i['pageCount']} 页 / {_pct(i['pageCount'], inspected)})：`{i['pageRangesText']}`"
                )
        prob_md_lines.append("")

    problem_pages_md_path = output_dir / "problem_pages.md"
    problem_pages_md_path.write_text("\n".join(prob_md_lines), encoding="utf-8")

    return {
        "profilesJson": profiles_json_path,
        "profilesMd": profiles_md_path,
        "qualityMd": quality_md_path,
        "problemPagesMd": problem_pages_md_path,
    }
