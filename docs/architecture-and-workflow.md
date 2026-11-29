# 联动架构、预暂存协议与并发调优

## 1. 与 `paddleocr-vl-deploy` 的接口协同

### `/health` 后端识别

`main.py` 默认 `--backend auto`，启动时对 `--base-url` 中每个节点请求 `GET /health`：

- 响应含 `vlm_backend`、`gpu_workers` 或 `pipeline_version`（[`paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 的 `deploy/server_pool.py` 网关）时，启用 `AutoDlOcrClient`，并汇总各节点 `gpu_workers` 作为 `--sub-workers 0` 的默认并发参考。
- 否则按旧版异步网关切换到 `PdOcrClient`。

完整健康检查与 `/layout-parsing` 协议定义见 [`paddleocr-vl-deploy/docs/API.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/API.md)。

### `POST /layout-parsing` 载荷策略

1. **批量提交（`files` + `fileType: 1`）**：每个分块按 `--batch-pages`（48GB 卡建议 `12–16`）打包多页提交，喂满后端 FastDeploy 连续批处理。
2. **插图零下行（`returnMarkdownImages: false`）**：默认 `--md-images local`，只取 Markdown 和 `prunedResult` 框坐标，再由本地从原 PDF 裁剪 RGB 彩图。不需要置信度与插图时可用 `--no-pruned-result` 关闭 `prunedResult`。
3. **分块级参数路由**：`db.py:build_chunk_ocr_payload()` 仅对包含低质页的分块下发 `minPixels` 等补救参数；`useDocUnwarping` / `useDocOrientationClassify` 仅在显式传 `--allow-doc-preprocessor` 时透传；`useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber` 始终关闭。
4. **两级重复幻觉重试**：未显式指定 `repetitionPenalty` 时先由服务端单页重试；若本地 `evaluate_chunk_markdown_quality()` 仍对分块判 `reject` 且含 `REPETITION_LOOP_DETECTED`，`main.py` 自动加 `repetitionPenalty=1.2, temperature=0.1` 重跑一次并择优保留。两个后端共用 `scan_core.quality_retry`：按 `(passed, score)` 严格择优，同分或重试失败保留首次有效结果（可用 `--no-auto-retry-repetition` 关闭）。

## 2. 多节点 `tar | ssh` 预暂存协议

本地上行带宽受限或同时跑多台 GPU 时，用 `preupload.py` 把渲染传输与推理拆开：

1. **`preupload.py`** 从 `scan_state.db` 读取待扫书籍（默认 `pending` / `failed`，加 `--include-scanning` 含 `scanning`）以及 `book_sampled_pages` 中 `effective_dpi < 120` 的页码。当前内容必须匹配可信的预检来源与策略指纹且无 input_changed；新来源、缺策略或已变更时等待预检，出队 claim 前重读书籍及页面快照。
2. 按累计页数最少的节点做贪心分配，每个节点受 `--max-staged-per-node` 限制以防占满数据盘。
3. 通过 `ProcessPoolExecutor` 渲染灰度 JPEG（普通页 `144 DPI / 长边 1500–1800 px`，低 DPI 页或带 `min_pixels` 标记的书提至 `180 DPI / 长边 1800–2200 px`），经 `tar` 管道写入远端：`ssh <host> "mkdir -p <remote_dir> && tar -xf - -C <remote_dir>"`。
4. 上传完成后原子写入 `output/_staged/book_<id:03d>.json`：

```json
{
  "schemaVersion": 2,
  "stageId": "0123456789abcdef0123456789abcdef",
  "sourceFingerprint": "<sha256-content>",
  "renderFingerprint": "<sha256-render-config>",
  "bookId": 12,
  "fileName": "example.pdf",
  "sshHost": "ocr-node-1",
  "endpoint": "http://127.0.0.1:8080",
  "remoteDir": "/root/autodl-tmp/scan_stage/b012/0123456789abcdef0123456789abcdef",
  "pageCount": 1,
  "uploadBytes": 42819,
  "renderDpi": 144,
  "jpegQuality": 75,
  "grayscale": true,
  "stagedAt": "2026-11-28T10:00:00",
  "dims": {"1": [1272, 1800]}
}
```

