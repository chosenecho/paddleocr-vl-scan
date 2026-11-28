# 质检规则、数据库与排障

## 1. 质检流程

### 扫前逐页预检（`book-quality`）

入口在 `src/book_quality/`，默认 `--mode full` 本地多进程逐页检查：文档类型（`native / scanned / hybrid`）、加密状态、空白页占比、文本层乱码（`GARBLED_TEXT_LAYER`）、有效 DPI（`effective_dpi`）、对比度（P98-P2）与拉普拉斯清晰度。

结果直接驱动扫描参数：
- 整书判 `reject` 时状态置为 `review_needed`，默认跳过，需人工核验或加 `--allow-reject`；
- `effective_dpi < 120` 的页面在 `preupload.py` 渲染时提至 `180 DPI / 长边 2200 px`（普通页 `144 DPI / 1800 px`）；
- `db.py:build_chunk_ocr_payload()` 只对含低质页的分块开启 `minPixels=602112` 等补救参数；
- `useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber` 始终关闭。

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

- 分块判 `reject` 且含 `REPETITION_LOOP_DETECTED` 时，`main.py` 自动以 `repetitionPenalty=1.2, temperature=0.1` 重跑并择优保留。
- 合并阶段（`merge_chunk_results`）校验每块 `doc_*.md` 页数与切分计划一致，并标记块边界疑似断句（`POSSIBLE_MID_SENTENCE_BREAK`）。

## 2. `scan_state.db` 表结构与常用查询

数据库启用 `WAL`、`foreign_keys = ON`、`temp_store = MEMORY`、`busy_timeout = 30000`。

| 表名 | 用途 |
| :--- | :--- |
| `books` | 书籍主表：路径、页数、状态（`pending / scanning / done / failed / review_needed / skipped`）、预检分与 OCR 参数 |
| `book_precheck_issues` | 扫前预检问题明细（含 `is_page_limit_only`） |
| `book_sampled_pages` | 扫前逐页指标（DPI、清晰度、对比度、空白页、`page_verdict`） |
| `scan_chunks` | 分块计划、状态、ZIP 路径与扫后分块评分（`ocr_verdict / ocr_score / ocr_issues_json`） |
| `scan_pages` | 扫后逐页明细（字数、图数、空页、乱码率、重复标记、版面置信度、`page_md_path`） |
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

`preupload.py` 与 `ocr_client.py` 的 `_compute_effective_dpi` 将长边像素约束在 `1500–1800 px`（低 DPI 加强页 `1800–2200 px`），DPI 允许范围 `12–6000`。本地裁图（`_crop_local_figures`）对超小页按比例拉齐 DPI，对超大页（`ref_dpi < 72`）按 `1.25 × ref_dpi` 封顶。

### PyMuPDF 并发保护

`libmupdf` 内部 `setjmp/longjmp` 异常栈非线程安全，多线程并发调用会导致进程直接崩溃（Windows 常见 `ntdll.dll 0xc0000028`）。因此 `preupload.py` 用 `ProcessPoolExecutor` 隔离渲染，`splitter.py` 与 `ocr_client.py` 所有 `pymupdf` 调用由进程级重入锁 `PYMUPDF_LOCK` 串行保护，网络请求在锁外并发。

### SQLite 并发与临时目录

`main.py` 经 `_DB_WRITE_LOCK` 串行写库；全部连接显式设置 `PRAGMA temp_store = MEMORY;`，避免 Windows 临时目录权限导致 `unable to open database file`。

### 重置并重扫单本书

以 `book_id = 6` 为例：

1. 删除 `output/books/006_*`、`output/_staged/book_006.json` 及远端 `/root/autodl-tmp/scan_stage/b006`。
2. 重置 DB 记录：

```sql
DELETE FROM scan_pages WHERE book_id = 6;
DELETE FROM scan_chunks WHERE book_id = 6;
UPDATE books
SET status = 'pending', output_dir = NULL, merged_md_path = NULL,
    total_chunks = 0, done_chunks = 0, failed_chunks = 0, last_error = NULL
WHERE id = 6;
```

3. 运行中的 `--watch` 会自动重新预传与扫描，或手动执行 `uv run python main.py ./source_books --db scan_state.db --book-ids 6 --force`。
