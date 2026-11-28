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
4. **两级重复幻觉重试**：未显式指定 `repetitionPenalty` 时先由服务端单页重试；若本地 `evaluate_chunk_markdown_quality()` 仍对分块判 `reject` 且含 `REPETITION_LOOP_DETECTED`，`main.py` 自动加 `repetitionPenalty=1.2, temperature=0.1` 重跑一次并择优保留（可用 `--no-auto-retry-repetition` 关闭）。

## 2. 多节点 `tar | ssh` 预暂存协议

本地上行带宽受限或同时跑多台 GPU 时，用 `preupload.py` 把渲染传输与推理拆开：

1. **`preupload.py`** 从 `scan_state.db` 读取待扫书籍（默认 `pending` / `failed`，加 `--include-scanning` 含 `scanning`）以及 `book_sampled_pages` 中 `effective_dpi < 120` 的页码。
2. 按累计页数最少的节点做贪心分配，每个节点受 `--max-staged-per-node` 限制以防占满数据盘。
3. 通过 `ProcessPoolExecutor` 渲染灰度 JPEG（普通页 `144 DPI / 长边 1500–1800 px`，低 DPI 页或带 `min_pixels` 标记的书提至 `180 DPI / 长边 1800–2200 px`），经 `tar` 管道写入远端：`ssh <host> "mkdir -p <remote_dir> && tar -xf - -C <remote_dir>"`。
4. 上传完成后原子写入 `output/_staged/book_<id>.json`：

```json
{
  "bookId": 12,
  "fileName": "example.pdf",
  "sshHost": "ocr-node-1",
  "endpoint": "http://127.0.0.1:8080",
  "remoteDir": "/root/autodl-tmp/scan_stage/b012",
  "pageCount": 320,
  "uploadBytes": 42819400,
  "renderDpi": 144,
  "jpegQuality": 75,
  "grayscale": true,
  "stagedAt": "2026-11-28T10:00:00",
  "dims": {"1": [1272, 1800]}
}
```

5. **`main.py`** 启用 `--stage-dir` 后，按 `endpoint` 做节点亲和调度，`files` 直接传远端绝对路径（单次 HTTP 请求约 4–6 KB）。整书合并落盘后，自动删除本地索引并异步清理远端暂存目录（仅允许删除 `/root/autodl-tmp/` 下的路径）。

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

调参原则：
- `--max-inflight` 设为总 `OCR_WORKERS` 的 2 倍，减少 GPU Worker 等请求的空窗；
- `--book-workers × --chunk-workers` 略大于或接近 `--max-inflight` 即可，设太高只会多占本地内存；
- 走 `--stage-dir` 预暂存时把 `--submit-stagger` 设为 `0`。