示例为一页书的 marker；真实 `dims` 必须完整覆盖 `1..pageCount` 且尺寸为正整数。除公共索引外，`output/_staged/stages/<stage_id>.json` 保留精确版本记录，用于校验与回收。

5. **`main.py`** 校验 schemaVersion、来源及渲染指纹、页数和尺寸后按 `endpoint` 做亲和调度，`files` 传版本目录的远端绝对路径。旧 v1 或不完整索引重新生成。还核对当前预检来源/策略可信性，并按各 chunk 实际 minPixels 对应的逐页加强规则匹配渲染指纹；只有匹配分块消费暂存，不匹配分块直传。暂存路径失效时释放本次请求配额，再本地渲染并直传。
6. **`StageStore`** 以 `uploading → ready → cleanup_pending → cleaned` 管理产物；上传失败记录 `failed` 与退避时间，watch 后续重新发现并生成新版本。上传租约和心跳防止重复上传，过期上传可重新认领；marker 已发布而 DB 尚未 ready 的窗口在启动校验时协调恢复。
7. 整书发布且 DB 完成提交后，按 `stage_id` 与来源指纹请求回收。`--pages` 保留暂存。清理核对版本 marker、SSH 节点与 `/root/autodl-tmp/` 下的精确目录，并检查远端 realpath；失败保留 `cleanup_pending`、错误和重试时间。删除公共索引时再次比较 stage_id，旧清理任务保留新版本索引。整书完成还回收同源暂存及本轮开始前的旧代次，每代使用自己的来源指纹；保护本轮开始后准备的新来源代次。startup/watch 在后台限频重试持久清理任务。

## 3. 运行模式

### 直连单本（不用 DB 与预暂存）

```bash
uv run python main.py ./source_books/demo.pdf \
  --base-url http://127.0.0.1:8080 \
  --batch-pages 8 \
  --chunk-workers 4
```

### 预检 + 多节点直连（上行带宽充足）

```bash
uv run book-quality run ./source_books --workers 8

uv run python main.py ./source_books \
  --base-url "http://127.0.0.1:8080,http://127.0.0.1:8081" \
  --db scan_state.db \
  --book-workers 4 --chunk-workers 3 --max-inflight 24 \
  --batch-pages 12 --retry-failed
```

### 全流水线并发（`book-quality` + `preupload.py` + `main.py --watch`）

三个终端共享同一个 `scan_state.db`（WAL 模式）：终端 1 持续预检入库，终端 2 持续渲染并预存到各节点 NVMe，终端 3 持续消费暂存队列并合并落盘。具体命令见 [`README.md`](../README.md)。

## 4. SSH 配置与并发配比

### `~/.ssh/config` 模板

```sshconfig
Host ocr-node-1
    HostName <node-1-host>
    Port <node-1-port>
    User root
    IdentityFile ~/.ssh/id_ed25519
    ServerAliveInterval 20
    ServerAliveCountMax 3
    Compression yes

Host ocr-node-2
    HostName <node-2-host>
    Port <node-2-port>
    User root
    IdentityFile ~/.ssh/id_ed25519
    ServerAliveInterval 20
    ServerAliveCountMax 3
    Compression yes
```

长时间批处理建议给 SSH 隧道包一层断开重连循环（间隔 3 秒重试）。

### 并发参数参考

