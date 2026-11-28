# PaddleOCR-VL-1.6 Book Scan Pipeline (`paddleocr-vl-scan`)

面向大规模教材与专业书籍 PDF（数百至上千本、数十万页级别）的高吞吐 OCR 扫描客户端与质量治理流水线。作为推理服务端 **[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)** 的配套客户端项目，覆盖「**扫前逐页预检 → 多节点 `tar | ssh` 预渲染暂存 → 语义分块并发 OCR → 本地原 PDF 彩色裁图合并 → 扫后四层质检与 SQLite 告警台账**」完整闭环。

> **配套服务端**：本项目默认对接 [`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 暴露的 PaddleX 兼容 `/layout-parsing` 多进程 GPU 池网关（FastDeploy VLM + `server_pool.py`），同时也向下兼容异步 `pd-ocr` HTTP 网关（通过 `--backend auto` 按 `/health` 自动识别）。

---

## 与 `paddleocr-vl-deploy` 的分工与选型

[`paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 负责在远程 GPU 节点上拉起高并发推理服务，并内置了轻量级的单机批处理脚本 `deploy/batch_runner.py`。两者定位互补：

| 维度 | [`paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)（服务端） | `paddleocr-vl-scan`（本仓库，客户端流水线） |
| :--- | :--- | :--- |
| **运行位置** | 远程 Linux GPU 节点（如 48GB / 24GB 显卡） | 本地主机（Windows / Linux / macOS），通过 SSH 隧道连接单/多台 GPU 节点 |
| **核心职责** | FastDeploy VLM 推理 + 多进程 `PP-DocLayoutV3` GPU Worker 池 + 服务端质量护栏 | 扫前全页质检、多节点预渲染暂存、语义目录分块、本地彩色裁图、整书合并与质量台账 |
| **多节点调度** | 每个节点无状态独立监听 `:8080` | 原生支持逗号分隔多端点负载均衡 + 节点亲和调度（`--base-url url1,url2`） |
| **带宽与插图优化** | 接收本地路径 / URL / Base64 | 灰度 JPEG 压缩上传或 `tar \| ssh` 预暂存（零 HTTP 文件上传）+ 本地直接从源 PDF 裁剪高清 RGB 插图 |
| **质量闭环** | 服务端单页重复重试、`LOW_TEXT_PAGE` 兜底、代码块自动闭合 | 扫前逐页 DPI/清晰度/乱码预检 + 按分块精准开启补救参数 + 扫后逐页评分与 SQLite 告警库 |
| **适用场景** | 直接跑在 GPU 机器上的单机批处理（`batch_runner.py`） | 本地管理大型 PDF 书库、多台云端 GPU 联合扫描、对插图画质和整书可追溯质检有严格要求 |

---

## 整体架构

```text
本地主机 (paddleocr-vl-scan)                                远程 GPU 节点 (paddleocr-vl-deploy)
───────────────────────────────────────────────────        ──────────────────────────────────────────────
source_books/*.pdf
   │
   ├─ 1. 扫前逐页质检 (book-quality)
   │     └─► scan_state.db (books / book_sampled_pages / book_precheck_issues)
   │               │
   ├─ 2. 预渲染与并行暂存 (preupload.py, 可选) ────────────── tar | ssh ──► /root/autodl-tmp/scan_stage/
   │     PyMuPDF 多进程渲染灰度 JPEG                                          (NVMe 远端暂存页图)
   │     动态 MediaBox 缩放 + 低 DPI 页 180 DPI 提权                                    │
   │               │                                                                    ▼
   ├─ 3. 多节点并发扫描 (main.py + ocr_client.py + splitter.py) ── SSH 隧道 ──► FastAPI Gateway (:8080)
   │     • 语义目录分块 (DP + TOC) & 节点亲和均衡                                 ├── /health
   │     • 仅对低质分块精准开启 minPixels / unwarp                                ├── GPU Worker Pool (x6)
   │     • 传远端路径(零HTTP上传) 或 本地灰度JPEG Base64                          └── FastDeploy VLM (:8118)
   │     • 本地从源 PDF 直接裁剪 RGB 彩色插图 (--md-images local)
   │     • 合并为 document.md + pages/ + imgs/
   │               │
   └─ 4. 扫后质检与台账 (db.py)
         └─► scan_chunks / scan_pages / book_quality_alerts / low_quality_pages_index.{md,json}
```

---

## 核心特性

- **零 GPU 浪费的扫前逐页质检（`book-quality`）**：本地多进程逐页分析 PDF 文档类型（`native / scanned / hybrid`）、有效 DPI、拉普拉斯清晰度、对比度与乱码文本层；严重残缺书自动置为 `review_needed` 拦在队列外，低 DPI 页面自动记录到 SQLite 供后续精准提权。
- **双模带宽极致优化**：
  - **直连模式（开箱即用）**：本地将页面渲染为压缩灰度 JPEG（默认 `144 DPI / 长边 1800 px / q=75`）提交，比直传原始 PDF 节省 60%–85% 上行流量；
  - **预暂存模式（`preupload.py` + `--stage-dir`）**：本地多进程渲染后通过二进制 `tar | ssh` 流式预存至多台 GPU 节点 NVMe，扫描时 HTTP 请求仅携带几 KB 远端路径 JSON，彻底消除网络上传瓶颈，合并完成后自动异步清理远端缓存。
- **本地原 PDF 彩色裁图（`--md-images local`）**：即使上传给 OCR 服务端的是轻量化灰度图，客户端仍根据返回的版面框坐标直接从本地源 PDF 裁剪高清 RGB 彩色插图，既省下行流量又保留原始彩色插图画质。
- **异常 `MediaBox` 自适应防护**：动态约束渲染长边像素区间（默认 `1500–1800 px`，低 DPI 页 `1800–2200 px`，DPI 范围 `12–6000`），同时避免超小页面尺寸（如 `41×62 pt`）糊成空白与超大页面尺寸（如 `2795×4074 pt`）爆内存。
- **语义分块与多节点亲和调度**：`splitter.py` 结合 PDF 书签目录与动态规划切分长文档；`main.py` 在多节点场景下按暂存节点亲和均衡派发书籍，内置全局 `PYMUPDF_LOCK` 保护 `libmupdf` 并发安全，支持随时中断与断点续扫。
- **四层质量闭环与 SQLite 台账**：串联扫前预检 → `paddleocr-vl-deploy` 服务端在线重试护栏 → 本地分块/逐页评分与重复幻觉自动调参重跑 → `scan_state.db` 精简告警表 `book_quality_alerts` 与问题页产物索引导出。

---

## 快速开始

### 前置要求

1. 已在至少一台 GPU 服务器上部署并启动 **[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)**（默认监听 `8080`）。
2. 本地环境需要 **Python `>= 3.12`** 与 [`uv`](https://docs.astral.sh/uv/)（若使用 `preupload.py` 预暂存模式，另需本地可用 `ssh`）。

### 1. 安装依赖

```bash
git clone https://github.com/chosenecho/paddleocr-vl-scan.git
cd paddleocr-vl-scan
uv sync
```

### 2. 建立 SSH 隧道并验证服务端

将远程 `paddleocr-vl-deploy` 节点映射到本地端口（单节点仅需第一条；双节点横向扩展映射 `8080` / `8081`）：

```bash
# 节点 1 -> 本地 8080
ssh -C -N -L 127.0.0.1:8080:127.0.0.1:8080 -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 <your-ocr-node-1>

# 节点 2（可选）-> 本地 8081
ssh -C -N -L 127.0.0.1:8081:127.0.0.1:8080 -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 <your-ocr-node-2>
```

确认网关就绪（返回 `status: "ok"` 且 `vlm_ok: true`）：

```bash
curl -s http://127.0.0.1:8080/health
```

### 3. 单本快速试跑（1 分钟验证）

无需先跑预检或预上传，直接扫描单本 PDF 的前 20 页验证整条链路：

```bash
uv run python main.py ./source_books/demo.pdf \
  --base-url http://127.0.0.1:8080 \
  --pages 1-20 \
  --batch-pages 8
```

完成后在 `output/books/` 下即可看到合并后的 `document.md`、`pages/` 逐页 Markdown 与本地裁剪的 `imgs/`。

### 4. 大规模多节点生产流水线

面向整库 PDF 批量扫描，推荐按以下三步串联（三个终端可并行运行，均支持 `--watch` 边预检、边预传、边扫描）：

```bash
# ① 扫前逐页质检，写入 scan_state.db（增量跳过已检书籍）
uv run book-quality run ./source_books --workers 8
uv run book-quality status

# ② 多节点预渲染与 tar|ssh 预暂存（自动对齐低 DPI 提权页）
uv run python preupload.py ./source_books \
  --db scan_state.db \
  --nodes "<your-ocr-node-1>=http://127.0.0.1:8080,<your-ocr-node-2>=http://127.0.0.1:8081" \
  --max-staged-per-node 40 \
  --render-workers 3 \
  --include-scanning \
  --watch --watch-idle-sec 1800

# ③ 多节点并发扫描、断点续扫与本地彩色裁图合并
uv run python main.py ./source_books \
  --base-url "http://127.0.0.1:8080,http://127.0.0.1:8081" \
  --db scan_state.db \
  --retry-failed \
  --book-workers 6 --chunk-workers 3 --sub-workers 8 --max-inflight 24 \
  --batch-pages 16 --submit-stagger 0 \
  --stage-dir output/_staged \
  --delete-chunks-after-merge \
  --order-by id --watch
```

> **提示**：Windows PowerShell 下将行尾续行符 `\` 替换为 `` ` ``，或直接通过 `.venv\Scripts\python.exe` 调用各脚本。并发参数与单卡 48GB / 24GB 显存的对应调优公式见 [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)。

---

## 目录结构

```text
.
├── main.py                      # 批量扫描主入口：多书并行、多节点调度、断点续扫与整书合并
├── ocr_client.py                # AutoDlOcrClient / PdOcrClient、本地 RGB 裁图、扫后质检与合并
├── preupload.py                 # 多进程 PyMuPDF 渲染 + tar|ssh 远端 NVMe 预暂存工具
├── splitter.py                  # 基于目录书签与动态规划的语义分块 + 进程级 PYMUPDF_LOCK
├── db.py                        # SQLite 状态库 (scan_state.db) 管理、告警同步与问题页索引导出
├── batch_quality.py             # 兼容旧版 pd-ocr HTTP 接口的批量 PDF 质量检测脚本
├── src/book_quality/            # 独立 book-quality CLI 包：本地多进程逐页预检、规则标记与预览
├── pyproject.toml               # uv 项目与依赖定义 (pymupdf / requests)
└── docs/
    ├── architecture-and-workflow.md  # 与 paddleocr-vl-deploy 联动架构、预暂存协议与并发调优
    ├── cli-reference.md              # main.py / preupload.py / book-quality / db.py 完整参数手册
    └── quality-and-db.md             # 四层质检阈值、SQLite 表结构、常用 SQL 与排障重扫手册
```

### 单书输出产物

每本书扫描合并后输出至 `output/books/<book_id>_<安全书名>/`：

```text
output/books/001_example_book/
├── document.md          # 整书合并 Markdown（已改写图片相对路径）
├── manifest.json        # 分块切分方案、断点状态与质检摘要
├── report.json          # 整书扫描耗时、生效参数、边界告警与问题页清单
├── pages/
│   ├── page_0001.md     # 逐页独立 Markdown（1-based 全局页码）
│   └── ...
├── imgs/
│   └── part_01/         # 从源 PDF 本地裁剪的高清 RGB 插图，按分块隔离防重名
└── zips/
    └── part_01_p0001-0096.zip  # 每块缓存包（含 doc_*.md 与 quality_report.json）
```

---

## 详细文档

- **联动架构与并发调优**：[`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md) — 与 `paddleocr-vl-deploy` 的接口协议映射、`tar | ssh` 预暂存机制、三种运行模式及多卡并发配比
- **命令行参数手册**：[`docs/cli-reference.md`](docs/cli-reference.md) — `main.py`、`preupload.py`、`book-quality`、`db.py`、`batch_quality.py` 全部命令与参数说明
- **质检体系、数据库与排障**：[`docs/quality-and-db.md`](docs/quality-and-db.md) — 四层质检评分规则、SQLite 表结构、常用 SQL 查询、`MediaBox` / `PyMuPDF` 工程保护与单书重扫步骤

## 关联项目

- **[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)**：PaddleOCR-VL-1.6 高并发 GPU 推理服务端（FastDeploy + 多进程 GPU 池 FastAPI 网关 + 在线质量护栏）

## License

[MIT](LICENSE)
