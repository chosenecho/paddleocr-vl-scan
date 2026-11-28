from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from book_quality.config import (
    FORCED_DISABLED_OPTIONS,
    LOW_DPI_ISSUE_CODES,
    UNWARP_ISSUE_CODES,
    QualityPolicy,
)


@dataclass(slots=True)
class QualityDecision:
    is_flagged: bool
    tags: list[str]
    use_doc_orientation_classify: bool
    use_doc_unwarping: bool
    min_pixels: int | None
    max_pixels: int | None
    visual_ocr_only: bool
    extra_overrides: dict[str, Any]
    effective_payload: dict[str, Any]
    notes: str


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


def evaluate_quality_report(
    quality: dict[str, Any],
    policy: QualityPolicy | None = None,
) -> QualityDecision:
    """Turn a raw /api/v1/quality/pdf response into structured tags & OCR parameters."""
    pol = policy or QualityPolicy()
    issues = quality.get("issues") or []
    rec = dict(quality.get("recommendedOcrPayload") or {})
    doc_type = quality.get("documentType") or "unknown"

    non_page_codes = [
        i.get("code", "")
        for i in issues
        if i.get("code")
        and i.get("code") != "PAGE_COUNT_EXCEEDS_LIMIT"
        and i.get("severity") != "info"
    ]
    code_set = set(non_page_codes)

    use_orient = bool(
        rec.get(
            "useDocOrientationClassify",
            pol.enable_orientation_for_non_native and doc_type in ("scanned", "hybrid"),
        )
    )
    need_unwarp = bool(rec.get("useDocUnwarping")) or bool(code_set & UNWARP_ISSUE_CODES)
    need_min_px = ("minPixels" in rec) or bool(code_set & LOW_DPI_ISSUE_CODES)
    visual_ocr_only = "GARBLED_TEXT_LAYER" in code_set

    if pol.force_both_unwarp_and_min_pixels_on_flagged and (need_unwarp or need_min_px):
        need_unwarp = True
        need_min_px = True

    min_pixels: int | None = None
    if need_min_px:
        raw_min_px = rec.get("minPixels")
        min_pixels = int(raw_min_px) if raw_min_px is not None else pol.recommended_min_pixels

    max_pixels = int(rec["maxPixels"]) if rec.get("maxPixels") is not None else None
    extra_overrides = {
        k: v
        for k, v in rec.items()
        if k not in ("useDocOrientationClassify", "useDocUnwarping", "minPixels", "maxPixels")
    }

    summary = quality.get("summary") or {}
    problem_pages = summary.get("problemPages")
    severe_pages = summary.get("severePages")
    page_count = quality.get("pageCount") or 0

    tags: list[str] = []
    notes_parts: list[str] = []
    if need_unwarp:
        tags.append("useDocUnwarping")
        notes_parts.append("开启曲面/褶皱矫正(useDocUnwarping=true)")
    if min_pixels is not None:
        tags.append("minPixels")
        notes_parts.append(f"提高最小像素下限(minPixels={min_pixels})")
    if visual_ocr_only:
        tags.append("visualOcrOnly")
        notes_parts.append("文本层CMap损坏，禁止直接抽文本，必须走视觉OCR")
    if quality.get("verdict") == "reject":
        tags.append("rejected")
        notes_parts.append("预检未通过(reject)，需人工复核或更换片源")
    if problem_pages is not None and problem_pages > 0 and page_count > 0:
        ratio_pct = problem_pages / page_count * 100.0
        sev_part = f"，其中严重 {severe_pages} 页" if severe_pages else ""
        notes_parts.append(f"逐页检测问题页 {problem_pages}/{page_count} ({ratio_pct:.1f}%{sev_part})")

    is_flagged = (
        need_unwarp
        or (min_pixels is not None)
        or visual_ocr_only
        or bool(non_page_codes)
        or quality.get("verdict") == "reject"
    )

    effective_payload = compute_effective_payload(
        use_doc_orientation_classify=use_orient,
        use_doc_unwarping=need_unwarp,
        min_pixels=min_pixels,
        max_pixels=max_pixels,
        extra=extra_overrides,
    )

    return QualityDecision(
        is_flagged=is_flagged,
        tags=tags,
        use_doc_orientation_classify=use_orient,
        use_doc_unwarping=need_unwarp,
        min_pixels=min_pixels,
        max_pixels=max_pixels,
        visual_ocr_only=visual_ocr_only,
        extra_overrides=extra_overrides,
        effective_payload=effective_payload,
        notes="；".join(notes_parts),
    )
