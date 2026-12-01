# AGENTS.md — paddleocr-vl-scan

Python >= 3.12 (`uv sync`), PyMuPDF + NumPy + Requests. Package `book_quality` lives under `src/`.

## Key Invariants
1. **PyMuPDF thread safety**: Any multi-threaded access to `pymupdf` in `ocr_client.py` / `splitter.py` must hold `splitter.PYMUPDF_LOCK` (multi-process pools in `local_inspector.py` / `preupload.py` do not share memory).
2. **Unified render sizing**: Only edit `book_quality.config.compute_effective_dpi` (standard `1500–1800 px`, boosted `1800–2200 px`, `12–6000 DPI`). `preupload.py` and `ocr_client.py` must produce identical JPEG dimensions so local RGB figure cropping aligns.
3. **Single SQLite schema**: `book_quality.store.SCHEMA_SQL` and `connect()` own all tables/views and WAL pragmas. Incremental cache keys on `(file_size_bytes, file_mtime_ns, precheck_policy_hash)` rather than full-file SHA-256 hashing.
4. **Forced disabled options**: `book_quality.config.FORCED_DISABLED_OPTIONS` forces `useSealRecognition=False` and `useChartRecognition=False`.

## Verification
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
