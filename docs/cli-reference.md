# 命令行参数参考

Windows 下若不通过 `uv run`，可将示例前缀替换为 `.venv\Scripts\python.exe`。

## 1. `main.py`

```bash
uv run python main.py <target> [options]
```

`target` 可为单个 `.pdf` 文件或目录。

### 连接与后端

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `-o, --output` | `./output/books/<id>_<书名>` | 输出目录 |
| `--backend {auto,pd-ocr,autodl}` | `auto` | `auto` 按 `/health` 识别；`autodl` 对接 `paddleocr-vl-deploy`；`pd-ocr` 对接旧版异步网关 |
| `--base-url` | `http://127.0.0.1:8080` | 服务地址；多节点用逗号分隔（如 `http://127.0.0.1:8080,http://127.0.0.1:8081`） |
| `--api-key` | `None` | `X-API-Key` 请求头（`pd-ocr` 后端） |

### 渲染、预暂存与插图（`autodl` 后端）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--batch-pages` | `6` | 单次 `/layout-parsing` 页数（48GB 卡建议 `12–16`） |
| `--upload-mode {jpeg,auto,pdf}` | `jpeg` | `jpeg`=压缩灰度 JPEG；`auto`=小 PDF 直传/大 PDF 转 JPEG；`pdf`=原 PDF 直传 |
| `--render-dpi` | `144` | 普通页渲染 DPI（低 DPI 预检分块自动提至 `180`） |
| `--max-long-edge` | `1800` | 渲染长边像素上限 |
| `--jpeg-quality` | `75` | JPEG 质量（`35–95`） |
| `--render-color` | `False` | 上传 RGB 彩色 JPEG（默认灰度） |
| `--md-images {local,server,none}` | `local` | `local`=本地从原 PDF 裁 RGB 彩图；`server`=服务端 Base64 回传；`none`=不保存 |
| `--stage-dir` | `output/_staged` | 预暂存索引目录；存在 `book_<id>.json` 时传远端路径 |
| `--no-pruned-result` | `False` | 关闭 `returnPrunedResult`（关闭后无版面置信度与本地裁图坐标） |
| `--allow-doc-preprocessor` | `False` | 允许透传 `useDocOrientationClassify` / `useDocUnwarping`（需服务端已启用） |

### 分块、并发与队列

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--max-pages` | `100` | 单块最大页数 |
| `--overlap` | `0` | 相邻块重叠页数 |
| `--pages` | `None` | 仅扫指定页码范围（1-based 闭区间，如 `26-30`） |
| `--book-workers` | `1` | 并行书籍数 |
| `--chunk-workers` | `4` | 单书并行分块数 |
| `--sub-workers` | `0` | 单块内小批次并发数（`0`=取所有健康节点 `gpu_workers` 总和） |
| `--max-inflight` | `None` | 全局跨书并发请求上限（建议总 `gpu_workers × 2`） |
| `--submit-stagger` | `0.5` | 相邻分块最小错峰秒数（预暂存模式可设 `0`） |
| `--poll-interval` | `3.0` | `pd-ocr` 异步轮询间隔秒数 |
| `--chunk-retries` | `3` | 单分块上游失败重试次数 |
| `--order-by` | `id` | 队列排序：`id` / `pages-asc` / `pages-desc` / `size-asc` / `name` |
| `--limit` | `None` | 最多扫描书籍数 |
| `--book-ids` | `None` | 仅扫指定 DB `book_id`（逗号分隔，如 `4,96,119`） |

### 状态库与控制开关

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--db` | `None` | SQLite 状态库路径（如 `scan_state.db`） |
| `--profile` | `None` | JSON 参数配置文件（如 `scan_profiles.json`） |
| `--extra-payload` | `None` | JSON 格式附加 `optionalPayload`（优先级高于 DB 与 profile） |
| `--retry-failed` | `False` | 批量模式同时重试 `status=failed` 的书 |
| `--force` | `False` | 忽略断点缓存和 DB `done` 状态重扫 |
| `--allow-reject` | `False` | 预检为 `reject` / `review_needed` 时仍强制扫描 |
| `--dry-run` | `False` | 只打印切分方案和每块参数，不发请求 |
| `--stop-on-error` | `False` | 单本失败即中止（默认继续下一本） |
| `--no-per-chunk-precision` | `False` | 禁用分块级补救，改用整书参数 |
| `--no-auto-retry-repetition` | `False` | 禁用本地重复幻觉自动调参重跑 |
| `--delete-chunks-after-merge` | `False` | 合并后删除 `chunks/*.pdf`（保留 `zips/pages/imgs/document.md`） |
| `--export-every` | `3` | 每完成几本书刷新一次低质页索引（结束必刷新） |
| `--watch` | `False` | 队列空后轮询 DB，接续新入库书籍 |

