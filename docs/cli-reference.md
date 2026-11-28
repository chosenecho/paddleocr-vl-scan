# 命令行参数参考手册

本文档列出本仓库全部命令行工具的子命令、参数与默认值。以下示例均使用 `uv run`（Windows 下若需直接调用虚拟环境，可替换为 `.venv\Scripts\python.exe`）。

---

## 1. `main.py` — 批量 OCR 扫描主程序

```bash
uv run python main.py <target> [options]
```

`target` 可以是单个 `.pdf` 文件路径，也可以是包含多个 `.pdf` 的目录（支持递归扫描或结合 `--db` 按状态筛选）。

### 连接与后端参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `-o, --output` | `./output/books/<id>_<书名>` | 指定输出目录 |
| `--backend {auto,pd-ocr,autodl}` | `auto` | `auto` 按 `/health` 自动识别；`autodl` 对接 `paddleocr-vl-deploy` 同步 `/layout-parsing` 网关；`pd-ocr` 对接旧版异步网关 |
| `--base-url` | `http://127.0.0.1:8080` | OCR 服务地址；支持逗号分隔多节点负载均衡（如 `http://127.0.0.1:8080,http://127.0.0.1:8081`） |
| `--api-key` | `None` | 可选 `X-API-Key` 请求头（`pd-ocr` 后端使用） |

### 图像渲染、预暂存与插图参数（`autodl` 后端）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--batch-pages` | `6` | 单次 `/layout-parsing` 批量提交页数（48GB GPU 推荐 `12–16`） |
| `--upload-mode {jpeg,auto,pdf}` | `jpeg` | `jpeg`=本地渲染压缩灰度 JPEG；`auto`=小 PDF 直传/大 PDF 转 JPEG；`pdf`=原始 PDF 直传 |
| `--render-dpi` | `144` | 普通页渲染 DPI（含低 DPI 预检问题的分块自动提升至 `180`） |
| `--max-long-edge` | `1800` | 渲染长边像素上限（自动兜底超大 `MediaBox`） |
| `--jpeg-quality` | `75` | JPEG 压缩质量（`35–95`） |
| `--render-color` | `False` | 上传 RGB 彩色 JPEG（默认灰度以节省带宽） |
| `--md-images {local,server,none}` | `local` | 插图提取方式：`local`=零下行流量本地从源 PDF 彩色裁图；`server`=服务端 Base64 回传；`none`=不保存插图 |
| `--stage-dir` | `output/_staged` | 预上传索引目录；存在 `book_<id>.json` 时直接发送远端路径实现零 HTTP 上传 |
| `--no-pruned-result` | `False` | 关闭 `returnPrunedResult`（开启时用于计算逐页版面置信度与本地裁图坐标） |
| `--allow-doc-preprocessor` | `False` | 允许透传 `useDocOrientationClassify` / `useDocUnwarping`（需服务端已启用对应预处理模型） |

### 分块、并发与调度参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--max-pages` | `100` | 语义切分单块最大页数 |
| `--overlap` | `0` | 相邻分块重叠页数 |
| `--pages` | `None` | 仅扫描指定页码范围（1-based 闭区间，例如 `26-30`） |
| `--book-workers` | `1` | 同时并行处理的书籍数（双卡推荐 `6`） |
| `--chunk-workers` | `4` | 单本书内部并发处理的分块数 |
| `--sub-workers` | `0` | 单块内小批次并发数（`0`=自动匹配全部健康节点的 `gpu_workers` 总和） |
| `--max-inflight` | `None` | 全局跨书并发请求上限（推荐设为总 `gpu_workers × 2`） |
| `--submit-stagger` | `0.5` | 相邻分块提交最小错峰间隔秒数（预暂存模式可设为 `0`） |
| `--poll-interval` | `3.0` | `pd-ocr` 异步后端轮询间隔秒数 |
| `--chunk-retries` | `3` | 单分块上游失败自动重试次数 |
| `--order-by` | `id` | 批量队列排序方式：`id` / `pages-asc` / `pages-desc` / `size-asc` / `name` |
| `--limit` | `None` | 本次最多扫描书籍数量 |
| `--book-ids` | `None` | 仅扫描指定 DB `book_id`（逗号分隔，例如 `4,96,119`） |

