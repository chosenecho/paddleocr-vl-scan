from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pymupdf

from book_quality.page_ranges import compress_page_ranges, format_page_ranges

# Default thresholds aligned with pd_ocr/quality_service.py
DEFAULT_LOCAL_CONFIG: dict[str, Any] = {
    "maxPages": 100,
    "minDpiWarning": 120.0,
    "minDpiReject": 72.0,
    "minSharpnessWarning": 120.0,
    "minSharpnessReject": 35.0,
    "minContrastWarning": 40.0,
    "minContrastReject": 18.0,
    "maxBlankPageRatioWarning": 0.2,
    "maxBlankPageRatioReject": 0.5,
    "maxGarbledTextRatioWarning": 0.05,
    "maxGarbledTextRatioReject": 0.25,
    "renderDpi": 120,
    "minPassScore": 60,
}

SEVERE_PAGE_ISSUES: frozenset[str] = frozenset(
    {
        "EXTREMELY_LOW_DPI",
        "SEVERE_BLUR",
        "EXTREMELY_LOW_CONTRAST",
    }
)

UNWARP_PAGE_ISSUES: frozenset[str] = frozenset(
    {
        "LOW_SHARPNESS",
        "SEVERE_BLUR",
        "LOW_CONTRAST",
        "EXTREMELY_LOW_CONTRAST",
    }
)

LOW_DPI_PAGE_ISSUES: frozenset[str] = frozenset(
    {
        "LOW_DPI",
        "EXTREMELY_LOW_DPI",
    }
)


def _compute_garbled_ratio(text: str) -> tuple[int, float]:
    """Return (non_whitespace_count, garbled_ratio) matching pd_ocr/quality_service.py."""
    stripped = "".join(ch for ch in text if not ch.isspace())
    total = len(stripped)
    if total == 0:
        return 0, 0.0

    bad = 0
    for ch in stripped:
        code = ord(ch)
        if (
            ch == "\ufffd"
            or (0xE000 <= code <= 0xF8FF)
            or (0xF0000 <= code <= 0xFFFFD)
            or (0x100000 <= code <= 0x10FFFD)
            or code < 32
            or code == 127
        ):
            bad += 1
    return total, round(bad / total, 4)


def _extract_image_stats(page: pymupdf.Page) -> tuple[int, float, float | None]:
    """Return (image_count, coverage_ratio, min_effective_dpi_for_significant_images)."""
    rect = page.rect
    page_area = max(float(rect.width * rect.height), 1.0)

    try:
        infos = page.get_image_info(xrefs=True)
    except Exception:
        infos = []

    if not infos:
        return 0, 0.0, None

    total_area = 0.0
    significant_dpis: list[float] = []
    all_dpis: list[float] = []

    for info in infos:
        bbox = info.get("bbox")
        img_w = info.get("width") or 0
        img_h = info.get("height") or 0
        if not bbox or len(bbox) != 4:
            continue
        bw = max(float(bbox[2]) - float(bbox[0]), 0.0)
        bh = max(float(bbox[3]) - float(bbox[1]), 0.0)
        area = bw * bh
        total_area += area

        if bw > 1.0 and bh > 1.0 and img_w > 0 and img_h > 0:
            dpi_x = img_w / (bw / 72.0)
            dpi_y = img_h / (bh / 72.0)
            eff_dpi = min(dpi_x, dpi_y)
            all_dpis.append(eff_dpi)
            if area / page_area >= 0.08:
                significant_dpis.append(eff_dpi)

    coverage = min(round(total_area / page_area, 4), 1.0)
    chosen_dpis = significant_dpis or all_dpis
    min_dpi = round(min(chosen_dpis), 1) if chosen_dpis else None
    return len(infos), coverage, min_dpi


