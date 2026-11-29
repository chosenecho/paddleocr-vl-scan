"""Backend-independent, side-effect-free repetition retry policy."""
from __future__ import annotations

from typing import Any, Mapping

from scan_core.models import FORCED_DISABLED_OPTIONS


def should_retry_repetition(quality: Mapping[str, Any], enabled: bool = True) -> bool:
    """Retry rejected reports containing the repetition-loop issue, if enabled."""
    return bool(enabled and not quality.get("passed", True) and any(
        isinstance(issue, Mapping) and issue.get("code") == "REPETITION_LOOP_DETECTED"
        for issue in quality.get("issues") or []
    ))


def repetition_retry_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a fresh remedial payload; never mutate the first attempt's payload."""
    return {**(payload or {}), "repetitionPenalty": 1.2, "temperature": 0.1,
            **FORCED_DISABLED_OPTIONS}


def quality_rank(quality: Mapping[str, Any]) -> tuple[bool, int]:
    """Keep the established passed-first, integer-score ordering."""
    return bool(quality.get("passed")), int(quality.get("score") or 0)


def is_better_quality(new: Mapping[str, Any], old: Mapping[str, Any]) -> bool:
    """Ties retain the first valid result."""
    return quality_rank(new) > quality_rank(old)
