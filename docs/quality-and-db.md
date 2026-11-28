# 质检规则、数据库与排障

## 1. 质检流程

### 扫前逐页预检（`book-quality`）

入口在 `src/book_quality/`，默认 `--mode full` 本地多进程逐页检查：文档类型（`native / scanned / hybrid`）、加密状态、空白页占比、文本层乱码（`GARBLED_TEXT_LAYER`）、有效 DPI（`effective_dpi`）、对比度（P98-P2）与拉普拉斯清晰度。

结果直接驱动扫描参数：
- 整书判 `reject` 时状态置为 `review_needed`，默认跳过，需人工核验或加 `--allow-reject`；
- `effective_dpi < 120` 的页面在 `preupload.py` 渲染时提至 `180 DPI / 长边 1800–2200 px`（普通页 `144 DPI / 1500–1800 px`）；
- `db.py:build_chunk_ocr_payload()` 只对含低质页的分块开启 `minPixels=602112` 等补救参数；
- `useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber` 始终关闭，定义统一在 `scan_core.models.FORCED_DISABLED_OPTIONS`。

### 扫中服务端护栏（`paddleocr-vl-deploy`）

服务端 [`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 内置单页重试与修复（规则见其 [`docs/API.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/API.md)）：
- `auto_retry_repetition`：VLM 重复循环时单页自动调参重跑；
- `auto_detect_low_text` + `auto_retry_low_text`（默认阈值 `30` 字符）：低文本产出页自动重试；
- `auto_close_code_blocks`：自动闭合页尾未封口代码块。

### 扫后分块与逐页评分（`ocr_client.py:evaluate_chunk_markdown_quality`）

每个分块完成后生成 `quality_report.json`（满分 100，随分块 ZIP 落盘并写库）：

| 问题码 (`issue_code`) | 触发条件 | 扣分 / 判定 |
| :--- | :--- | :--- |
| `EMPTY_OCR_PAGE` / `EXCESSIVE_EMPTY_OCR_PAGES` | `0 字且 0 图`；空页率 `≥ 20%` 告警、`≥ 50%` 拒收 | `warn` / `hard_reject` |
| `LOW_TEXT_YIELD` | 无图且 `< 15` 字符 | 告警扣分 |
| `GARBLED_OUTPUT` / `SEVERE_GARBLED_OUTPUT` | 替换符/私用区/控制字符占比 `≥ 3%` 告警、`≥ 15%` 拒收 | `-15` / `hard_reject` |
| `REPETITION_LOOP_DETECTED` | 连续重复 6–80 字符片段 `≥ 5` 次或重复行循环 | `< 50%` 页 `-20`（`warn`）；`≥ 50%` 页 `-40` + `hard_reject` |
| `BROKEN_MARKDOWN_SYNTAX` | 未闭合代码块、公式块或 HTML 表格标签 | `-8`（`warn`） |
| `LOW_LAYOUT_CONFIDENCE` / `VERY_LOW_LAYOUT_CONFIDENCE` | `prunedResult` 平均版面置信度：`< 0.60` 告警、`< 0.40` 拒收 | `-12` / `-35` + `hard_reject` |
| 综合判定 | `score < 60` 或触发 `hard_reject` → `reject`；有告警或 `< 80` → `warn`；否则 `pass` | — |

- 分块判 `reject` 且含 `REPETITION_LOOP_DETECTED` 时，`main.py` 对两个后端共用 `scan_core.quality_retry`，自动以 `repetitionPenalty=1.2, temperature=0.1` 最多补救一次；按 `(passed, score)` 严格择优，同分或补救失败保留首次有效结果。`--no-auto-retry-repetition` 同时控制两个后端。
- 合并阶段（`merge_chunk_results`）校验每块 `doc_*.md` 页数与切分计划一致，并标记块边界疑似断句（`POSSIBLE_MID_SENTENCE_BREAK`）。

## 2. `scan_state.db` 表结构与常用查询

