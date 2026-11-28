from __future__ import annotations

import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import pymupdf

# Process-wide re-entrant lock protecting libmupdf C calls (MuPDF is not thread-safe across threads;
# concurrent entry from multiple worker threads can corrupt setjmp/longjmp stack -> ntdll 0xc0000028).
PYMUPDF_LOCK = threading.RLock()

# Titles that usually close out a chapter rather than start a new semantic unit
_TRAILING_SECTION_RE = re.compile(
    r"^(本章小结|小结|习题|思考题|练习题?|复习题?|课后习题|封底|版权|书名)\b"
)

# Back-matter or major structural headings that remain top-level boundaries even if nested at level 2
_MAJOR_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十百零\d]+[章篇部]|Chapter\s+\d+|Part\s+[IVX\d]+|"
    r"附录[一二三四五六七八九十\dA-Z]*|Appendix\s*[A-Z\d]*|"
    r"绪论|前言|目录|部分习题答案|习题答案|参考文献|References|名词索引|索引)\b",
    re.IGNORECASE,
)

_HEADING_LINE_RE = re.compile(
    r"^(第[一二三四五六七八九十百零\d]+[章篇节部]|Chapter\s+\d+|附录[一二三四五六七八九十\dA-Z]*|\d+(\.\d+){0,2}\s+\S+)",
    re.IGNORECASE,
)

_SENTENCE_END_CHARS = set("。！？.!?\"”’）》)】；;")


@dataclass(slots=True)
class ChunkPlan:
    index: int  # 1-based chunk index
    start_page: int  # 1-based inclusive (actual PDF pages sent to OCR, including any overlap)
    end_page: int  # 1-based inclusive
    logical_start_page: int  # 1-based inclusive (canonical page start after overlap dedup)
    logical_end_page: int  # 1-based inclusive
    overlap_leading_pages: int
    split_reason: str
    start_title: str | None = None

    @property
    def page_count(self) -> int:
        return self.end_page - self.start_page + 1

    @property
    def logical_page_count(self) -> int:
        return self.logical_end_page - self.logical_start_page + 1

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["page_count"] = self.page_count
        data["logical_page_count"] = self.logical_page_count
        return data


@dataclass(slots=True)
class _BoundaryCandidate:
    page: int  # 1-based page where the NEXT chunk would start
    penalty: float
    reason: str
    title: str | None


def _classify_toc_entry(level: int, title: str) -> tuple[float, str]:
    clean = " ".join(title.split())
    if _TRAILING_SECTION_RE.match(clean):
        return 40.0, f"toc-trailing(L{level})"
    if level == 1 or _MAJOR_HEADING_RE.match(clean):
        return 0.0, f"toc-chapter(L{level})"
    if level == 2:
        return 8.0, f"toc-section(L{level})"
    return 18.0, f"toc-subsection(L{level})"


def _extract_toc_candidates(
    doc: pymupdf.Document,
    range_start: int,
    range_end: int,
) -> dict[int, _BoundaryCandidate]:
    """Return best TOC boundary candidate for each 1-based start page in (range_start, range_end]."""
    candidates: dict[int, _BoundaryCandidate] = {}
    for entry in doc.get_toc():
        if len(entry) < 3:
            continue
        level, title, page = int(entry[0]), str(entry[1]).strip(), int(entry[2])
        if not (range_start < page <= range_end):
            continue
        penalty, reason = _classify_toc_entry(level, title)
        existing = candidates.get(page)
        if existing is None or penalty < existing.penalty:
            candidates[page] = _BoundaryCandidate(
                page=page,
                penalty=penalty,
                reason=reason,
                title=" ".join(title.split()),
            )
    return candidates


def _page_visual_metrics(page: pymupdf.Page) -> tuple[bool, float]:
    """Return (is_blank, bottom_whitespace_ratio) using fast low-DPI grayscale raster."""
    pix = page.get_pixmap(dpi=36, colorspace=pymupdf.csGRAY, alpha=False)
    width, height = pix.width, pix.height
    if width <= 0 or height <= 0:
        return True, 1.0
    samples = pix.samples
    # Check active (dark) pixel density per row
    dark_rows: list[int] = []
    threshold = 235
    row_min_dark = max(2, int(width * 0.004))
    for y in range(height):
        row = samples[y * width : (y + 1) * width]
        dark_count = sum(1 for px in row if px < threshold)
        if dark_count >= row_min_dark:
            dark_rows.append(y)

    if len(dark_rows) <= max(2, int(height * 0.015)):
        return True, 1.0

    last_dark_y = dark_rows[-1]
    bottom_whitespace_ratio = max(0.0, (height - 1 - last_dark_y) / height)
    return False, bottom_whitespace_ratio


