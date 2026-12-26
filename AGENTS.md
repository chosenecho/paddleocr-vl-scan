# AGENTS.md — paddleocr-vl-scan

Python >= 3.12 (`uv sync`), PyMuPDF + NumPy + Requests. Package `book_quality` lives under `src/`.

## Key Invariants
1. **PyMuPDF thread safety**: Keep threaded PDF access under web_tasks.PYMUPDF_LOCK. Local preflight runs in separate processes.
2. **Unified render sizing**: Keep book_quality.config.compute_effective_dpi as the single source for preflight sizing.
3. **Single SQLite schema**: `book_quality.store.SCHEMA_SQL` and `connect()` own all tables/views and WAL pragmas. Incremental cache keys on `(file_size_bytes, file_mtime_ns, precheck_policy_hash)` rather than full-file SHA-256 hashing.
4. **Forced disabled options**: `book_quality.config.FORCED_DISABLED_OPTIONS` forces `useSealRecognition=False` and `useChartRecognition=False`.

## Verification
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
