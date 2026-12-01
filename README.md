# paddleocr-vl-scan

本地批量 PDF OCR 客户端。客户端渲染 PDF，将页面发往一个或多个 GPU 节点，最终生成整书 Markdown、逐页文本和从原 PDF 裁出的彩色插图。GPU 节点运行 [paddleocr-vl-deploy](https://github.com/chosenecho/paddleocr-vl-deploy)。

## 安装与连接

在仓库根目录用 Python 3.12 或更高版本安装依赖。若通过 SSH 访问节点，将下例中的 `ocr-node-1` 换成自己的 SSH 别名，并保持隧道运行。

```sh
uv sync
ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 -o ExitOnForwardFailure=yes ocr-node-1
```

## 先试扫，再跑整批

另开终端检查节点。确认 `/health` 返回 `status` 为 `ok`、`vlm_ok` 为 `true` 后，选一本 PDF 试扫前几页。

```sh
curl http://127.0.0.1:8080/health
uv run python main.py ./source_books/demo.pdf --base-url http://127.0.0.1:8080 --pages 1-5
```

预览写入 `output/books/<书名>/previews/`。确认文字和插图后，对整个目录先做本地质检，再扫描入队的书籍。

```sh
uv run book-quality run ./source_books --workers 8
uv run python main.py ./source_books --db scan_state.db --base-url http://127.0.0.1:8080
```

整书入口为 `output/books/<book_id>_<书名>/document.md`，同目录下的 `pages/`、`imgs/`、`report.json` 分别保存逐页文本、插图和运行报告。

多节点扫描时，为每个节点建立使用不同本地端口的隧道，再用逗号连接各节点的 `--base-url`。上行带宽有限时，可在预检启动后另开终端预上传，扫描端加 `--stage-dir output/_staged` 使用暂存页。

```sh
uv run python preupload.py ./source_books --db scan_state.db --nodes "ocr-node-1=http://127.0.0.1:8080,ocr-node-2=http://127.0.0.1:8081" --watch
```

## 重扫与升级

- 按书籍 ID 重扫，例如 `uv run python main.py ./source_books --db scan_state.db --book-ids 6 --force`。仅复核几页时加 `--pages 1-5`，预览会保留已发布的整书。
- 首次迁移已有状态库前，先停止预检、预上传和扫描进程，用 SQLite 的 `.backup` 备份 `scan_state.db`，同时备份暂存索引和既有输出。先在副本上迁移并试扫一本小书。回退时一起恢复匹配的代码、数据库和暂存索引。
- 迁移后，标为 `legacy_unverified` 的历史产物仍可查阅。需要核实其与当前 PDF 的对应关系时，用 `--force` 重新扫描。

扫描、预上传、质检和数据库管理的参数分别见 `uv run python main.py --help`、`uv run python preupload.py --help`、`uv run book-quality --help` 和 `uv run python db.py --help`。

[维护与验证](AGENTS.md) · [MIT 许可证](LICENSE)