def _compute_visual_metrics(
    page: pymupdf.Page,
    render_dpi: int,
) -> tuple[bool, float, float, float]:
    """
    Rasterize a page to grayscale and return:
    (is_blank, sharpness_score, contrast_p98_p2, mean_brightness).

    Uses uint8 histogram acceleration for exact P2/P50/P98/mean/std/ink_ratio
    while keeping identical Laplacian tile sharpness math as pd_ocr/quality_service.py.
    """
    pix = page.get_pixmap(dpi=render_dpi, colorspace=pymupdf.csGRAY, alpha=False)
    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)

    hist = np.bincount(gray.ravel(), minlength=256)
    total_px = int(hist.sum())
    if total_px == 0:
        return True, 0.0, 0.0, 0.0

    bins = np.arange(256, dtype=np.float64)
    mean_brightness = float((hist * bins).sum() / total_px)
    variance = float((hist * ((bins - mean_brightness) ** 2)).sum() / total_px)
    pixel_std = float(np.sqrt(max(variance, 0.0)))

    cdf = np.cumsum(hist)
    p2 = float(np.searchsorted(cdf, 0.02 * total_px, side="left"))
    p50 = int(np.searchsorted(cdf, 0.50 * total_px, side="left"))
    p98 = float(np.searchsorted(cdf, 0.98 * total_px, side="left"))
    contrast = p98 - p2

    lo = max(0, p50 - 15)
    hi = min(255, p50 + 15)
    bg_count = int(hist[lo : hi + 1].sum())
    ink_ratio = 1.0 - (bg_count / total_px)

    is_blank = (pixel_std < 3.0) or (ink_ratio < 0.002)
    if is_blank:
        return True, 0.0, round(contrast, 2), round(mean_brightness, 2)

    g = gray.astype(np.float32)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return False, 0.0, round(contrast, 2), round(mean_brightness, 2)

    # 4-neighbor discrete Laplacian
    lap = (
        -4.0 * g[1:-1, 1:-1]
        + g[:-2, 1:-1]
        + g[2:, 1:-1]
        + g[1:-1, :-2]
        + g[1:-1, 2:]
    )

    tile = 32
    h, w = lap.shape
    tile_variances: np.ndarray | None = None
    inner_gray = g[1:-1, 1:-1]

    if h >= tile and w >= tile:
        n_rows = h // tile
        n_cols = w // tile
        cropped_g = (
            inner_gray[: n_rows * tile, : n_cols * tile]
            .reshape(n_rows, tile, n_cols, tile)
            .transpose(0, 2, 1, 3)
        )
        cropped_lap = (
            lap[: n_rows * tile, : n_cols * tile]
            .reshape(n_rows, tile, n_cols, tile)
            .transpose(0, 2, 1, 3)
        )
        tile_stds = np.std(cropped_g, axis=(2, 3))
        active_mask = tile_stds > 5.0
        if np.any(active_mask):
            active_lap = cropped_lap[active_mask]
            tile_variances = np.var(active_lap, axis=(1, 2))

    if tile_variances is not None and tile_variances.size > 0:
        sharpness = float(np.percentile(tile_variances, 75))
    else:
        sharpness = float(np.var(lap))

    return False, round(sharpness, 2), round(contrast, 2), round(mean_brightness, 2)


def _reject_report(
    file_size: int,
    code: str,
    message: str,
    *,
    is_encrypted: bool = False,
    page_count: int = 0,
) -> dict[str, Any]:
    return {
        "inspectionMode": "full_page",
        "passed": False,
        "verdict": "reject",
        "score": 0,
        "documentType": "unknown",
        "pageCount": page_count,
        "isEncrypted": is_encrypted,
        "summary": {
            "fileSizeBytes": file_size,
            "sampledPages": 0,
            "nativePages": 0,
            "scannedPages": 0,
            "hybridPages": 0,
            "blankPages": 0,
            "cleanPages": 0,
            "warnPages": 0,
            "severePages": 0,
            "problemPages": 0,
            "problemPageRatio": 0.0,
            "problemPageRanges": "-",
            "blankPageRatio": 0.0,
            "avgGarbledRatio": 0.0,
            "minEffectiveDpi": None,
            "avgSharpnessScore": None,
            "minSharpnessScore": None,
            "minContrast": None,
        },
        "issues": [
            {
                "code": code,
                "severity": "error",
                "message": message,
                "pages": [],
                "pageCount": 0,
                "pageRatio": 0.0,
                "pageRanges": "-",
            }
        ],
        "pages": [],
        "recommendedOcrPayload": {},
        "pageRemediation": {
            "unwarpPages": [],
            "minPixelsPages": [],
            "visualOcrOnlyPages": [],
            "severePages": [],
            "blankPages": [],
        },
    }