全部业务连接通过 `scan_core.sqlite_db.connect` 启用 `WAL`、`foreign_keys = ON`、`temp_store = MEMORY`、`busy_timeout = 30000`；迁移使用事务及 `schema_migrations` 版本记录。

| 表名 | 用途 |
| :--- | :--- |
| `books` | 书籍路径、状态、预检与 OCR 参数；新增 source_fingerprint、precheck_policy_fingerprint、active_run_id、input_changed、output_provenance |
| `schema_migrations` | 已应用的 runtime schema 版本与时间 |
| `scan_runs` | run_id、book_id、full/preview、来源/配置/计划指纹、owner_token、lease_expires_at、状态与报告摘要 |
| `stage_artifacts` | stage_id、来源/渲染指纹、节点和版本目录、状态、上传租约、marker_path、last_error、retry_after |
| `book_precheck_issues` | 扫前预检问题明细（含 `is_page_limit_only`） |
| `book_sampled_pages` | 扫前逐页指标（DPI、清晰度、对比度、空白页、`page_verdict`） |
| `scan_chunks` | 当前整书运行的 run_id、cache_fingerprint、分块计划、状态、ZIP 路径与扫后分块评分（`ocr_verdict / ocr_score / ocr_issues_json`） |
| `scan_pages` | 当前整书运行的 run_id 与扫后逐页明细（字数、图数、空页、乱码率、重复标记、版面置信度、`page_md_path`） |
| `book_quality_alerts` | 精简告警表，汇总扫后 OCR `reject/warn`、扫前 `reject` 与运行 `failed` |

`book_quality_alerts` 业务列：`book_id`, `file_name`, `stage` (`ocr / precheck / runtime`), `verdict` (`reject / warn`), `score`, `chunk_index`, `issue_code`, `affected_pages`（全书绝对页码区间）, `message`, `updated_at`。

### 常用维护命令

```bash
uv run python db.py summary                                        # 扫描进度汇总
uv run python db.py sync-alerts                                    # 刷新 book_quality_alerts
uv run python db.py export-quality-index                           # 导出低质页索引 (MD + JSON)
uv run python db.py set-override 13 --unwarp true --min-pixels 602112
```

### 常用 SQL

```sql
-- 按严重度查看全部告警（含绝对页码）
SELECT book_id, file_name, stage, verdict, score, chunk_index, issue_code, affected_pages, message
FROM book_quality_alerts
ORDER BY CASE verdict WHEN 'reject' THEN 0 ELSE 1 END, COALESCE(score, 100) ASC, book_id;

-- 按书汇总 OCR 告警数与最低分
SELECT a.book_id, a.file_name, b.status,
       MIN(a.score) AS min_score,
       COUNT(*) AS alert_cnt,
       GROUP_CONCAT(DISTINCT a.issue_code) AS codes
FROM book_quality_alerts a
JOIN books b ON b.id = a.book_id
WHERE a.stage = 'ocr'
GROUP BY a.book_id
ORDER BY min_score ASC, alert_cnt DESC;
```

## 3. 工程约束与排障

### 异常 `MediaBox` 尺寸

部分扫描 PDF 页面点尺寸极小（如 `41×62 pt`，固定 144 DPI 只有 `82×124 px` 导致全页空白）或极大（如 `2795×4074 pt`，72 DPI 也会渲染出上千万像素）。

`preupload.py` 与 `ocr_client.py` 共用 `scan_core.rendering.compute_effective_dpi`，它 将长边像素约束在 `1500–1800 px`（低 DPI 加强页 `1800–2200 px`），DPI 允许范围 `12–6000`；整数 DPI 舍入可能使实际像素边长小幅超出目标区间。本地裁图（`_crop_local_figures`）对超小页按比例拉齐 DPI，对超大页（`ref_dpi < 72`）按 `1.25 × ref_dpi` 封顶。

### PyMuPDF 并发保护