### 状态库、质量策略与控制开关

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--db` | `None` | SQLite 状态库路径（如 `scan_state.db`），自动复用预检结果并实时回写状态 |
| `--profile` | `None` | 可选 JSON 参数配置文件（如 `scan_profiles.json`） |
| `--extra-payload` | `None` | 附加 JSON 形式的 `optionalPayload`（优先级高于 DB 与 profile） |
| `--retry-failed` | `False` | 批量模式下同时重试 DB 中 `status=failed` 的书籍 |
| `--force` | `False` | 忽略本地断点缓存和 DB `done` 状态，强制重扫 |
| `--allow-reject` | `False` | 预检为 `reject / review_needed` 时仍强制扫描 |
| `--dry-run` | `False` | 仅打印切分方案与每块参数，不发起 OCR 请求 |
| `--stop-on-error` | `False` | 批量模式下单本失败立即中止（默认继续下一本） |
| `--no-per-chunk-precision` | `False` | 禁用按分块精准补救，退回整书级参数 |
| `--no-auto-retry-repetition` | `False` | 禁用本地重复幻觉自动调参重试 |
| `--delete-chunks-after-merge` | `False` | 合并完成后删除临时 `chunks/*.pdf`（保留 `zips/pages/imgs/document.md`） |
| `--export-every` | `3` | 每完成多少本书刷新一次问题页索引（结束必刷新） |
| `--watch` | `False` | 队列跑空后继续轮询 DB，自动接续新通过预检入库的书籍 |

---

## 2. `preupload.py` — 多节点 `tar | ssh` 预渲染暂存工具

```bash
uv run python preupload.py <target> [options]
```

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `target` | — | 书籍目录路径 |
| `--db` | `scan_state.db` | SQLite 状态库路径（读取待扫书籍与低 DPI 提权页） |
| `--nodes` | `autodl-ocr=http://127.0.0.1:8080,...` | 逗号分隔的 `sshHost=http://127.0.0.1:PORT` 节点映射列表 |
| `--remote-root` | `/root/autodl-tmp/scan_stage` | 远端暂存根目录 |
| `--stage-dir` | `output/_staged` | 本地暂存索引目录（与 `main.py --stage-dir` 一致） |
| `--render-dpi` | `144` | 普通页渲染 DPI（低 DPI 页自动提升至 `180`） |
| `--max-long-edge` | `1800` | 普通页长边像素上限（低 DPI 页自动提升至 `2200`） |
| `--jpeg-quality` | `75` | JPEG 压缩质量 |
| `--render-color` | `False` | 渲染彩色 JPEG（默认灰度） |
| `--render-workers` | `4` | 每个节点上传通道内部的 PyMuPDF 渲染进程数 |
| `--max-staged-per-node` | `25` | 单节点最大未消费暂存书数（防止占满远端磁盘） |
| `--include-scanning` | `False` | 也将 `status=scanning` 的书籍纳入预上传队列 |
| `--watch` | `False` | 持续监听 DB 新增的待扫书籍 |
| `--watch-poll-sec` | `15.0` | `--watch` 轮询间隔秒数 |
| `--watch-idle-sec` | `600.0` | `--watch` 连续无新书自动退出等待秒数 |

---

## 3. `book-quality` — 扫前 PDF 逐页预检流水线

可通过 `uv run book-quality ...` 或 `uv run python -m book_quality ...` 调用，全局参数 `--db` 默认 `scan_state.db`。

| 子命令 | 常用示例 | 说明 |
| :--- | :--- | :--- |
| `run` | `uv run book-quality run ./source_books --workers 8` | 发现并逐页本地全检 PDF（`--mode full` 默认本地全检，`--mode api` 调旧版 `pd-ocr` 抽样接口），支持 `--force`、`--min-pixels`、`--force-both` |
| `status` | `uv run book-quality status [--json]` | 查看总体检测统计、判定分布与文档类型汇总 |
| `list` | `uv run book-quality list --verdict reject` | 按 `--flagged`、`--verdict`、`--issue`、`--unwarp`、`--min-pixels`、`--status` 筛选书籍 |
| `show` | `uv run book-quality show <id\|关键字>` | 查看单本书预检结论、关键指标、生效参数与前 25 个问题页明细 |
| `pages` | `uv run book-quality pages <id> --only-problems --limit 0` | 查看单本书逐页指标，可按 `--verdict` / `--issue` 过滤 |
| `preview` | `uv run book-quality preview <id> --dpi 150 --max-pages 6` | 将问题页渲染为 PNG 输出至 `output/previews/` 便于人工抽查 |
| `tag` | `uv run book-quality tag <id> --unwarp true --min-pixels 602112 --sync-reports` | 手动覆写单书补救参数或状态（`pending/skipped/done/review_needed` 等） |
| `report` | `uv run book-quality report` | 从 SQLite 重新导出 Markdown 报告与 `scan_profiles.json` |
| `import-json` | `uv run book-quality import-json report.json` | 从已有质检 JSON 报告导入 SQLite |

---

## 4. `db.py` — 状态库维护与质量台账导出

```bash
uv run python db.py [--db scan_state.db] <subcommand>
```

| 子命令 | 说明 |
| :--- | :--- |
| `summary` | 查看各状态书籍数、页数、分块进度与补救参数分布 |
| `list [--flagged]` | 列出全部或已标记特殊参数的书籍 |
| `sync-alerts` | 重建/同步 `book_quality_alerts` 精简告警表（汇总扫后 OCR `reject/warn`、扫前 `reject` 与运行 `failed`） |
| `export-quality-index [--md ...] [--json ...]` | 导出 `output/low_quality_pages_index.{md,json}` 完整低质页与单页产物定位台账 |
| `backfill-pages` | 从已完成书籍的 `zips/` 回填逐页 OCR 质检指标与路径到 `scan_pages` 表 |
| `set-override <book_id>` | 手动覆写单书的 `--unwarp`、`--min-pixels`、`--clear-min-pixels`、`--notes` |
| `import` | 从旧版质检 JSON 与 `scan_profiles.json` 初始化导入数据库 |

---

## 5. `batch_quality.py` — 旧版 `pd-ocr` 接口批量质检（兼容工具）

仅在对接旧版 `pd-ocr` HTTP 服务（`POST /api/v1/quality/pdf`）时使用；日常推荐直接使用本地多进程、零网络依赖的 `book-quality run`：

```bash
uv run python batch_quality.py ./source_books \
  --base-url http://127.0.0.1:8000 \
  --out-json output/source_books_quality_report.json \
  --out-md output/source_books_quality_report.md
```
