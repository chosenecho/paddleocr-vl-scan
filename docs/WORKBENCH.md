# 完整工作台与传统网关命令

只需提交一份 PDF 并下载 ZIP 时，请用 [单文件脚本](../README.md)。在 Windows 工作台使用家庭算力机时，请按 [整书模式说明](WHOLE_BOOK.md) 操作。

下方的 `scan` 命令来自安装包或可执行文件。逐页识别、预上传、AutoDL 和 `8080` 设置只适用于传统网关。从源码执行命令时请在仓库根目录运行。

## 本地 Web 工作台

在 Windows 便携版目录双击 `scan.exe`，或安装客户端后运行 `scan web`。从源码运行时使用 `uv sync --locked` 和 `uv run scan web`。程序在 127.0.0.1 的随机端口打开默认浏览器。需要手动打开时执行 `scan web --port 8765 --no-browser`，再访问 http://127.0.0.1:8765 。保持终端开启，Ctrl+C 退出本地服务。关闭标签页不取消识别。每个配置目录只能运行一个 Web 服务。容器继续使用 CLI，宿主机浏览器请使用原生客户端。

以下为传统网关流程。

1. 在「书库」选择本机目录。界面列出当前层 PDF，支持按名称搜索、状态筛选和批量选择。先点「本地预检」可生成该目录的质量库。启用数据库后新增书籍需要重新预检。
2. 在「节点管理」登记可信网关或 SSH 别名，点击「检测」。登记不会自动部署或自动选中。部署前需输入节点名确认，可能产生额外费用。
3. 在「设置」填写默认节点、总时价、识别策略、并发、路径和导出格式。保存会重写 config.toml，导出格式保存在本地工作区。默认使用本机 8080。发送书籍前在「新建扫描」确认目标节点。
4. 在「任务中心」查看进度、吞吐量、费用、失败项和最近 50 次扫描记录。扫描、恢复和单页重识别都会成为最新任务。取消在书籍切换或页级检查点生效，已有网络请求可能继续。恢复仅针对最近任务，按原书单复查已有结果。
5. 「质量复核」可按问题页跳转、点击原页放大、查看 Markdown、人工确认或重新识别。单页新结果保存在独立预览目录，不替换原成果。人工确认保存在工作区，保留原始质量报告。完整导出写入书目录中的 export，独立格式写入同级的 书目录名-export-jsonl 或 书目录名-export-markdown。

默认数据目录为 `~/.config/paddleocr-scan`，可用 `SCAN_CONFIG_DIR` 隔离工作区。工作区会保存本机路径、任务历史、复核记录和可选预检数据。请勿公开分享该目录。Web 服务仅供受信任的本机用户使用，不支持远程开放或反向代理。

## Unified CLI

Run `uv sync --locked` in the checkout, then use `uv run scan`. After installing the wheel in an active Python 3.12+ environment, use `scan` directly.

~~~powershell
scan config init
scan server add gpu1 --ssh autodl-ocr
scan server status gpu1
scan run ./books --server gpu1 --mode quality --hourly-yuan 1.58
scan status
scan resume
scan review
scan export --format jsonl -o ./jsonl
~~~

`scan config init` prints the new file path and refuses to overwrite an existing file. Edit `~/.config/paddleocr-scan/config.toml` or set `SCAN_CONFIG_DIR` to a private directory. For example, after registering gpu1, use these settings to run `scan run ./books`.

~~~toml
[scan]
servers = ["gpu1"]
mode = "quality"
hourly_yuan = 1.58
book_workers = 2
pipeline_pages = 64
~~~

- `scan config show` prints configured values. Config paths resolve relative to the TOML file. Command-line paths resolve relative to the working directory. CLI flags take priority. Without an explicit gateway or configured servers, the scanner uses localhost on port 8080. Registering a node alone never selects it.
- Optional `output` is a library root. An explicit `-o` for a single PDF is the book directory. Existing database output paths take priority. For custom payloads use `--profile FILE`. Inline `--extra-payload` remains available through `python main.py` only.
- `scan status` returns JSON. While scanning, `active` includes page progress after planning. ETA weights books equally and includes fractional progress within active books. Top-level elapsed time and estimated yuan cover this attempt including setup. Nested metrics cover the scan batch only. Specify the combined hourly rate of all billed nodes. The estimate excludes idle time between attempts. No price is assumed.
- Each config directory has one latest job. A new run or upgrade replaces its local record. Resume uses the original working directory, file list, settings and saved node names, retries failures and drops `--force`. Keep the working directory and referenced files available. Watch mode can discover additional database entries. Page checkpoints and completed books remain in their output directories. Ctrl+C can wait for active requests. After a hard stop, elapsed time reflects the last saved update.
- Run and status return 0 for empty or completed jobs, 1 for failed or partially successful jobs and 130 for cancellation or detected process interruption. A live status query returns 0. Argument syntax errors return 2. Run `scan review` or `scan export` without a source for the latest successful book outputs. Supply a source explicitly for earlier results.

