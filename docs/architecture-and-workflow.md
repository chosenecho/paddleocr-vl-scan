# 联动架构、预暂存协议与并发调优指南

本文档说明 `paddleocr-vl-scan` 如何与推理服务端 **[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)** 协同工作，包括接口自动探测、参数路由、多节点 `tar | ssh` 预暂存协议与吞吐调优建议。

---

## 1. 与 `paddleocr-vl-deploy` 的接口契约

### 1.1 `/health` 自动识别与能力探测

`main.py` 启动时默认使用 `--backend auto`，并依次对 `--base-url` 中的每个节点调用 `GET /health`：

- 当响应包含 `vlm_backend`、`gpu_workers` 或 `pipeline_version`（即 `paddleocr-vl-deploy` 的 `deploy/server_pool.py` 网关）时，自动启用 `AutoDlOcrClient`，并读取各节点声明的 `gpu_workers` 总和作为 `--sub-workers 0` 的默认并发参考值。
- 当响应为旧版异步网关（`pd-ocr`）格式时，自动切换为 `PdOcrClient` 异步轮询模式。

服务端健康响应示例（完整定义见 [`paddleocr-vl-deploy/docs/API.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/API.md)）：

```json
{
  "status": "ok",
  "pipeline_version": "v1.6",
  "vlm_backend": "fastdeploy-server",
  "vlm_ok": true,
  "gpu_workers": 6,
  "features": {
    "sampling_params_exposed": [
      "repetitionPenalty", "temperature", "topP",
      "maxNewTokens", "minPixels", "maxPixels", "vlmExtraArgs"
    ],
    "auto_retry_repetition": true,
    "auto_detect_low_text": true,
    "auto_retry_low_text": true,
    "low_text_threshold": 30,
    "auto_close_code_blocks": true
  }
}
```

### 1.2 `POST /layout-parsing` 载荷与参数联动

客户端在调用 `paddleocr-vl-deploy` 的 `/layout-parsing` 时，围绕**吞吐**与**精度**做了四项关键协同：

1. **批量页打包（`files` + `fileType: 1`）**：每个分块内部按 `--batch-pages`（多节点满载推荐 `16`，单次请求 16 页 JPEG）批量提交，让单个 GPU Worker 内部并行送入 FastDeploy `max-num-seqs=256` 连续批处理。
2. **零插图下行（`returnMarkdownImages: false`）**：默认 `--md-images local`，关闭服务端 Base64 插图回传，仅拉回轻量化 Markdown 与 `prunedResult` 版面框坐标（可通过 `--no-pruned-result` 进一步关闭），再由客户端在本地从原 PDF 裁剪高清 RGB 彩色插图。
3. **按分块精准下发补救参数**：
   - `db.py:build_chunk_ocr_payload()` 根据 `book_sampled_pages` 中的逐页预检结果，**仅对包含低 DPI 或形变问题的分块**开启 `minPixels` / `useDocUnwarping`（`useDocUnwarping` 需在服务端启用且客户端传 `--allow-doc-preprocessor`），其余干净分块走高速默认参数；
   - 始终强制关闭 `useChartRecognition`、`prettifyMarkdown`、`showFormulaNumber` 以避免冗余开销与格式漂移。
4. **双层重复幻觉兜底**：
   - 第一层：未显式传 `repetitionPenalty` 时，由 `paddleocr-vl-deploy` 网关自动触发单页级重复检测与重试；
   - 第二层：若合并前的分块仍被本地 `evaluate_chunk_markdown_quality()` 判为 `reject` 且包含 `REPETITION_LOOP_DETECTED`，`main.py` 自动追加 `repetitionPenalty=1.2, temperature=0.1` 重跑该分块并择优保留（可用 `--no-auto-retry-repetition` 关闭）。

---

## 2. 多节点 `tar | ssh` 预暂存协议（零 HTTP 上传）

当本地上行带宽有限或同时驱动多台云端 GPU 时，直接通过 HTTP Base64 上传页面图像容易成为吞吐瓶颈。`preupload.py` 与 `main.py --stage-dir` 通过本地索引文件解耦渲染传输与 GPU 推理：

### 工作流程

1. **`preupload.py` 侧**：
   - 从 `scan_state.db` 读取待扫书籍（默认 `pending / failed`，加 `--include-scanning` 包含 `scanning`）及 `book_sampled_pages` 中 `effective_dpi < 120` 的低 DPI 页码集合；
   - 按累计页数最少的节点做贪心均衡分配，并为每台节点维护独立上传通道与未消费水位上限（`--max-staged-per-node`），防止撑爆远端数据盘；
   - 使用多进程 `ProcessPoolExecutor` 渲染每页为压缩灰度 JPEG（普通页 `144 DPI / 长边 1500–1800 px`，低 DPI 提权页 `180 DPI / 长边 1800–2200 px`），通过二进制 `tar` 管道直写 `ssh <host> "mkdir -p <remote_dir> && tar -xf - -C <remote_dir>"`；
   - 上传完毕后原子写入本地索引文件 `output/_staged/book_<id>.json`：
     ```json
     {
       "bookId": 12,
       "sshHost": "ocr-node-1",
       "endpoint": "http://127.0.0.1:8080",
       "remoteDir": "/root/autodl-tmp/scan_stage/b012",
       "pageCount": 320,
       "dpi": 144,
       "hiResDpi": 180,
       "hiResPages": [14, 15, 88]
     }
     ```
2. **`main.py` 侧**：
   - 派发书籍时优先按 `book_<id>.json` 中的 `endpoint` 做**节点亲和调度**（尽量让每个活跃节点同时承接均匀数量的书籍）；
   - 调用对应节点的 `/layout-parsing` 时，`files` 字段直接填入服务器本地绝对路径列表（如 `["/root/autodl-tmp/scan_stage/b012/p0001.jpg", ...]`），单次 HTTP 请求体仅约 4–6 KB；
   - 书籍全部合并落盘成功后，`main.py` 自动删除本地 `book_<id>.json` 并异步通过 `ssh <sshHost> "rm -rf <remoteDir>"` 清理远端暂存目录（内置 `/root/autodl-tmp/` 路径前缀安全保护）。

---

## 3. 三种典型运行模式

### 模式 A：单节点轻量直连（零配置上手）

适合几十本以内或快速验证，不依赖 `preupload.py` 与 SQLite：

```bash
uv run python main.py ./source_books/demo.pdf \
  --base-url http://127.0.0.1:8080 \
  --batch-pages 8 \
  --chunk-workers 4
```

### 模式 B：先预检、再单/多节点直连扫描

适合上行带宽充足的环境，跳过 `preupload.py`，直接利用 `scan_state.db` 的逐页预检结果精准补救：

```bash
uv run book-quality run ./source_books --workers 8

uv run python main.py ./source_books \
  --base-url "http://127.0.0.1:8080,http://127.0.0.1:8081" \
  --db scan_state.db \
  --book-workers 4 --chunk-workers 3 --max-inflight 24 \
  --batch-pages 12 --retry-failed
```

### 模式 C：全流水线并发（`book-quality` + `preupload.py` + `main.py --watch`）

适合数百至上千本 PDF 的全自动大规模扫描。三个进程共享同一个 `scan_state.db`（WAL 模式）：

1. 终端 1 运行 `book-quality run ./source_books --workers 8`，持续将通过预检的书籍写入 `scan_state.db`；
2. 终端 2 运行 `preupload.py ... --watch`，持续把新入库书籍渲染并预存到各节点 NVMe；
3. 终端 3 运行 `main.py ... --stage-dir output/_staged --watch`，持续消费暂存队列、扫描合并并回写进度与告警表。

---

## 4. 多节点并发与 SSH 配置建议

### 4.1 推荐 `~/.ssh/config` 模板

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

若使用 Windows 长时间跑批，建议为每条 SSH 隧道包一层自动重连循环（断开 3 秒后自动重拉），避免偶发网络抖动导致隧道永久退出。

### 4.2 并发配比参考

对照 [`paddleocr-vl-deploy/docs/DEPLOYMENT.md`](https://github.com/chosenecho/paddleocr-vl-deploy/blob/main/docs/DEPLOYMENT.md) 中的服务端默认配置（单张 48GB GPU 默认 `OCR_WORKERS=6`，单张 24GB GPU 默认 `OCR_WORKERS=2`）：

| GPU 集群规模 | 服务端总 `OCR_WORKERS` | `--book-workers` | `--chunk-workers` | `--max-inflight` | `--batch-pages` | `--submit-stagger` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 × 24GB GPU | 2 | 2 | 2 | 4–6 | 8 | 0 |
| 1 × 48GB GPU | 6 | 3–4 | 3 | 12 | 12–16 | 0 |
| 2 × 48GB GPU | 12 | 6 | 3 | 24 | 16 | 0 |
| 4 × 48GB GPU | 24 | 8–12 | 3–4 | 48 | 16 | 0 |

经验原则：
- `--max-inflight` 建议设为 **总 `OCR_WORKERS` 的 2 倍**（例如双卡 12 Worker → `--max-inflight 24`），确保每个 GPU Worker 刚结束上一批请求时队列里立刻有下一批可接续，避免空转；
- `--book-workers × --chunk-workers` 略大于或接近 `--max-inflight` 即可，过大只会增加本地内存占用；
- 使用 `--stage-dir` 预暂存模式时，HTTP 请求体极小，可将 `--submit-stagger` 设为 `0`。
