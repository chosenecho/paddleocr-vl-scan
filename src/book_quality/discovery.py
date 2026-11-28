from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf


@dataclass(slots=True)
class DiscoveredBook:
    index: int | None
    name: str
    path: Path
    extension: str
    size_bytes: int
    size_mb: float
    is_pdf: bool
    has_toc: bool = False
    toc_entries: int = 0
    toc_error: str | None = None
    skip_reason: str | None = None

    def to_toc_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tocEntries": self.toc_entries,
            "hasToc": self.has_toc,
        }
        if self.toc_error:
            out["tocError"] = self.toc_error
        return out


def inspect_toc(pdf_path: Path) -> tuple[bool, int, str | None]:
    """Read PDF outline/TOC metadata locally without rasterizing pages."""
    try:
        with pymupdf.open(pdf_path) as doc:
            toc = doc.get_toc(simple=True)
            return (len(toc) > 0, len(toc), None)
    except Exception as exc:
        return (False, 0, f"{type(exc).__name__}: {exc}")


def discover_books(target: Path) -> tuple[list[DiscoveredBook], list[DiscoveredBook]]:
    """Discover PDF and non-PDF files under a directory or single file path."""
    if not target.exists():
        raise FileNotFoundError(f"Target path does not exist: {target}")

    if target.is_file():
        all_files = [target]
    else:
        all_files = sorted(p for p in target.rglob("*") if p.is_file())

    pdfs: list[DiscoveredBook] = []
    skipped: list[DiscoveredBook] = []
    seen_names: set[str] = set()

    pdf_index = 0
    for p in all_files:
        if p.name in seen_names:
            continue
        seen_names.add(p.name)
        size_bytes = p.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)
        ext = p.suffix.lower()
        if ext == ".pdf":
            pdf_index += 1
            pdfs.append(
                DiscoveredBook(
                    index=pdf_index,
                    name=p.name,
                    path=p.resolve(),
                    extension=ext,
                    size_bytes=size_bytes,
                    size_mb=size_mb,
                    is_pdf=True,
                )
            )
        else:
            skipped.append(
                DiscoveredBook(
                    index=None,
                    name=p.name,
                    path=p.resolve(),
                    extension=ext,
                    size_bytes=size_bytes,
                    size_mb=size_mb,
                    is_pdf=False,
                    skip_reason="非 PDF 文件，pd-ocr 预检接口仅支持 PDF",
                )
            )

    return pdfs, skipped
