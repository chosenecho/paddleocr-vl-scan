from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import requests


class QualityInspectorError(RuntimeError):
    """Raised when the pd-ocr quality service is unreachable or returns an error."""


class QualityInspectorClient:
    """Dedicated HTTP client for pd-ocr quality pre-check endpoints only."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        api_key: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        if api_key:
            self.session.headers["X-API-Key"] = api_key

    def health(self) -> dict[str, Any]:
        try:
            resp = self.session.get(f"{self.base_url}/health", timeout=15)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            raise QualityInspectorError(
                f"Failed to reach quality service at {self.base_url}/health: {exc}"
            ) from exc

    def inspect_pdf(
        self,
        pdf_path: Path,
        quality_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data: dict[str, str] = {}
        if quality_config:
            data["qualityConfig"] = json.dumps(quality_config, ensure_ascii=False)
        try:
            with pdf_path.open("rb") as f:
                resp = self.session.post(
                    f"{self.base_url}/api/v1/quality/pdf",
                    files={"file": (pdf_path.name, f, "application/pdf")},
                    data=data,
                    timeout=self.timeout,
                )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            raise QualityInspectorError(
                f"Quality check failed for {pdf_path.name}: {exc}"
            ) from exc