### Optional SQLite library

~~~powershell
scan precheck ./books --db scan_state.db
scan list --db scan_state.db --legacy
scan run ./books --db scan_state.db --server gpu1
scan upgrade --book 42 --db scan_state.db --server gpu1
~~~

Use an existing ID from `scan list`. The legacy filter includes completed documents with missing or unrecognized 1.8 model identity. Upgrade writes under `upgrades/v1.8` beside the database by default and leaves the production entry unchanged. Pass `--upgrade-dir` for a different parent. Set `db` in the TOML file to share a library across commands. Without that setting, `scan run` only uses SQLite library profiles when passed `--db`.

`scan quality --help` exposes the book-quality commands. `scan preupload` requires explicit `--nodes ssh-alias=http://host:port`. The original scripts remain available in the checkout.

## Saved gateways and SSH tunnels

Run `uv sync --locked` in this checkout. For an existing 1.8 service choose **one** registration method per name. An SSH alias needs a verified host key and noninteractive key login through system OpenSSH. The SSH default is remote 127.0.0.1 port 8080 with a temporary local loopback port. No Docker installation is required to connect.

~~~powershell
uv run scan server add gpu1 --ssh autodl-ocr
uv run scan server add local --url http://127.0.0.1:8080
uv run scan server list
uv run scan server status gpu1
uv run python main.py ./source_books --server gpu1 --mode quality
~~~

Repeat `--server` for multiple nodes. All selected profiles must be ready and have matching 1.8 model and policy identities. Do not combine with `--base-url`. Scans supervise their own SSH tunnels, reconnect to the same port after a disconnect and close them on exit. In-flight requests still have finite retry budgets. For a standalone forward use `uv run scan server tunnel gpu1` and keep it in the foreground. Use the printed URL with `--base-url`. For simultaneous SSH staging point the pre-uploader and scanner at the same standalone forward. Do not start two tunnels on the same fixed port.

Profiles live under `~/.config/paddleocr-scan/servers/` or `$SCAN_CONFIG_DIR/servers/`. Optional `--local-port 18080 --remote-port 8080` applies at registration. Use bare trusted HTTP(S) origins without credentials. `uv run scan server remove gpu1` only removes the local profile.

### Explicit remote deployment

Only use this on a server you intend to provision. Requires Linux x86-64, Python 3, Docker with a local engine, Compose 2.30+, NVIDIA GPU runtime and space for images and model downloads. A running instance may incur charges.

~~~powershell
uv run scan server doctor gpu1
uv run scan server deploy gpu1 --timeout 2400
uv run scan server status gpu1
~~~

Doctor performs host checks without deploying. Deploy uses the bundled Compose and vLLM settings, digest-pinned images, a per-port project `scan-ocr-8080` and remote directory `~/.local/share/paddleocr-scan/8080/`. The input directory is mounted read-only at `/data`. Initial startup may take a long time. The timeout controls the Compose readiness wait in seconds. A timeout or interruption can leave containers running. Check status before retrying. No existing unrelated project is adopted and no shutdown is performed. For a host without Docker, start or use an existing 1.8 gateway and skip the deployment commands.

## Connect to the 1.8 gateway

Use PaddleOCR-VL-1.8-0.9B on vLLM. The client checks every node and response for a matching model and recognition policy.

```powershell
uv sync
uv run python main.py ./source_books --db scan_state.db --mode quality
uv run python main.py ./source_books --db scan_state.db --upgrade-dir output/shadow-v18 --routing shadow
uv run python main.py ./source_books --db scan_state.db --upgrade-dir output/balanced-v18 --mode balanced
uv run python main.py ./source_books --db scan_state.db --upgrade-dir output/economy-v18 --mode economy
```

### Recognition modes

Use one of `--mode` and `--routing` per invocation. The benchmark tool accepts the same flags. All modes require a configured 1.8 gateway. Previously verified results can be reused in the same mode.

| Mode | Behavior on a fresh scan |
| --- | --- |
| `quality` (default, `--routing full`) | Send all pages to the gateway. |
| `balanced` (experimental, `--routing hybrid`) | Keep verified blanks and conservative native prose of at least 100 characters locally. Reuse identical deterministic JPEGs within a direct batch. |
| `economy` (experimental) | Also accept qualifying prose of 40–99 characters. Cap transient HTTP attempts at two per request and skip the client's extra chunk repetition pass. Gateway retries and size-related splitting remain separate. |
| `--routing shadow` | Run full OCR and compare both experimental candidate sets with the remote Markdown after trimming outer whitespace. |

