from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Always forced disabled in downstream PaddleOCR-VL payloads
FORCED_DISABLED_OPTIONS: dict[str, bool] = {
    "useChartRecognition": False,
    "prettifyMarkdown": False,
    "showFormulaNumber": False,
}

# Issue codes that warrant enabling geometric unwarping
UNWARP_ISSUE_CODES: frozenset[str] = frozenset(
    {
        "LOW_SHARPNESS",
        "SEVERE_BLUR",
        "LOW_CONTRAST",
        "EXTREMELY_LOW_CONTRAST",
    }
)

# Issue codes that warrant raising minPixels
LOW_DPI_ISSUE_CODES: frozenset[str] = frozenset(
    {
        "LOW_DPI",
        "EXTREMELY_LOW_DPI",
    }
)

# Severe per-page issue codes
SEVERE_ISSUE_CODES: frozenset[str] = frozenset(
    {
        "EXTREMELY_LOW_DPI",
        "SEVERE_BLUR",
        "EXTREMELY_LOW_CONTRAST",
    }
)


@dataclass(slots=True)
class QualityPolicy:
    """Configurable thresholds & OCR parameter tagging rules."""

    # Upstream /api/v1/quality/pdf optional qualityConfig overrides (None = server defaults)
    max_pages: int | None = None
    max_sample_pages: int | None = None
    render_dpi: int | None = None
    min_dpi_warning: float | None = None
    min_dpi_reject: float | None = None
    min_sharpness_warning: float | None = None
    min_sharpness_reject: float | None = None
    min_contrast_warning: float | None = None
    min_contrast_reject: float | None = None

    # Local parameter tagging policy
    recommended_min_pixels: int = 602112
    enable_orientation_for_non_native: bool = True
    force_both_unwarp_and_min_pixels_on_flagged: bool = False

    def to_api_quality_config(self) -> dict[str, Any] | None:
        mapping = {
            "maxPages": self.max_pages,
            "maxSamplePages": self.max_sample_pages,
            "renderDpi": self.render_dpi,
            "minDpiWarning": self.min_dpi_warning,
            "minDpiReject": self.min_dpi_reject,
            "minSharpnessWarning": self.min_sharpness_warning,
            "minSharpnessReject": self.min_sharpness_reject,
            "minContrastWarning": self.min_contrast_warning,
            "minContrastReject": self.min_contrast_reject,
        }
        cfg = {k: v for k, v in mapping.items() if v is not None}
        return cfg or None


@dataclass(slots=True)
class PipelineConfig:
    """Configuration for a quality pipeline execution."""

    base_url: str = "http://127.0.0.1:8000"
    api_key: str | None = None
    timeout: float = 300.0
    db_path: Path = Path("scan_state.db")
    output_dir: Path = Path("output")
    profiles_json_path: Path = Path("scan_profiles.json")
    force_recheck: bool = False
    inspection_mode: str = "full_page"  # "full_page" | "api_sample"
    workers: int = 8
    policy: QualityPolicy = field(default_factory=QualityPolicy)
