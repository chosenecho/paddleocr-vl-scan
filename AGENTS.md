# AGENTS.md

本地批量 PDF OCR 客户端，配套 GPU 服务端仓库 [`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)（FastDeploy VLM + `server_pool.py` `/layout-parsing` 网关）。

## 环境与验证

- Python >= 3.12，依赖管理使用 `uv`（仅 `pymupdf`、`requests`）。安装：`uv sync`。
- Windows 下若 `uv run` 在受限环境报错，直接用 `.venv\Scripts\python.exe`。
- 语法检查：`.venv\Scripts\python.exe -m py_compile main.py ocr_client.py preupload.py splitter.py db.py batch_quality.py` 及 `src/book_quality/*.py`。
- CLI 冒烟验证：`python main.py --help`、`python preupload.py --help`、`python db.py --help`、`python -m book_quality --help`。仓库当前无单元测试套件，改动逻辑后用 `--dry-run` 或小页码范围 `--pages 1-5` 验证。

## 核心约束与易踩坑

1. **PyMuPDF 非线程安全**：`libmupdf` 的 C 层 `setjmp/longjmp` 在多线程并发时会触发 Windows `ntdll.dll 0xc0000028` 闪退。
   - 凡在多线程路径（`splitter.py`、`ocr_client.py`、`main.py`）调用 `pymupdf`，必须持有 `splitter.py` 的共享重入锁 `PYMUPDF_LOCK`（HTTP 请求放在锁外）。
   - `preupload.py` 使用 `ProcessPoolExecutor` 进程隔离渲染，不要改回线程池。
2. **异常 `MediaBox` 缩放必须两端一致**：`_compute_effective_dpi` 同时存在于 `preupload.py` 和 `ocr_client.py`，约束长边 `1500–1800 px`（低 DPI 加强页 `1800–2200 px`）、DPI `12–6000`。修改缩放逻辑时两处同步改，并核对 `ocr_client.py` 的 `_crop_local_figures`。
3. **SQLite 并发约定**：`scan_state.db` 会被 `book-quality`、`preupload.py`、`main.py` 同时访问。
   - 所有连接开启 `WAL`、`busy_timeout` 与 `PRAGMA temp_store = MEMORY;`（避免 Windows 临时目录权限导致 `unable to open database file`）。
   - `main.py` 写库必须经 `_DB_WRITE_LOCK` 串行化。
4. **强制关闭的 OCR 参数**：`useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber` 在 `src/book_quality/config.py` (`FORCED_DISABLED_OPTIONS`) 与 `db.py` 中强制为 `False`。`useDocUnwarping` / `useDocOrientationClassify` 默认不向 `autodl` 后端透传，除非显式传 `--allow-doc-preprocessor`。
5. **远端暂存清理边界**：`main.py` 删除远端暂存目录前有 `/root/autodl-tmp/` 路径前缀检查，保留该保护。
6. **勿提交运行数据**：`source_books/`、`output/`、`scan_state.db*`、`scan_profiles.json`、日志文件均在 `.gitignore` 中，不要纳入版本控制。

## 按需查阅文档

- 修改与 `paddleocr-vl-deploy` 的 HTTP 载荷、`preupload.py` 索引格式（`output/_staged/book_<id>.json`）或多节点调度时，先读 [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)。
- 增删改命令行参数后，同步更新 [`docs/cli-reference.md`](docs/cli-reference.md)。
- 修改质检扣分规则、`scan_state.db` 表结构或告警导出逻辑时，先读并同步更新 [`docs/quality-and-db.md`](docs/quality-and-db.md)。