def evaluate_pdf_full_pages(
    pdf_path: str | Path,
    quality_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Evaluate EVERY page of a PDF locally using PyMuPDF + NumPy with exact metric parity
    to pd_ocr/quality_service.py, while computing fair ratio-based book scoring and
    recording exact per-page verdicts and problem page numbers.

    This function is top-level & picklable for ProcessPoolExecutor workers on Windows.
    """
    path = Path(pdf_path)
    cfg = dict(DEFAULT_LOCAL_CONFIG)
    if quality_config:
        for k, v in quality_config.items():
            if v is not None:
                cfg[k] = v

    file_size = path.stat().st_size
    if file_size == 0:
        return _reject_report(file_size, "FILE_EMPTY", "PDF 文件为空（0 字节）。")

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        return _reject_report(
            file_size,
            "PDF_CORRUPTED",
            f"无法解析 PDF 文件，可能已损坏或不是有效的 PDF：{exc}",
        )

    try:
        if doc.needs_pass:
            return _reject_report(
                file_size,
                "PDF_ENCRYPTED",
                "PDF 已加密受密码保护，无法读取或解析。",
                is_encrypted=True,
                page_count=0,
            )

        page_count = doc.page_count
        if page_count == 0:
            return _reject_report(
                file_size,
                "PDF_NO_PAGES",
                "PDF 不包含任何页面（0 页）。",
                page_count=0,
            )

        render_dpi = int(cfg["renderDpi"])
        min_dpi_warn = float(cfg["minDpiWarning"])
        min_dpi_rej = float(cfg["minDpiReject"])
        min_sharp_warn = float(cfg["minSharpnessWarning"])
        min_sharp_rej = float(cfg["minSharpnessReject"])
        min_contrast_warn = float(cfg["minContrastWarning"])
        min_contrast_rej = float(cfg["minContrastReject"])
        max_garbled_warn = float(cfg["maxGarbledTextRatioWarning"])
        max_garbled_rej = float(cfg["maxGarbledTextRatioReject"])

        page_reports: list[dict[str, Any]] = []

        blank_pages: list[int] = []
        low_dpi_warn_pages: list[int] = []
        low_dpi_reject_pages: list[int] = []
        blur_warn_pages: list[int] = []
        blur_reject_pages: list[int] = []
        contrast_warn_pages: list[int] = []
        contrast_reject_pages: list[int] = []
        garbled_text_pages: list[int] = []

        unwarp_pages: list[int] = []
        min_pixels_pages: list[int] = []
        severe_pages: list[int] = []
        warn_only_pages: list[int] = []
        clean_pages_cnt = 0

        native_cnt = 0
        scanned_cnt = 0
        hybrid_cnt = 0

        dpis: list[float] = []
        sharpnesses: list[float] = []
        contrasts: list[float] = []
        text_garbled_vals: list[float] = []

        for idx in range(page_count):
            page = doc.load_page(idx)
            page_num = idx + 1
            rect = page.rect

            raw_text = page.get_text("text") or ""
            char_count, garbled_ratio = _compute_garbled_ratio(raw_text)
            image_count, image_coverage, eff_dpi = _extract_image_stats(page)

            page_issues: list[str] = []
            has_meaningful_text = char_count >= 20 and garbled_ratio < max_garbled_rej
            has_significant_image = image_count > 0 and image_coverage >= 0.15

            should_rasterize = (
                (not has_meaningful_text)
                or has_significant_image
                or (garbled_ratio >= max_garbled_warn)
            )

            sharpness: float | None = None
            contrast: float | None = None
            brightness: float | None = None
            is_blank = False

            if should_rasterize:
                is_blank, sharpness, contrast, brightness = _compute_visual_metrics(
                    page,
                    render_dpi=render_dpi,
                )

            if is_blank and char_count < 5:
                page_type = "blank"
                blank_pages.append(page_num)
                page_issues.append("BLANK_PAGE")
            elif has_meaningful_text and has_significant_image:
                page_type = "hybrid"
                hybrid_cnt += 1
            elif has_meaningful_text:
                page_type = "native"
                native_cnt += 1
            elif image_count > 0 or not is_blank:
                page_type = "scanned"
                scanned_cnt += 1
            else:
                page_type = "blank"
                is_blank = True
                blank_pages.append(page_num)
                page_issues.append("BLANK_PAGE")

            if char_count >= 10:
                text_garbled_vals.append(garbled_ratio)
                if garbled_ratio >= max_garbled_warn:
                    garbled_text_pages.append(page_num)
                    page_issues.append("GARBLED_TEXT_LAYER")

            if page_type in ("scanned", "hybrid") and not is_blank:
                if eff_dpi is not None:
                    dpis.append(eff_dpi)
                    if eff_dpi < min_dpi_rej:
                        low_dpi_reject_pages.append(page_num)
                        page_issues.append("EXTREMELY_LOW_DPI")
                    elif eff_dpi < min_dpi_warn:
                        low_dpi_warn_pages.append(page_num)
                        page_issues.append("LOW_DPI")

                if sharpness is not None:
                    sharpnesses.append(sharpness)
                    if sharpness < min_sharp_rej:
                        blur_reject_pages.append(page_num)
                        page_issues.append("SEVERE_BLUR")
                    elif sharpness < min_sharp_warn:
                        blur_warn_pages.append(page_num)
                        page_issues.append("LOW_SHARPNESS")

                if contrast is not None:
                    contrasts.append(contrast)
                    if contrast < min_contrast_rej:
                        contrast_reject_pages.append(page_num)
                        page_issues.append("EXTREMELY_LOW_CONTRAST")
                    elif contrast < min_contrast_warn:
                        contrast_warn_pages.append(page_num)
                        page_issues.append("LOW_CONTRAST")

            issue_set = set(page_issues)
            need_unwarp = bool(issue_set & UNWARP_PAGE_ISSUES)
            need_min_px = bool(issue_set & LOW_DPI_PAGE_ISSUES)
            visual_ocr_only = "GARBLED_TEXT_LAYER" in issue_set

            if need_unwarp:
                unwarp_pages.append(page_num)
            if need_min_px:
                min_pixels_pages.append(page_num)

            is_severe_page = bool(issue_set & SEVERE_PAGE_ISSUES) or (
                visual_ocr_only and garbled_ratio >= max_garbled_rej
            )
            if page_type == "blank":
                page_verdict = "blank"
            elif is_severe_page:
                page_verdict = "reject"
                severe_pages.append(page_num)
            elif page_issues:
                page_verdict = "warn"
                warn_only_pages.append(page_num)
            else:
                page_verdict = "pass"
                clean_pages_cnt += 1

            page_reports.append(
                {
                    "pageNumber": page_num,
                    "pageType": page_type,
                    "pageVerdict": page_verdict,
                    "hasIssues": bool(page_issues),
                    "needUnwarp": need_unwarp,
                    "needMinPixels": need_min_px,
                    "visualOcrOnly": visual_ocr_only,
                    "widthPt": round(float(rect.width), 1),
                    "heightPt": round(float(rect.height), 1),
                    "textCharCount": char_count,
                    "garbledRatio": garbled_ratio,
                    "imageCount": image_count,
                    "imageCoverageRatio": image_coverage,
                    "effectiveDpi": eff_dpi,
                    "isBlank": is_blank,
                    "sharpnessScore": sharpness,
                    "contrast": contrast,
                    "meanBrightness": brightness,
                    "issues": page_issues,
                }
            )
    finally:
        doc.close()

    total_pages = len(page_reports)
    blank_cnt = len(blank_pages)
    blank_ratio = round(blank_cnt / total_pages, 4) if total_pages else 0.0
    non_blank_cnt = max(total_pages - blank_cnt, 1)

    if blank_cnt == total_pages:
        doc_type = "blank"
    elif scanned_cnt > 0 and native_cnt == 0 and hybrid_cnt == 0:
        doc_type = "scanned"
    elif native_cnt > 0 and scanned_cnt == 0 and hybrid_cnt == 0:
        doc_type = "native"
    else:
        doc_type = "hybrid"

    avg_garbled = (
        round(sum(text_garbled_vals) / len(text_garbled_vals), 4)
        if text_garbled_vals
        else 0.0
    )

    # Collect book-level issue records with exact FULL page numbers
    issues: list[dict[str, Any]] = []
    hard_reject = False

    def _add_issue(code: str, severity: str, message: str, pages: list[int]) -> None:
        ratio = round(len(pages) / total_pages, 4) if total_pages and pages else 0.0
        issues.append(
            {
                "code": code,
                "severity": severity,
                "message": message,
                "pages": pages,
                "pageCount": len(pages),
                "pageRatio": ratio,
                "pageRanges": format_page_ranges(pages),
            }
        )

    max_pages = int(cfg["maxPages"])
    if page_count > max_pages:
        # Informational note for chunking; does NOT penalize full-book quality score
        _add_issue(
            "PAGE_COUNT_EXCEEDS_LIMIT",
            "info",
            f"PDF 共 {page_count} 页，超过单次提交上限 {max_pages} 页（下游将自动分块扫描）。",
            [],
        )

    if blank_pages:
        is_blank_err = blank_ratio >= float(cfg["maxBlankPageRatioReject"])
        if is_blank_err:
            hard_reject = True
            _add_issue(
                "EXCESSIVE_BLANK_PAGES",
                "error",
                f"空白/无效页占比过高（{blank_cnt}/{total_pages} 页，{blank_ratio:.1%}）。",
                blank_pages,
            )
        elif blank_ratio >= float(cfg["maxBlankPageRatioWarning"]):
            _add_issue(
                "BLANK_PAGES_DETECTED",
                "warning",
                f"检测到较多空白页（{blank_cnt}/{total_pages} 页，{blank_ratio:.1%}）。",
                blank_pages,
            )
        else:
            _add_issue(
                "BLANK_PAGES_DETECTED",
                "info",
                f"检测到少量空白/隔页（{blank_cnt}/{total_pages} 页，{blank_ratio:.1%}）。",
                blank_pages,
            )

    if low_dpi_reject_pages:
        r = len(low_dpi_reject_pages) / non_blank_cnt
        is_err = r >= 0.5
        if is_err:
            hard_reject = True
        _add_issue(
            "EXTREMELY_LOW_DPI",
            "error" if is_err else "warning",
            f"存在极低分辨率扫描页（有效 DPI < {min_dpi_rej:g}，共 {len(low_dpi_reject_pages)} 页/{r:.1%}，最低 {min(dpis):g} DPI）。",
            low_dpi_reject_pages,
        )
    if low_dpi_warn_pages:
        r = len(low_dpi_warn_pages) / non_blank_cnt
        _add_issue(
            "LOW_DPI",
            "warning",
            f"部分扫描页分辨率偏低（有效 DPI < {min_dpi_warn:g}，共 {len(low_dpi_warn_pages)} 页/{r:.1%}）。",
            low_dpi_warn_pages,
        )

    if blur_reject_pages:
        r = len(blur_reject_pages) / non_blank_cnt
        is_err = r >= 0.5
        if is_err:
            hard_reject = True
        _add_issue(
            "SEVERE_BLUR",
            "error" if is_err else "warning",
            f"检测到严重模糊页面（清晰度 < {min_sharp_rej:g}，共 {len(blur_reject_pages)} 页/{r:.1%}，最低 {min(sharpnesses):g}）。",
            blur_reject_pages,
        )
    if blur_warn_pages:
        r = len(blur_warn_pages) / non_blank_cnt
        _add_issue(
            "LOW_SHARPNESS",
            "warning",
            f"部分页面清晰度偏低（清晰度 < {min_sharp_warn:g}，共 {len(blur_warn_pages)} 页/{r:.1%}）。",
            blur_warn_pages,
        )

    if contrast_reject_pages:
        r = len(contrast_reject_pages) / non_blank_cnt
        is_err = r >= 0.5
        if is_err:
            hard_reject = True
        _add_issue(
            "EXTREMELY_LOW_CONTRAST",
            "error" if is_err else "warning",
            f"检测到极低对比度/暗页（对比度 < {min_contrast_rej:g}，共 {len(contrast_reject_pages)} 页/{r:.1%}，最低 {min(contrasts):g}）。",
            contrast_reject_pages,
        )
    if contrast_warn_pages:
        r = len(contrast_warn_pages) / non_blank_cnt
        _add_issue(
            "LOW_CONTRAST",
            "warning",
            f"部分页面对比度偏低（对比度 < {min_contrast_warn:g}，共 {len(contrast_warn_pages)} 页/{r:.1%}）。",
            contrast_warn_pages,
        )

    if garbled_text_pages:
        r = len(garbled_text_pages) / non_blank_cnt
        _add_issue(
            "GARBLED_TEXT_LAYER",
            "warning",
            f"原生文本层存在编码乱码（共 {len(garbled_text_pages)} 页/{r:.1%}，平均乱码率 {avg_garbled:.1%}），建议走视觉 OCR。",
            garbled_text_pages,
        )

    # Ratio-based full-book scoring (single bad cover/back page does NOT reject the whole book)
    severe_cnt = len(severe_pages)
    warn_cnt = len(warn_only_pages)
    problem_page_nums = sorted(set(severe_pages) | set(warn_only_pages) | set(blank_pages))
    problem_cnt = len(problem_page_nums)
    problem_ratio = round(problem_cnt / total_pages, 4) if total_pages else 0.0

    severe_ratio = severe_cnt / non_blank_cnt
    warn_ratio = warn_cnt / non_blank_cnt
    if severe_ratio >= 0.5:
        hard_reject = True

    penalty = severe_ratio * 70.0 + warn_ratio * 25.0 + blank_ratio * 30.0
    score = max(0, min(100, round(100.0 - penalty)))

    min_pass_score = int(cfg["minPassScore"])
    if hard_reject or score < min_pass_score:
        verdict = "reject"
    elif (severe_cnt + warn_cnt) > 0 or blank_ratio >= float(cfg["maxBlankPageRatioWarning"]) or score < 85:
        verdict = "warn"
    else:
        verdict = "pass"

    recommended: dict[str, Any] = {}
    if doc_type in ("scanned", "hybrid"):
        recommended["useDocOrientationClassify"] = True
        if unwarp_pages:
            recommended["useDocUnwarping"] = True
        if min_pixels_pages:
            recommended["minPixels"] = 602112

    return {
        "inspectionMode": "full_page",
        "passed": (verdict != "reject"),
        "verdict": verdict,
        "score": score,
        "documentType": doc_type,
        "pageCount": page_count,
        "isEncrypted": False,
        "summary": {
            "fileSizeBytes": file_size,
            "sampledPages": total_pages,
            "nativePages": native_cnt,
            "scannedPages": scanned_cnt,
            "hybridPages": hybrid_cnt,
            "blankPages": blank_cnt,
            "cleanPages": clean_pages_cnt,
            "warnPages": warn_cnt,
            "severePages": severe_cnt,
            "problemPages": problem_cnt,
            "problemPageRatio": problem_ratio,
            "problemPageRanges": format_page_ranges(problem_page_nums),
            "blankPageRatio": blank_ratio,
            "avgGarbledRatio": avg_garbled,
            "minEffectiveDpi": min(dpis) if dpis else None,
            "avgSharpnessScore": round(sum(sharpnesses) / len(sharpnesses), 2) if sharpnesses else None,
            "minSharpnessScore": min(sharpnesses) if sharpnesses else None,
            "minContrast": min(contrasts) if contrasts else None,
        },
        "issues": issues,
        "pages": page_reports,
        "recommendedOcrPayload": recommended,
        "pageRemediation": {
            "unwarpPages": unwarp_pages,
            "unwarpPageRanges": compress_page_ranges(unwarp_pages),
            "minPixelsPages": min_pixels_pages,
            "minPixelsPageRanges": compress_page_ranges(min_pixels_pages),
            "visualOcrOnlyPages": garbled_text_pages,
            "visualOcrOnlyPageRanges": compress_page_ranges(garbled_text_pages),
            "severePages": severe_pages,
            "severePageRanges": compress_page_ranges(severe_pages),
            "blankPages": blank_pages,
            "blankPageRanges": compress_page_ranges(blank_pages),
        },
    }