对照 [`paddleocr-vl-deploy/docs/DEPLOYMENT.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/DEPLOYMENT.md) 的服务端默认配置（48GB 单卡 `OCR_WORKERS=6`，24GB 单卡 `OCR_WORKERS=2`）：

| GPU 规模 | 总 `OCR_WORKERS` | `--book-workers` | `--chunk-workers` | `--max-inflight` | `--batch-pages` | `--submit-stagger` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 × 24GB | 2 | 2 | 2 | 4–6 | 8 | 0 |
| 1 × 48GB | 6 | 3–4 | 3 | 12 | 12–16 | 0 |
| 2 × 48GB | 12 | 6 | 3 | 24 | 16 | 0 |
| 4 × 48GB | 24 | 8–12 | 3–4 | 48 | 16 | 0 |

每次 `/layout-parsing` HTTP attempt 先选择节点，再同时取得节点 semaphore 和全局 `--max-inflight` 配额，结束后在 `finally` 释放。普通直传和暂存路径使用同一入口；网络错误、换节点重试、退避与 fallback 都先释放旧配额。`stats.requests` 计实际 HTTP attempts，含失败和 fallback；分块带宽汇总保留成功批次口径。

调参原则：
- `--max-inflight` 设为总 `OCR_WORKERS` 的 2 倍，减少 GPU Worker 等请求的空窗；
- `--book-workers × --chunk-workers` 略大于或接近 `--max-inflight` 即可，设太高只会多占本地内存；
- 走 `--stage-dir` 预暂存时把 `--submit-stagger` 设为 `0`。

## 5. 运行、缓存与发布恢复

`src/scan_core/` 提供共享内部 Module：models、sqlite_db、fingerprints、run_store、staging、rendering 和 quality_retry；`book_quality` 与根脚本共同引用。NumPy 是本地质检的直接依赖。

1. 准备一次切分计划及实际生效 payload，再计算 SHA-256 来源指纹、规范 JSON 配置指纹与有序计划指纹。来源变化、实际配置变化或计划变化使不匹配缓存失效；仅运行并发参数变化不应改变结果身份。
2. DB 模式以 `RunStore.claim_book` 认领 `full` 或 `preview` 运行，心跳在 HTTP 推理期间续租。所有状态提交核对 run_id、owner_token、租约和输入变更标记。预检发现来源变化后标记 `input_changed`，旧扫描停止发布。
3. `runs/<run_id>/attempts/<owner_token>/` 隔离每个所有者的 IO。同一运行接管时，仅复制旧 attempt 内身份匹配且已完成的分块缓存；替换计划在短事务内删除计划外分块和逐页记录并重新统计。
4. `--pages` 同样认领书籍，输出到 `previews/<run_id>/attempts/<owner_token>/`，完成后释放认领，保留整书状态、根产物和暂存。`--force` 创建新运行；完成书籍仅在来源和实际配置一致时跳过。目录队列首次纳入 done 做比较，后续 watch 不反复 force done；跳过也恢复遗留发布日志并补做暂存清理。
5. 跨进程根目录 `.publish.lock` 覆盖日志恢复、根产物安装、DB 提交和发布收尾；`.publish.json` 记录 run 与 owner，attempt 内 `.publish-backup`、`.publish-prepared` 保存备份和待发布文件。来源在合并后和根产物安装后、DB 完成前各 hash 一次，变化则回滚。`RunStore.complete_book` 在一个 BEGIN IMMEDIATE 事务内更新完整 pages、books 和 scan_runs；提交成功后请求暂存回收。恢复依据 DB done 保留已提交产物，否则恢复备份。post-commit 清理、索引导出或发布收尾失败保留 done，后续补做。文件系统与 SQLite 之间采用可恢复协议，不构成共同原子事务。

分块 manifest 使用 `schemaVersion: 2`，保存 `runId`、`sourceFingerprint`、`configFingerprint`、`planFingerprint`，并为分块保存缓存指纹。旧缓存缺少身份字段时重新生成。

运行与暂存流程已实现并通过本地回归，涵盖 fake 后端与发布故障恢复。真实 GPU、SSH 上传和吞吐仍待环境联调，验证范围见 [实施记录](design-improvement-plan.md)。