Check `report.json` → `routeSummary.shadow.balanced` and `routeSummary.shadow.economy` for candidate counts and mismatch page numbers. Economy includes balanced candidates. Review discrepancies against the original PDF before using optimized modes. The comparison measures agreement, not OCR accuracy. `routeSummary.actions` counts each logical output page once. See `chunks[].bandwidth.pageRoutes` for physical page numbers, selection reasons, actions and reuse sources. Reports for reused ZIPs describe their original run.

Digits, scientific symbols, mixed fonts, unusual spacing, images, graphics, uncertain extraction and enhanced preprocessing keep pages on remote OCR. Precheck exclusions apply when using the quality database. Use matching modes for scanning and SSH staging. Count SSH bytes separately from the HTTP request bodies.

- `--upgrade-dir` takes a separate parent directory and excludes `--output` and `--watch`. Existing books from other models are preserved by default. Use distinct trial directories for each configuration. A model identity change during a request fails the scan.
- Preview and resume retain their existing flags. A damaged published page is regenerated from verified ZIPs. Unverified prior files can be found under hidden `.prior-*` folders. Do not start two writers for the same output directory.

For controlled measurements use `uv run python tools/bench_books.py --books ./sample_books --url http://127.0.0.1:8080 --out output/benchmark-01 --rounds 3 --routing full`. Use a new output folder each time. Optionally supply the actual total charge for all rounds with `--billed-yuan`. The reported rate uses automatic checks only. Keep manual review of CER, WER and structural errors separate. Only use an endpoint authorized to process the books. Omitting `--books` creates synthetic PDFs.

## Throughput and admission limits

