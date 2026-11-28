# 质检体系、数据库说明与排障手册

本文档记录 `scan` 项目的质检规则、`scan_state.db` 核心表结构与日常排障操作。

---

## 一、四层质检闭环

### 1. 扫前 PDF 逐页预检（`book-quality`）
- 入口：`src/book_quality/`，默认 `--mode full` 本地多进程逐页检测。
- 检查项：文档类型（`native / scanned / hybrid`）、加密状态、空白页占比、文本层乱码率（`GARBLED_TEXT_LAYER`）、逐页有效 DPI（`effective_dpi`）、对比度（P98-P2）、拉普拉斯清晰度。
- 联动策略：
  - 整书被判 `reject` 时状态置为 `review_needed`，默认拦在队列外等待人工核验；
  - 含 `effective_dpi < 120` 的页面在 `preupload.py` 渲染时自动提权至 `180 DPI / 长边上限 2200 px`（普通页 `144 DPI / 1800 px`）；
  - `db.py:build_chunk_ocr_payload()` 仅对包含低质页的分块精准开启 `minPixels=602112` 等慢速补救参数，其余分块走高速通道；
  - 始终强制关闭 `useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber`。

### 2. 扫中服务端实时防护（`chosenecho/paddleocr-vl-deploy` Gateway v1.6）
配套服务端（[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)）内置在线兜底能力（可通过 `/health` 确认，完整规则见其 [`docs/API.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/API.md)）：
- `auto_retry_repetition`：检测到 VLM 重复循环时服务端自动调参重试；
- `auto_detect_low_text` + `auto_retry_low_text`（阈值 `30` 字符）：低文本产出页自动重试；
- `auto_close_code_blocks`：自动闭合未封闭的代码块。

### 3. 扫后分块 & 逐页评分（`ocr_client.py:evaluate_chunk_markdown_quality`）
每个分块完成后在本地生成 `quality_report.json`（满分 100 分，写入分块 ZIP 并回写 DB）：

| 问题码 (`issue_code`) | 触发条件 | 扣分 / 判定 |
| :--- | :--- | :--- |
| `EMPTY_OCR_PAGE` / `EXCESSIVE_EMPTY_OCR_PAGES` | `0 字且 0 图`；空页率 `≥ 20%` 告警、`≥ 50%` 拒收 | `warn` / `hard_reject` |
| `LOW_TEXT_YIELD` | 无图且 `< 15` 字符 | 告警扣分 |
| `GARBLED_OUTPUT` / `SEVERE_GARBLED_OUTPUT` | 替换符/私用区/控制字符占比 `≥ 3%` 告警、`≥ 15%` 拒收 | `-15` / `hard_reject` |
| `REPETITION_LOOP_DETECTED` | 连续重复 6–80 字符片段 `≥ 5` 次或重复行循环 | `< 50%` 页 `-20`（`warn`）；`≥ 50%` 页 `-40` + `hard_reject` |
| `BROKEN_MARKDOWN_SYNTAX` | 未闭合代码块、公式块或 HTML 表格标签 | `-8`（`warn`） |
| `LOW_LAYOUT_CONFIDENCE` / `VERY_LOW_LAYOUT_CONFIDENCE` | 基于 `prunedResult` 平均版面置信度：`< 0.60` 告警、`< 0.40` 拒收 | `-12` / `-35` + `hard_reject` |
| **综合分门槛** | `score < 60` 或触发 `hard_reject` → `reject`；有告警或 `< 80` → `warn`；否则 `pass` | — |

- 若分块判 `reject` 且包含 `REPETITION_LOOP_DETECTED`，`main.py` 自动追加 `repetitionPenalty=1.2, temperature=0.1` 重跑一次并择优保留。
- 合并阶段（`merge_chunk_results`）强校验每个分块 ZIP 的 `doc_*.md` 页数与切分计划严格一致，同时检测相邻块衔接处是否疑似句中断裂（`POSSIBLE_MID_SENTENCE_BREAK`）。

### 4. 落库台账与告警表（`db.py`）
- 逐页结果写入 `scan_pages`，与 `book_sampled_pages` 通过视图 `v_low_quality_pages` 关联；
- `book_quality_alerts` 集中存放高信号错误与告警（见下节）。

---

## 二、SQLite 数据库（`scan_state.db`）说明

启用 `WAL` 模式、`foreign_keys = ON`、`temp_store = MEMORY`、`busy_timeout = 30000`。

### 核心表一览

| 表名 | 用途 |
| :--- | :--- |
| `books` | 书籍主表：文件路径、页数、状态（`pending / scanning / done / failed / review_needed / skipped`）、预检分与 OCR 参数 |
| `book_precheck_issues` | 扫前预检问题明细（含 `is_page_limit_only` 标记） |
| `book_sampled_pages` | 扫前逐页全检明细（DPI、清晰度、对比度、空白页、`page_verdict`） |
| `scan_chunks` | 分块切分计划、状态、ZIP 路径及扫后分块质检结果（`ocr_verdict / ocr_score / ocr_issues_json`） |
| `scan_pages` | 扫后逐页 OCR 明细（字数、图数、空页、乱码率、重复标记、版面置信度、`page_md_path`） |
| `book_quality_alerts` | **精简告警表**：集中存放扫后 OCR `reject + warn`、扫前 `precheck reject` 与运行 `failed` 错误 |

### `book_quality_alerts` 字段（10 个业务列）

`book_id`, `file_name`, `stage`（`ocr / precheck / runtime`）, `verdict`（`reject / warn`）, `score`, `chunk_index`, `issue_code`, `affected_pages`（已换算为**全书绝对页码区间**）, `message`, `updated_at`。

### 常用维护命令与 SQL

```powershell
# 查看扫描进度汇总
.\.venv\Scripts\python.exe db.py summary

# 刷新精简告警表 book_quality_alerts（随时可跑，< 0.5s）
.\.venv\Scripts\python.exe db.py sync-alerts

# 导出完整低质页台账 (output/low_quality_pages_index.md / .json)
.\.venv\Scripts\python.exe db.py export-quality-index

# 手动调整单本书参数
.\.venv\Scripts\python.exe db.py set-override 13 --unwarp true --min-pixels 602112
```

```sql
-- 1. 按严重度查看所有 reject + warn 告警（按绝对页码定位）
SELECT book_id, file_name, stage, verdict, score, chunk_index, issue_code, affected_pages, message
FROM book_quality_alerts
ORDER BY CASE verdict WHEN 'reject' THEN 0 ELSE 1 END, COALESCE(score, 100) ASC, book_id;

-- 2. 按书汇总 OCR 告警数与最低分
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

---

## 三、关键工程保护与实战踩坑记录

1. **异常 `MediaBox` 尺寸防护（超小页模糊 & 超大页爆像素）**
   - 某些扫描版 PDF 页面点尺寸极小（例如 `41×62 pt`），固定 `144 DPI` 只会渲染出 `82×124 px` 导致整本 OCR 空白；另一些扫描书页面极大（例如 `2795×4074 pt`），固定最低 `72 DPI` 会渲染出上千万像素图片。
   - **当前实现**（`preupload.py` & `ocr_client.py` 的 `_compute_effective_dpi`）：
     - 长边下限 `min_long_edge = 1500 px`（高清页 `1800 px`），DPI 上限 `6000`；
     - 长边上限 `max_long_edge = 1800 px`（高清页 `2200 px`），DPI 下限放宽至 `12`；
     - 本地彩色插图裁剪（`_crop_local_figures`）对超小页同步按页面缩放比例拉齐 DPI，对超大页（`ref_dpi < 72`）按 `1.25 × ref_dpi` 封顶。

2. **PyMuPDF 线程安全保护（防 Windows `ntdll.dll 0xc0000028` 崩溃）**
   - `libmupdf` 的 C 层 `setjmp/longjmp` 异常栈不是线程安全的，高并发下多线程同时调用 `pymupdf.open()` / `get_pixmap()` 会导致进程直接闪退。
   - **当前实现**：
     - `preupload.py` 使用独立进程池 `ProcessPoolExecutor` 隔离渲染；
     - `splitter.py` 定义进程级共享重入锁 `PYMUPDF_LOCK`，包裹 `splitter.py` 与 `ocr_client.py` 中所有 `pymupdf` 打开、渲染、裁剪、`Pixmap` 释放与关闭操作（HTTP/GPU 请求在锁外并发）。

3. **SQLite 并发与临时文件**
   - `main.py` 使用 `_DB_WRITE_LOCK` 串行写库；所有连接（含 `preupload.py` 与只读查询脚本）统一设置 `PRAGMA temp_store = MEMORY;` 避免 Windows 临时目录权限触发 `unable to open database file`。

4. **重置并重扫单本书的步骤**
   若需彻底重扫某本书（以 `book_id = 6` 为例）：
   1. 删除旧输出目录 `output/books/006_...` 及旧暂存标记 `output/_staged/book_006.json`（及远端 `/root/autodl-tmp/scan_stage/b006`）；
   2. 在 `scan_state.db` 中清理该书记录并重置状态：
      ```sql
      DELETE FROM scan_pages WHERE book_id = 6;
      DELETE FROM scan_chunks WHERE book_id = 6;
      UPDATE books
      SET status = 'pending', output_dir = NULL, merged_md_path = NULL,
          total_chunks = 0, done_chunks = 0, failed_chunks = 0, last_error = NULL
      WHERE id = 6;
      ```
   3. 后台 `--watch` 进程会自动重新预上传并重扫，或手动执行 `main.py ... --book-ids 6 --force`。
