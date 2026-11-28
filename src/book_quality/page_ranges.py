from __future__ import annotations

from typing import Iterable


def compress_page_ranges(pages: Iterable[int]) -> list[str]:
    """Collapse sorted positive page numbers into compact range strings like ['1-3', '7', '10-12']."""
    unique = sorted({int(p) for p in pages if int(p) > 0})
    if not unique:
        return []

    ranges: list[str] = []
    start = prev = unique[0]
    for p in unique[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = p
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ranges


def format_page_ranges(
    pages: Iterable[int],
    *,
    max_segments: int | None = None,
) -> str:
    """Format page numbers into a concise human-readable range list."""
    segments = compress_page_ranges(pages)
    if not segments:
        return "-"
    if max_segments is not None and len(segments) > max_segments:
        head = ", ".join(segments[:max_segments])
        return f"{head}, ... (+{len(segments) - max_segments}段)"
    return ", ".join(segments)
