# AGENTS.md

本地批量 PDF OCR 客户端，配套 GPU 服务端仓库 [`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)（FastDeploy VLM + `server_pool.py` `/layout-parsing` 网关）。

## 环境与验证

- Python >= 3.12，使用 `uv sync` 安装；直接依赖包括 PyMuPDF、requests、NumPy。内部包 `book_quality` 与 `scan_core` 均从 `src/` 打包。
- Windows 下若 `uv run` 在受限环境报错，使用 `.venv\Scripts\python.exe`。
- 语法检查：`uv run python -m compileall -q main.py ocr_client.py preupload.py splitter.py db.py batch_quality.py src tests`。
- 回归测试：`uv run python -m unittest discover -s tests -v`。Windows 备用：`$env:PYTHONPATH='src;.'; .venv\Scripts\python.exe -m unittest discover -s tests -v`。
- CLI 冒烟：`python main.py --help`、`python preupload.py --help`、`python db.py --help`、`python -m book_quality --help`；使用上述环境运行。逻辑变更另做 `--dry-run`；真实 GPU、SSH 上传和整书中断恢复分别实测，记录实际覆盖范围。

## 核心约束

1. **PyMuPDF 共享锁**：多线程路径的所有 PyMuPDF 调用持有 `splitter.PYMUPDF_LOCK`，HTTP 在锁外。`preupload.py` 保留进程池渲染，防止 libmupdf 非线程安全导致 Windows `ntdll.dll 0xc0000028` 闪退。
2. **统一渲染规则**：有效 DPI 只在 `scan_core.rendering.compute_effective_dpi` 维护；普通页长边 `1500–1800 px`、加强页 `1800–2200 px`，DPI `12–6000`。整数 DPI 舍入可能造成像素边长小幅偏差。修改时同时验证直传、预上传与本地 RGB 裁图坐标。
3. **SQLite 与运行所有权**：连接使用 `scan_core.sqlite_db.connect`，统一 WAL、foreign_keys、busy_timeout、temp_store=MEMORY；`main.py` 写库保留 `_DB_WRITE_LOCK`。运行提交通过 `RunClaim` 校验 owner token 和有效租约。预检只更新自己的字段；活动扫描发现来源变化后标记 `input_changed`。
4. **缓存身份**：来源使用 SHA-256 内容指纹；配置使用实际生效参数；计划和分块分别校验指纹。旧产物 `legacy_unverified` 保留并提示 `--force` 重扫，记录当前 baseline 不代表旧产物已核实。
5. **统一 OCR 参数与重试**：强制关闭参数只定义在 `scan_core.models.FORCED_DISABLED_OPTIONS`；质量补救与结果择优使用 `scan_core.quality_retry`。AutoDL 默认屏蔽去弯曲和方向矫正，显式 `--allow-doc-preprocessor` 才透传。每次真实 HTTP attempt 同时获取全局与目标节点配额，释放后再重试或 fallback。
6. **暂存与发布**：暂存版本由 stage_id、来源及渲染指纹标识；远端清理先校验 `/root/autodl-tmp/` 前缀及精确版本目录。整书发布并完成 DB 提交后才请求回收；`--pages` 预览保留整书状态与暂存。根目录 `.publish.lock` 跨进程保护恢复及发布至 DB 提交和收尾，`.publish.json` 记录 owner。合并后及安装根产物后、完成 DB 前分别 hash 来源；`RunStore.complete_book` 同一事务提交 pages/book/run。post-commit 清理或导出失败保留 done。文件与数据库按可恢复步骤协调。
7. **暂存消费可信性**：预上传等待来源/策略指纹有效且无 input_changed 的预检，出队认领前重读快照；扫描按实际分块 minPixels 逐页加强规则核对 render fingerprint，不匹配分块走直传。回收匹配同源和本轮开始前旧代次，保护本轮后准备的新来源代次；startup/watch 后台限频重试清理。
8. **运行数据**：`source_books/`、`output/`、`scan_state.db*`、`scan_profiles.json` 和日志仅作本地运行数据，不纳入提交。

## 按需查阅

- 修改 HTTP 协议、暂存 marker、节点配额、运行目录或发布恢复：先读 [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)。
- 修改 CLI 行为：同步 [`docs/cli-reference.md`](docs/cli-reference.md)，保持参数帮助与文档一致。
- 修改质检、缓存指纹、schema、租约、重扫或告警：先读并同步 [`docs/quality-and-db.md`](docs/quality-and-db.md)。
- 核对本次实施范围和待验收项：读 [`docs/design-improvement-plan.md`](docs/design-improvement-plan.md)。
