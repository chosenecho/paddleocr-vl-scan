# paddleocr-vl-scan

Local PDF quality pre-check, semantic chunking, JPEG pre-upload, and resumable client for AutoDL `paddleocr-vl-deploy` clusters.

## Layout
- `src/book_quality/` — offline full-page PDF inspector (`PyMuPDF` + `NumPy`), rule engine, SQLite state store (`scan_state.db`), Markdown/JSON reports, and `book-quality` CLI.
- `splitter.py` — TOC- and layout-aware PDF chunk planner (`plan_semantic_chunks`).
- `preupload.py` — parallel JPEG renderer + atomic `tar | ssh` uploader to AutoDL NVMe (`output/_staged/`).
- `ocr_client.py` — `AutoDlOcrClient` (`/layout-parsing` load balancer, local RGB figure cropping, quality evaluation, `merge_chunk_results`).
- `main.py` — batch orchestrator with manifest/SQLite resume, `--watch`, multi-node balancing, and `--pages` preview isolation.
- `db.py` — runtime SQLite helpers, `sync_book_scan_state`, `book_quality_alerts`, and low-quality page index export.

## Quick Start

```powershell
# 1. Sync environment
uv sync

# 2. Local full-page quality check & build scan_state.db
uv run book-quality run ./source_books --workers 8

# 3. Inspect flagged books or render preview PNGs
uv run book-quality status
uv run book-quality list --flagged
uv run book-quality preview 1

# 4. (Optional) Pre-render & stream JPEGs to AutoDL nodes
uv run python preupload.py ./source_books --db scan_state.db `
  --nodes "autodl-ocr=http://127.0.0.1:8080,autodl-ocr-2=http://127.0.0.1:8081" --watch

# 5. Scan books against AutoDL cluster
uv run python main.py ./source_books --db scan_state.db `
  --base-url "http://127.0.0.1:8080,http://127.0.0.1:8081" `
  --book-workers 4 --chunk-workers 4 --watch
```

## Notes
- Charts (`useChartRecognition`) and seals (`useSealRecognition`) are always forced off (`FORCED_DISABLED_OPTIONS`).
- Keep DPI/long-edge math consistent via `book_quality.config.compute_effective_dpi` (normal long edge `1500–1800 px`, enhanced `1800–2200 px`, clamped `12–6000 DPI`).
- Do not call PyMuPDF concurrently across threads without `splitter.PYMUPDF_LOCK`.

## Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
