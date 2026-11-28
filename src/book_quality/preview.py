from __future__ import annotations

import json
from pathlib import Path

import pymupdf

from book_quality.store import QualityStore


def render_problem_pages(
    store: QualityStore,
    identifier: str,
    *,
    output_root: Path = Path("output/previews"),
    dpi: int = 150,
    max_pages: int = 6,
) -> list[Path]:
    """Render sampled problem pages of a book to PNG for visual human review."""
    detail = store.get_book_detail(identifier)
    if detail is None:
        raise ValueError(f"Book not found: {identifier}")

    book = detail["book"]
    pdf_path = Path(book["file_path"])
    if not pdf_path.exists():
        raise FileNotFoundError(f"Source PDF not found: {pdf_path}")

    # Prioritize severe (reject) pages first, then warn pages, then blank pages
    verdict_rank = {"reject": 0, "warn": 1, "blank": 2, "pass": 3}
    problem_pages: list[tuple[int, int, list[str]]] = []
    for pg in detail["sampledPages"]:
        iss = json.loads(pg["issues_json"] or "[]")
        if iss:
            rank = verdict_rank.get(pg.get("page_verdict") or "warn", 1)
            problem_pages.append((rank, int(pg["page_number"]), iss))

    problem_pages.sort(key=lambda x: (x[0], x[1]))
    chosen = [(p, iss) for _, p, iss in problem_pages[:max_pages]]
    if not chosen:
        chosen = [(int(pg["page_number"]), []) for pg in detail["sampledPages"][:3]]

    target_dir = output_root / f"book_{book['id']:03d}"
    target_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Path] = []
    with pymupdf.open(pdf_path) as doc:
        for page_num, iss in chosen:
            idx = page_num - 1
            if idx < 0 or idx >= len(doc):
                continue
            page = doc[idx]
            pix = page.get_pixmap(dpi=dpi)
            tag = "_".join(iss) if iss else "sample"
            out_path = target_dir / f"p{page_num:04d}_{tag}.png"
            pix.save(str(out_path))
            saved.append(out_path)

    return saved