`libmupdf` 内部 `setjmp/longjmp` 异常栈非线程安全，多线程并发调用会导致进程直接崩溃（Windows 常见 `ntdll.dll 0xc0000028`）。因此 `preupload.py` 用 `ProcessPoolExecutor` 隔离渲染，`splitter.py` 与 `ocr_client.py` 所有 `pymupdf` 调用由进程级重入锁 `PYMUPDF_LOCK` 串行保护，网络请求在锁外并发。

### SQLite 并发与临时目录

`main.py` 经 `_DB_WRITE_LOCK` 串行写库；全部连接显式设置 `PRAGMA temp_store = MEMORY;`，避免 Windows 临时目录权限导致 `unable to open database file`。

### 缓存与活动预检

来源指纹是文件内容 SHA-256；同名、同大小甚至恢复 mtime 的替换也重新读取内容。预检缓存同时核对来源与策略指纹（阈值、参数、规则版本）；旧记录缺少指纹时重新检测。活动扫描期间预检保留扫描状态与运行字段，发现来源变化设置 `input_changed`；扫描在 merge 后和安装根产物后、完成 DB 前分别 hash 核对来源；变化时撤回未提交发布。预上传等待来源/策略可信且无 input_changed 的预检，出队 claim 前重读快照；扫描只消费实际逐页加强策略与渲染指纹匹配的 chunk，其余直传。

`scan_chunks`、`scan_pages` 保存当前整书运行，`scan_runs` 保存运行摘要；历史分块 ZIP 和报告保留在运行目录。恢复时先核对计划与缓存指纹，所有者丢失租约后停止提交。preview 也认领书籍，但保留整书记录和完成状态。

整书完成由 `RunStore.complete_book` 在同一 BEGIN IMMEDIATE 事务替换完整逐页记录并更新 books/scan_runs。跨进程 `.publish.lock` 覆盖 `.publish.json` 恢复、安装、提交及收尾，日志包含 owner；post-commit 清理、导出或收尾故障保留 done。目录首次队列包含 done 用于来源/实际配置比较，后续 watch 不反复 force done；done 跳过仍恢复日志并补清理。

### 首次迁移与回退

1. 停止预检、预上传和扫描写入进程，使用 SQLite backup 生成一致备份，同时备份本地暂存索引和既有输出。
2. 在备份副本运行迁移和本地回归。迁移新增三张 runtime 表及业务字段，旧 `scanning` 且无运行归属的记录转为 `pending`；迁移不触发远端删除。
3. 旧 `done` 保留产物与完成状态，`output_provenance` 标为 `legacy_unverified`。首次记录当前来源 baseline 用于识别后续变化，并不证明历史产物对应当前来源。用 `--force` 重扫成功后标为 `verified`。
4. 从小书试跑，再验证真实 GPU、SSH 暂存和整书中断恢复，最后扩大批量队列。回退同时恢复旧代码和相应数据库、索引快照，保留新运行目录供核对。

### 重扫单本书

保留已有输出，使用现有参数创建新运行：

```bash
uv run python main.py ./source_books --db scan_state.db --book-ids 6 --force
```

活动租约仍然约束竞争；`--force` 不抢占有效所有者。局部复核可加 `--pages 1-5`，预览保留整书产物和暂存。重扫不需要手工删除运行表或版本目录；暂存按状态、指纹、租约与 marker 校验，由 watch 重新发现上传任务。清理失败保存在 `stage_artifacts`，startup/watch 后台限频按 `retry_after` 重试。完成后回收同源暂存及本轮开始前的旧代次，每代使用自己的来源指纹；保护本轮开始后准备的新来源代次。

### 本地回归与远端验收

```bash
uv run python -m unittest discover -s tests -v
```

测试使用临时 SQLite、fake/mock HTTP 和真实小 PDF，覆盖内容指纹、租约、计划替换、暂存状态、渲染裁图、质量策略及请求配额。本地发布中断和事务故障恢复已纳入回归；真实远端推理、SSH 上传和吞吐需环境联调，进度见 [实施记录](design-improvement-plan.md)。