def _heuristic_boundary_score(
    doc: pymupdf.Document,
    next_start_page: int,
    metrics_cache: dict[int, tuple[bool, float]],
) -> _BoundaryCandidate:
    """Estimate semantic safety of splitting between (next_start_page - 1) and next_start_page."""
    prev_idx = next_start_page - 2
    next_idx = next_start_page - 1

    prev_page = doc[prev_idx]
    next_page = doc[next_idx]

    if prev_idx not in metrics_cache:
        metrics_cache[prev_idx] = _page_visual_metrics(prev_page)
    if next_idx not in metrics_cache:
        metrics_cache[next_idx] = _page_visual_metrics(next_page)

    prev_blank, prev_bottom_ws = metrics_cache[prev_idx]
    next_blank, _ = metrics_cache[next_idx]

    penalty = 55.0
    reasons: list[str] = []

    if prev_blank or next_blank:
        penalty -= 35.0
        reasons.append("blank-page")
    elif prev_bottom_ws >= 0.35:
        penalty -= 20.0
        reasons.append(f"bottom-ws={prev_bottom_ws:.0%}")
    elif prev_bottom_ws >= 0.20:
        penalty -= 10.0
        reasons.append(f"bottom-ws={prev_bottom_ws:.0%}")

    # Native text signals when available
    prev_text = prev_page.get_text("text").strip()
    next_text = next_page.get_text("text").strip()
    if prev_text:
        last_line = prev_text.splitlines()[-1].strip()
        if last_line and last_line[-1] in _SENTENCE_END_CHARS:
            penalty -= 8.0
            reasons.append("sentence-end")
        else:
            penalty += 6.0
            reasons.append("mid-sentence")

    if next_text:
        first_line = next_text.splitlines()[0].strip()
        if _HEADING_LINE_RE.match(first_line):
            penalty -= 15.0
            reasons.append("heading-start")

    label = "heuristic(" + ",".join(reasons) + ")" if reasons else "heuristic(fallback)"
    return _BoundaryCandidate(
        page=next_start_page,
        penalty=max(5.0, penalty),
        reason=label,
        title=None,
    )


