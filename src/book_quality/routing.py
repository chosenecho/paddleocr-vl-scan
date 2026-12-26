"""Conservative native-text routing. Call inspect_page while holding PYMUPDF_LOCK."""
from __future__ import annotations

import re

MODES = {"quality": "full", "balanced": "hybrid", "economy": "economy"}
MODE_NAMES = {route: name for name, route in MODES.items()} | {"shadow": "shadow"}


def add_mode_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--mode", choices=tuple(MODES), help="Recognition policy (default: quality)")
    group.add_argument("--routing", choices=tuple(MODE_NAMES), help="Low-level route or shadow comparison")


def resolve_route(args):
    return args.routing or MODES[args.mode or "quality"]


def precheck_exclusions(profile, count):
    if not profile or not profile.get("preCheckedAt"):
        return set()
    blocked = set().union(*(profile.get(k) or () for k in
                            ("unwarpPages", "minPixelsPages", "severePages")))
    visual = {page for issue in profile.get("issues", []) if issue.get("code") == "GARBLED_TEXT_LAYER"
              for page in issue.get("pages") or [] if isinstance(page, int) and 1 <= page <= count}
    if profile.get("visualOcrOnly") and not visual:
        return set(range(1, count + 1))
    return blocked | visual


def inspect_page(page, repetition):
    """Return (reason, text or None). Economy only relaxes the length requirement."""
    if page.rotation or page.first_annot or page.first_widget or page.get_links():
        return "rotation_or_annotation", None
    if page.get_images():
        return "raster", None
    display = page.get_bboxlog()
    if any(kind != "fill-text" for kind, *_ in display):
        return "graphics_or_hidden", None
    spans = page.get_texttrace()
    if not spans:
        return ("uncertain_text", None) if display else ("blank", "")
    if not display or any(
        s["type"] != 0 or s["opacity"] != 1 or s["dir"] != (1, 0) or s["colorspace"] not in (1, 3)
        or max(s["color"]) > 0.3 or s["flags"] & 8 or s["size"] < 7 or s.get("layer")
        for s in spans
    ):
        return "unsafe_text", None
    if len({(s["font"], round(s["size"], 1)) for s in spans}) != 1:
        return "mixed_typography", None

    # Require a single reading direction. Guard against superscripts, columns and
    # text clipped out of extraction but present in the original display list.
    bounds = page.rect
    trace = []
    previous = None
    for span in spans:
        size = span["size"]
        for code, glyph, (x, y), box in span["chars"]:
            if glyph <= 0 or not bounds.contains(box):
                return "clipped_or_missing_glyph", None
            if previous:
                end, baseline = previous
                if abs(y - baseline) < 0.2:
                    if x < end - size * 0.25 or x > end + size * 0.8:
                        return "irregular_spacing", None
                elif y - baseline < size * 0.95:
                    return "complex_layout", None
            previous = box[2], y
            trace.append(chr(code))

    lines = []
    bottom = 0
    for x0, y0, x1, y1, text, *_ in page.get_text("blocks"):
        if y0 < bottom or x0 > page.rect.width * 0.3 or x1 > page.rect.width or y1 > page.rect.height:
            return "complex_layout", None
        bottom = y1
        lines.extend(text.strip().splitlines())
    text = "\n".join(lines)
    if not text or "".join(text.split()) != "".join("".join(trace).split()):
        return "text_mismatch", None
    if re.search(r"[^a-zA-Z\u4e00-\u9fff .,?!'’。，！？、：；“”\n]", text):
        return "symbols_or_numbers", None
    if (not re.search(r"[.!?。！？]", text) or any(len(line.strip()) < 15 or "   " in line for line in lines)
            or repetition(text)):
        return "uncertain_prose", None
    if len(text) >= 100:
        return "prose", text
    if len(text) >= 40:
        return "short_prose", text
    return "too_short", None

def summarize_routes(plans, chunks):
    """Count logical output pages once, even when chunk context overlaps."""
    counts = dict(local=0, remote=0, cache=0, reuse=0, unknown=0)
    comparisons = {mode: dict(candidates=0, mismatches=[]) for mode in ("balanced", "economy")}
    for plan, chunk in zip(plans, chunks, strict=True):
        routes = {row["page"]: row for row in chunk.get("bandwidth", {}).get("pageRoutes", [])}
        for page in range(plan.logical_start_page, plan.logical_end_page + 1):
            row = routes.get(page, {})
            counts[row.get("action", "unknown")] += 1
            if "match" in row:
                for mode, result in comparisons.items():
                    if mode == "economy" or row["candidateMode"] == "balanced":
                        result["candidates"] += 1
                        if not row["match"]:
                            result["mismatches"].append(page)
    return {"actions": counts, "shadow": comparisons}
