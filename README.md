# paddleocr-vl-scan

基于 Python 的本地 PDF 批量 OCR 客户端，配合 GPU 推理服务端 [`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 将整批扫描版/原生 PDF 转为 Markdown 与本地彩色插图。

> 状态：个人工具，持续维护中；支持 Windows / Linux / macOS，需 Python >= 3.12、[`uv`](https://docs.astral.sh/uv/) 与 `ssh`，从源码运行（无 PyPI 包），[MIT License](LICENSE)。

## 与 `batch_runner.py` 的区别

[`paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 自带单机脚本 `deploy/batch_runner.py`，适合直接在单台 GPU 机器上跑文件。需要以下能力时用本仓库：

| 场景 | `deploy/batch_runner.py` | `paddleocr-vl-scan` |
| :--- | :--- | :--- |
| 运行位置与节点数 | 单台 GPU 本机 | 本地机器经 SSH 隧道同时调度多台 GPU 节点（`--base-url url1,url2`） |
| 扫前筛选 | 无 | `book-quality` 本地逐页检测 DPI、清晰度、乱码，烂书拦在队列外，低 DPI 页自动提高渲染分辨率 |
| 传输带宽 | 本机直读 | 本地渲染压缩灰度 JPEG，或用 `preupload.py` 走 `tar \| ssh` 预存到远端 NVMe（扫描时只发几 KB 路径 JSON） |
| 插图与质检 | 服务端回传 | 默认 `--md-images local` 直接从本地原 PDF 裁 RGB 彩图；扫后逐页评分、重复幻觉重跑、SQLite 记录告警 |

## 快速开始

前置条件：至少一台运行中的 [`paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy) 节点（默认端口 `8080`），并在 `~/.ssh/config` 配好节点别名（例如 `ocr-node-1`，模板见 [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)）。

### 1. 安装与建隧道

```bash
git clone https://github.com/chosenecho/paddleocr-vl-scan.git
cd paddleocr-vl-scan
uv sync

# 将远程 GPU 节点映射到本地 8080（多节点可再映射 8081）
ssh -C -N -L 127.0.0.1:8080:127.0.0.1:8080 -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 <ocr-node-1>

# 确认服务返回 "status": "ok" 且 "vlm_ok": true
curl -s http://127.0.0.1:8080/health
```

### 2. 单本试跑

将任意待扫 PDF 放到 `./source_books/`（例如 `demo.pdf`），先扫前 20 页验证链路：

```bash
uv run python main.py ./source_books/demo.pdf \
  --base-url http://127.0.0.1:8080 \
  --pages 1-20 \
  --batch-pages 8
```

正常输出示例：

```text
[健康检查] http://127.0.0.1:8080 -> {"status": "ok", "pipeline_version": "v1.6", "vlm_backend": "fastdeploy-server", "vlm_ok": true, "gpu_workers": 6, ...}
[完成] demo.pdf | 合并 20 页 | 资源 6 个 | 耗时 18.4s -> output/books/demo/document.md
```

### 3. 多节点批量扫描

整批 PDF 可开三个终端并行跑（共享同一个 SQLite 状态库 `scan_state.db`，均支持断点续跑；以下并发参数按 `2 × 48GB` 节点配置，其他显存配比见 [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)）。先启动终端 1 创建并写入 `scan_state.db`，随后启动终端 2 和 3：

```bash
# 终端 1：本地逐页预检，初始化并写入 scan_state.db
uv run book-quality run ./source_books --workers 8

# 终端 2：渲染灰度 JPEG 并通过 tar|ssh 预存到多台节点 NVMe（可选）
uv run python preupload.py ./source_books \
  --db scan_state.db \
  --nodes "<ocr-node-1>=http://127.0.0.1:8080,<ocr-node-2>=http://127.0.0.1:8081" \
  --max-staged-per-node 40 \
  --render-workers 3 \
  --include-scanning \
  --watch --watch-idle-sec 1800

# 终端 3：多节点并发扫描、本地彩色裁图与整书合并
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

> Windows PowerShell 将行尾 `\` 换为 `` ` ``；`preupload.py` 内置 Python `tarfile` 打包，本地无需单独装 `tar`；若不跑预暂存，去掉 `--stage-dir` 即可直连上传。

## 输出结构

单本模式输出到 `output/books/<书名>/`；启用 `--db` 批量模式时目录带数字前缀 `output/books/<book_id>_<书名>/`（`--delete-chunks-after-merge` 仅清理临时切分 PDF，不删 `zips/`）：

```text
output/books/001_example_book/
├── document.md                 # 整书合并 Markdown（图片路径已重写）
├── pages/page_0001.md          # 逐页 Markdown（1-based 全局页码）
├── imgs/part_01/               # 本地从原 PDF 裁剪的 RGB 插图
├── zips/part_01_p0001-0096.zip # 分块缓存与单块 quality_report.json
├── manifest.json               # 分块切分计划与断点状态
└── report.json                 # 耗时、生效参数与边界/质量告警
```

## 文档

- [`docs/architecture-and-workflow.md`](docs/architecture-and-workflow.md)：与 `paddleocr-vl-deploy` 的接口协同、`tar | ssh` 预暂存协议、SSH 模板与 24GB/48GB 并发配比
- [`docs/cli-reference.md`](docs/cli-reference.md)：`main.py`、`preupload.py`、`book-quality`、`db.py`、`batch_quality.py` 参数与默认值
- [`docs/quality-and-db.md`](docs/quality-and-db.md)：质检规则与扣分阈值、`scan_state.db` 表结构、常用 SQL、MediaBox/PyMuPDF 保护与单书重扫步骤
- [`AGENTS.md`](AGENTS.md)：面向 AI Coding Agent 的仓库约定、验证命令与并发踩坑提示

关联服务端仓库：[`chosenecho/paddleocr-vl-deploy`](https://github.com/chosenecho/paddleocr-vl-deploy)

## License

[MIT](LICENSE)