## 2. `preupload.py`

```bash
uv run python preupload.py <target> [options]
```

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `target` | — | 书籍目录 |
| `--db` | `scan_state.db` | SQLite 状态库路径 |
| `--nodes` | `autodl-ocr=http://127.0.0.1:8080,autodl-ocr-2=http://127.0.0.1:8081` | 逗号分隔的 `sshHost=http://127.0.0.1:PORT` 列表 |
| `--remote-root` | `/root/autodl-tmp/scan_stage` | 远端暂存根目录 |
| `--stage-dir` | `output/_staged` | 本地索引目录（与 `main.py --stage-dir` 一致） |
| `--render-dpi` | `144` | 普通页 DPI（低 DPI 页提至 `180`） |
| `--max-long-edge` | `1800` | 普通页长边上限（低 DPI 页提至 `2200`） |
| `--jpeg-quality` | `75` | JPEG 质量 |
| `--render-color` | `False` | 渲染彩色 JPEG（默认灰度） |
| `--render-workers` | `4` | PyMuPDF 进程池工作进程数 |
| `--max-staged-per-node` | `25` | 单节点未消费暂存书上限 |
| `--include-scanning` | `False` | 包含 `status=scanning` 的书 |
| `--watch` | `False` | 监听 DB 新增待扫书籍 |
| `--watch-poll-sec` | `15.0` | `--watch` 轮询间隔秒数 |
| `--watch-idle-sec` | `600.0` | `--watch` 无新书自动退出秒数 |

## 3. `book-quality`

调用方式：`uv run book-quality [--db scan_state.db] <subcommand>`（或 `python -m book_quality ...`）。

| 子命令 | 示例 | 说明 |
| :--- | :--- | :--- |
| `run` | `uv run book-quality run ./source_books --workers 8` | 本地多进程逐页全检（`--mode api` 可切旧版抽样接口），支持 `--force`、`--min-pixels`、`--force-both` |
| `status` | `uv run book-quality status [--json]` | 总体统计与判定分布 |
| `list` | `uv run book-quality list --verdict reject` | 按 `--flagged`、`--verdict`、`--issue`、`--unwarp`、`--min-pixels`、`--status` 筛选 |
| `show` | `uv run book-quality show <id\|关键字>` | 单书指标、生效参数与前 25 个问题页 |
| `pages` | `uv run book-quality pages <id> --only-problems --limit 0` | 单书逐页指标，可按 `--verdict` / `--issue` 过滤 |
| `preview` | `uv run book-quality preview <id> --dpi 150 --max-pages 6` | 问题页导出 PNG 到 `output/previews/` |
| `tag` | `uv run book-quality tag <id> --unwarp true --min-pixels 602112 --sync-reports` | 手动覆写单书补救参数或状态 |
| `report` | `uv run book-quality report` | 重新导出 Markdown 报告和 `scan_profiles.json` |
| `import-json` | `uv run book-quality import-json report.json` | 从旧版质检 JSON 导入 SQLite |

## 4. `db.py`

```bash
uv run python db.py [--db scan_state.db] <subcommand>
```

| 子命令 | 说明 |
| :--- | :--- |
| `summary` | 各状态书籍数、页数、分块进度与参数分布 |
| `list [--flagged]` | 列出全部或带特殊参数的书籍 |
| `sync-alerts` | 同步 `book_quality_alerts` 告警表 |
| `export-quality-index [--md ...] [--json ...]` | 导出 `output/low_quality_pages_index.{md,json}` |
| `backfill-pages` | 从已完成书籍的 `zips/` 回填 `scan_pages` |
| `set-override <book_id>` | 修改单书 `--unwarp`、`--min-pixels`、`--clear-min-pixels`、`--notes` |
| `import` | 从质检 JSON 与 `scan_profiles.json` 初始化导入 |

## 5. `batch_quality.py`（旧版 `pd-ocr` 兼容）

仅在对接旧版 `pd-ocr` 服务（`POST /api/v1/quality/pdf`）时使用，日常优先用 `book-quality run`：

```bash
uv run python batch_quality.py ./source_books \
  --base-url http://127.0.0.1:8000 \
  --out-json output/source_books_quality_report.json \
  --out-md output/source_books_quality_report.md
```