~~~powershell
uv run python main.py ./source_books --db scan_state.db --mode balanced `
  --pipeline-pages 64 --inflight-mib 128 --batch-pages 6 --hourly-yuan 1.58
~~~

Automatic scheduling is on by default. The client considers per-page latency and available capacity, reduces concurrency after transient failures and recovers gradually. Use `--fixed-scheduling` for comparison. Gateway request limits, overload cooldowns and mandatory size splitting still apply.

- `--pipeline-pages` bounds the number of remote pages being prepared, submitted or checkpointed across books. `--inflight-mib` bounds admitted serialized HTTP request bodies. Cached results, waiting payloads, rendered images, response data and ZIP buffers also use memory. Neither flag caps process RSS.
- `--batch-pages` is the maximum request size in pages. Large payloads reduce later batch sizes. `--max-inflight` sets the global concurrent request ceiling.
- Optional `--hourly-yuan` is the combined hourly price of all rented nodes. The final console JSON estimates scan-window cost including retries and watch waits. It excludes setup before scanning and time after scanning. Pages flagged for review, including suspected blanks, are excluded from the automatic quality denominator. Skipped books do not count. A missing price or zero eligible pages yields no unit price.
- See `report.json` for `mergeSeconds` and `chunks[].bandwidth.stageSeconds`. Stage times accumulate across workers and may overlap. Gateway processing is contained in HTTP time. `attemptBytes` counts attempted request bodies including retries, not confirmed bytes on the wire.
- Compare scheduling locally with `uv run python tools/bench_scheduler.py`. This fixture measures sequential HTTP scheduling only.

## Offline export and review

Newly published scans include a portable `export/` directory. Copy it as a unit. Existing results with a valid scan report and output digest can be exported without the source PDF, the state database or a running gateway.

~~~powershell
uv run scan export ./output/books
uv run scan export ./output/books/001_example --output ./portable/example
uv run scan export ./output/books/001_example --format jsonl --chunk-chars 900 --output ./rag/example
uv run scan review ./portable/example
~~~

Supply a scan directory or a library containing one directory per book. Library exports use one child per book. The default format `all` includes Markdown, JSONL, referenced images, metadata, quality reports and a checksum manifest. The `markdown` and `jsonl` formats retain the shared assets and reports. Use a separate destination for each format you want to keep. A successful export replaces the entire prior managed package. Modified files and unrelated directories block replacement. A damaged source must be repaired before exporting.

- `pages/*.md` links to `../images/`. The combined document and JSONL image references are relative to the export root. Original scan files in `imgs/` and the scan resume manifest remain separate.
- `rag/pages.jsonl` contains one record per physical PDF page, including blank pages. The `page` field is one-based. `sections` follows the source outline and may be empty. Older scans use recorded chunk titles when available.
- `rag/chunks.jsonl` uses a soft 1,200-character target. Each source range identifies a physical page and a zero-based Python string slice `text[start:end]` in the corresponding page record. Cross-page blocks list all contributing ranges. Protected structures can exceed the target. An empty page may have no retrieval chunk.
- `scan review` accepts a book or portable export directory. It checks file hashes before printing the Markdown review list. The list combines preflight, OCR, chunk boundary and shadow comparison flags. A flag calls for inspection and does not certify an error.

## Recovering interrupted books

Run the same scan command with the same source, settings and output directory. Leave off `--force` to reuse work. The scanner checks the completed output, then individual ZIPs, then verified pages in `.ocr-pages.sqlite3`. Each successful inference batch commits Markdown, binary assets and telemetry together. An interrupted batch may need to run again. A chunk rebuilt from checkpoints reports `bandwidth.cachedPages`. Unchanged ZIPs retain their original report.

Keep the output directory on a local filesystem that supports SQLite WAL and file locks. A second writer to the same book fails immediately. The empty `.scan.lock` may remain after exit. Its presence alone does not mean a scan is running. Do not remove the lock or database files while scanning. The journal contains book content and uses additional disk space. Preview and upgrade outputs have separate journals. A different source path, source timestamp, size, recognition policy, rendering settings or chunk origin can require fresh OCR.

## Optional Docker staging

Direct HTTP works without SSH or a mount. For pre-upload, set Compose `OCR_DATA_DIR=/srv/ocr/input` and `OCR_MOUNT_PATH=/data`. The SSH user needs write access on the host and the gateway user needs read and directory traversal access inside the mount. Use a dedicated input directory.

~~~powershell
uv run python preupload.py ./source_books --nodes "gpu=http://127.0.0.1:8080" --remote-root /srv/ocr/input --gateway-root /data
~~~

Pre-upload defaults to quality. Add `--mode balanced` or `--mode economy` to skip local candidates before rendering. Precheck and high-resolution overrides can keep pages in the upload. Scanning independently verifies the required page set and uses direct transfer if staging is incomplete. On a transient staged-node failure with another configured node and retries available, the client can resend JPEG bytes. Use the same root mapping on all nodes in one invocation. Omit `--gateway-root` for a native gateway sharing the SSH filesystem. Re-run pre-upload after changing mounts. Markers without a gateway path are ignored. Old remote generations are left untouched. Check `stagedBatches` and `stageFallbackBatches` in the bandwidth report to distinguish mount hits and direct retries.

## Layout
- `src/book_quality/` — offline full-page PDF inspector (`PyMuPDF` + `NumPy`), rule engine, SQLite state store (`scan_state.db`), Markdown/JSON reports, and `book-quality` CLI.
- `splitter.py` — TOC- and layout-aware PDF chunk planner (`plan_semantic_chunks`).
- `preupload.py` — parallel JPEG renderer + atomic `tar | ssh` uploader to AutoDL NVMe (`output/_staged/`).
- `ocr_client.py` — `AutoDlOcrClient` (`/layout-parsing` load balancer, local RGB figure cropping, quality evaluation, `merge_chunk_results`).
- `main.py` — batch orchestrator with manifest/SQLite resume, `--watch`, multi-node balancing, and `--pages` preview isolation.
- `db.py` — runtime SQLite helpers, `sync_book_scan_state`, `book_quality_alerts`, and low-quality page index export.

## Quick Start

```powershell
# 1. Sync environment
uv sync

# 2. Local full-page quality check & build scan_state.db
uv run book-quality run ./source_books --workers 8

# 3. Inspect flagged books or render preview PNGs
uv run book-quality status
uv run book-quality list --flagged
uv run book-quality preview 1

# 4. (Optional) Pre-render & stream JPEGs to AutoDL nodes
uv run python preupload.py ./source_books --db scan_state.db `
  --nodes "autodl-ocr=http://127.0.0.1:8080,autodl-ocr-2=http://127.0.0.1:8081" --watch

# 5. Scan books against AutoDL cluster
uv run python main.py ./source_books --db scan_state.db `
  --base-url "http://127.0.0.1:8080,http://127.0.0.1:8081" `
  --book-workers 4 --chunk-workers 4 --watch
```

## Notes
- Charts (`useChartRecognition`) and seals (`useSealRecognition`) are always forced off (`FORCED_DISABLED_OPTIONS`).
- Keep DPI/long-edge math consistent via `book_quality.config.compute_effective_dpi` (normal long edge `1500–1800 px`, enhanced `1800–2200 px`, clamped `12–6000 DPI`).
- Do not call PyMuPDF concurrently across threads without `splitter.PYMUPDF_LOCK`.

## Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