def plan_semantic_chunks(
    pdf_path: str | Path,
    *,
    max_pages: int = 100,
    overlap: int = 0,
    page_range: tuple[int, int] | None = None,
    fast_no_raster: bool = False,
) -> tuple[int, list[ChunkPlan]]:
    """Compute semantic-aware chunk plan for a PDF.

    Returns (total_pdf_pages, list_of_ChunkPlan).
    """
    if max_pages < 2:
        raise ValueError("max_pages must be >= 2.")
    if overlap < 0 or overlap >= max_pages:
        raise ValueError("overlap must be >= 0 and < max_pages.")

    PYMUPDF_LOCK.acquire()
    doc: pymupdf.Document | None = None
    try:
        doc = pymupdf.open(str(pdf_path))
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("PDF has 0 pages.")

        if page_range is not None:
            range_start, range_end = page_range
            if range_start < 1 or range_end > total_pages or range_start > range_end:
                raise ValueError(
                    f"Invalid page_range {page_range} for PDF with {total_pages} pages."
                )
        else:
            range_start, range_end = 1, total_pages

        # Lookup title for the very first logical page
        toc_all = {
            int(e[2]): " ".join(str(e[1]).split())
            for e in doc.get_toc()
            if len(e) >= 3 and range_start <= int(e[2]) <= range_end
        }

        span = range_end - range_start + 1
        if span <= max_pages:
            return total_pages, [
                ChunkPlan(
                    index=1,
                    start_page=range_start,
                    end_page=range_end,
                    logical_start_page=range_start,
                    logical_end_page=range_end,
                    overlap_leading_pages=0,
                    split_reason="single-chunk",
                    start_title=toc_all.get(range_start),
                )
            ]

        # When overlap > 0, subsequent chunks include `overlap` leading pages from the previous chunk,
        # so their logical page budget is reduced by `overlap` to stay <= max_pages in total.
        max_first_logical = max_pages
        max_next_logical = max_pages - overlap

        toc_candidates = _extract_toc_candidates(doc, range_start, range_end)
        metrics_cache: dict[int, tuple[bool, float]] = {}
        heuristic_cache: dict[int, _BoundaryCandidate] = {}

        # Dynamic programming over logical chunk boundaries.
        # State: offset i in [0..span], representing logical page (range_start + i).
        # dp[i] = (total_cut_penalty, num_chunks, balance_cost, prev_offset, boundary_candidate)
        # Prioritize semantic boundary integrity first (avoid cutting mid-chapter),
        # then minimize total chunks, then balance chunk sizes.
        ideal_len = max(1.0, span / ((span + max_next_logical - 1) // max_next_logical))
        inf = float("inf")
        dp: list[tuple[float, int, float, int, _BoundaryCandidate | None]] = [
            (inf, 10**9, inf, -1, None) for _ in range(span + 1)
        ]
        dp[0] = (0.0, 0, 0.0, -1, None)

        # To avoid inspecting every single page raster on huge PDFs without TOC,
        # only compute visual heuristic scores when no TOC boundary exists in the valid window.
        for start_off in range(span):
            base_pen, base_chunks, base_bal, _, _ = dp[start_off]
            if base_chunks >= 10**9:
                continue

            limit = max_first_logical if start_off == 0 else max_next_logical
            max_end_off = min(span, start_off + limit)

            # Fast path: if we can reach the very end in one chunk, always evaluate it.
            candidate_ends: list[tuple[int, _BoundaryCandidate | None]] = []
            if max_end_off == span:
                candidate_ends.append((span, None))

            # Collect TOC-aligned end offsets inside [start_off + 1, max_end_off]
            toc_in_window = [
                end_off
                for end_off in range(start_off + 1, max_end_off + 1)
                if end_off < span and (range_start + end_off) in toc_candidates
            ]

            for end_off in toc_in_window:
                candidate_ends.append((end_off, toc_candidates[range_start + end_off]))

            # If no good TOC boundary (penalty <= 18) exists in the upper half of the window,
            # also evaluate fallback breakpoints.
            has_good_toc = any(
                toc_candidates[range_start + eo].penalty <= 18.0
                and (eo - start_off) >= max(1, int(limit * 0.45))
                for eo in toc_in_window
            )
            if not has_good_toc and max_end_off < span:
                if fast_no_raster:
                    # O(num_chunks) zero-raster fallback for AutoDL page-independent OCR
                    target_step = max(1, min(limit, int(round(ideal_len))))
                    fast_ends = sorted({min(span - 1, start_off + target_step), max_end_off})
                    for end_off in fast_ends:
                        next_page = range_start + end_off
                        if next_page not in toc_candidates:
                            cand = _BoundaryCandidate(
                                page=next_page,
                                penalty=50.0,
                                reason="fast-even-split",
                                title=None,
                            )
                            candidate_ends.append((end_off, cand))
                else:
                    win_min = max(start_off + 1, max_end_off - max(5, limit // 4))
                    for end_off in range(win_min, max_end_off + 1):
                        next_page = range_start + end_off
                        if next_page not in toc_candidates:
                            cand = heuristic_cache.get(next_page)
                            if cand is None:
                                cand = _heuristic_boundary_score(doc, next_page, metrics_cache)
                                heuristic_cache[next_page] = cand
                            candidate_ends.append((end_off, cand))

            for end_off, cand in candidate_ends:
                chunk_len = end_off - start_off
                cut_pen = 0.0 if cand is None else cand.penalty
                # Lightly penalize very tiny fragments (< 15% of max_pages) unless at doc end
                if end_off < span and chunk_len < max(2, int(limit * 0.15)):
                    cut_pen += 25.0
                bal_cost = (chunk_len - ideal_len) ** 2

                new_state = (
                    base_pen + cut_pen,
                    base_chunks + 1,
                    base_bal + bal_cost,
                    start_off,
                    cand,
                )
                cur = dp[end_off]
                if new_state[:3] < cur[:3]:
                    dp[end_off] = new_state

        # Reconstruct path
        segments: list[tuple[int, int, _BoundaryCandidate | None]] = []
        cursor = span
        while cursor > 0:
            _, _, _, prev_off, cand = dp[cursor]
            if prev_off < 0:
                raise RuntimeError("Failed to find valid split path for PDF.")
            segments.append((prev_off, cursor, cand))
            cursor = prev_off
        segments.reverse()

        plans: list[ChunkPlan] = []
        for idx, (s_off, e_off, _end_cand) in enumerate(segments, start=1):
            logical_start = range_start + s_off
            logical_end = range_start + e_off - 1
            actual_overlap = min(overlap, logical_start - range_start) if idx > 1 else 0
            actual_start = logical_start - actual_overlap
            actual_end = logical_end

            if idx == 1:
                reason = "start-of-document"
                start_title = toc_all.get(logical_start)
            else:
                prev_cand = segments[idx - 2][2]
                reason = prev_cand.reason if prev_cand else "boundary"
                start_title = (
                    prev_cand.title
                    if prev_cand and prev_cand.title
                    else toc_all.get(logical_start)
                )

            plans.append(
                ChunkPlan(
                    index=idx,
                    start_page=actual_start,
                    end_page=actual_end,
                    logical_start_page=logical_start,
                    logical_end_page=logical_end,
                    overlap_leading_pages=actual_overlap,
                    split_reason=reason,
                    start_title=start_title,
                )
            )

        return total_pages, plans
    finally:
        if doc is not None:
            doc.close()
        PYMUPDF_LOCK.release()


def materialize_chunk_pdfs(
    pdf_path: str | Path,
    plans: list[ChunkPlan],
    chunks_dir: str | Path,
    *,
    force: bool = False,
) -> list[Path]:
    """Slice source PDF into per-chunk PDF files losslessly using PyMuPDF."""
    out_dir = Path(chunks_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    with PYMUPDF_LOCK:
        src = pymupdf.open(str(pdf_path))
        try:
            for plan in plans:
                chunk_path = out_dir / (
                    f"part_{plan.index:02d}_p{plan.start_page:04d}-{plan.end_page:04d}.pdf"
                )
                if force or not chunk_path.exists():
                    dst = pymupdf.open()
                    try:
                        dst.insert_pdf(
                            src,
                            from_page=plan.start_page - 1,
                            to_page=plan.end_page - 1,
                        )
                        dst.save(str(chunk_path), garbage=3, deflate=True)
                    finally:
                        dst.close()
                paths.append(chunk_path)
        finally:
            src.close()

    return paths
