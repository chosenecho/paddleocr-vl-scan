"""Shared PDF geometry rules, independent of PyMuPDF and its shared lock."""
from __future__ import annotations


def compute_effective_dpi(
    width_pt: float,
    height_pt: float,
    target_dpi: int,
    max_long_edge: int,
    min_long_edge: int = 1500,
) -> int:
    """Preserve the established long-edge scaling and 12–6000 DPI clamp.

    The maximum edge wins when bounds conflict. Integer DPI rounding can put
    actual pixel dimensions slightly outside the requested edge bounds.
    """
    long_pt = max(width_pt, height_pt)
    eff_dpi = float(target_dpi)
    if long_pt > 0:
        est_px = long_pt * eff_dpi / 72.0
        if min_long_edge > 0 and est_px < min_long_edge:
            eff_dpi = eff_dpi * (min_long_edge / est_px)
            est_px = float(min_long_edge)
        if max_long_edge > 0 and est_px > max_long_edge:
            eff_dpi = eff_dpi * (max_long_edge / est_px)
    return min(6000, max(12, int(round(eff_dpi))))
