# 项目设计修改方案与实施记录

状态：实现完成，本地验证通过。共享 Module、扫描编排、暂存协议和发布恢复均已落地；真实 GPU、SSH 暂存和吞吐仍待环境联调。本文件记录实际 Interface、实现范围和验证边界。

目标：让来源内容、扫描运行、分块缓存和远端暂存有明确归属；保留现有命令入口与 CLI 参数。

## 1. 共享内部包

`src/scan_core/` 与 `src/book_quality/` 一起打包。NumPy 已声明为直接依赖，匹配本地质检的直接导入。

| Module | 已实现职责 |
| --- | --- |
| `models.py` | RunClaim、租约异常与 FORCED_DISABLED_OPTIONS 单一来源 |
| `sqlite_db.py` | 统一连接 PRAGMA、增量事务迁移和 schema 版本 |
| `fingerprints.py` | 文件内容 SHA-256、规范 JSON 配置指纹、有序计划指纹；读取期间变动检测 |
| `run_store.py` | full/preview 运行认领、续租与心跳、所有权校验、计划替换、完成和失败 |
| `staging.py` | 暂存版本与上传租约、v2 marker、失败退避、精确版本清理与持久重试 |
| `rendering.py` | 无 PDF 副作用的有效 DPI 计算 |
| `quality_retry.py` | 两类后端共用的纯质量补救与择优策略 |

`models.py` 当前以运行所有权及共享参数为核心；原方案中的 SourceFingerprint、PageGeometry、ChunkResult dataclass 未作为实施前提引入。现有两类 OCR Adapter 保留各自传输协议与兼容返回形式。

## 2. 数据协议

### Runtime schema

新增三张表：

- `schema_migrations`：version、applied_at。
- `scan_runs`：run_id、book_id、mode、来源/配置/计划指纹、status、owner_token、lease_expires_at、开始/完成时间、last_error、report_json。
- `stage_artifacts`：stage_id、book_id、来源/渲染指纹、endpoint、remote_dir、status、owner_token、lease_expires_at、marker_path、last_error、retry_after、updated_at。

业务表扩展：`books` 增加 source_fingerprint、precheck_policy_fingerprint、active_run_id、input_changed、output_provenance；`scan_chunks` 增加 run_id、cache_fingerprint；`scan_pages` 增加 run_id。当前运行的分块和逐页数据保留在业务表，历史产物保存在对应运行目录。

连接统一开启 foreign_keys、WAL、busy_timeout=30000 和 temp_store=MEMORY。迁移以事务或调用方事务内 savepoint 执行，版本重复运行可跳过；保留现有状态取值。

### 来源与缓存

来源以内容 SHA-256 识别，同名同大小和恢复 mtime 的文件替换也重新读取内容。配置以键排序规范 JSON 生成指纹，调用方纳入实际生效 OCR 参数、后端和渲染规则等结果相关字段；并发、日志路径等运行参数不参与结果身份。预检另外核对阈值、规则版本等策略指纹。

扫描先准备一次切分计划和实际 payload，再计算来源、配置、计划及分块缓存指纹。新输入、新配置或新计划使不匹配缓存失效；旧无指纹缓存重新生成。预检发现活动运行来源变化后标记 input_changed，扫描发布前再次核对内容。

### 暂存 v2 marker

公共索引为 `output/_staged/book_<id:03d>.json`，版本 marker 为 `output/_staged/stages/<stage_id>.json`。v2 在既有节点、远端目录、页数和 dims 字段上增加：

```json
{
  "schemaVersion": 2,
  "stageId": "<stage_id>",
  "sourceFingerprint": "<sha256-content>",
  "renderFingerprint": "<sha256-render-config>"
}
```

远端目录采用 `/root/autodl-tmp/scan_stage/b<id:03d>/<stage_id>`。读入时核对版本、身份及完整页尺寸，旧索引重新生成。原子写 marker 与 DB 状态之间的中断窗口由启动校验协调。

分块 manifest 使用 schemaVersion=2，包含 runId、sourceFingerprint、configFingerprint、planFingerprint；每条分块保存缓存指纹。

## 3. 扫描编排与发布

以下行为已按最终 `main.py` 和共享 Module 源码核对，并纳入本地回归：

1. DB 模式通过 `RunStore.claim_book(book_id, source_fingerprint, config_fingerprint, mode='full', force=False)` 认领。有效租约期间只有一个所有者；输入和配置匹配的中断运行可接管，force 创建新 run。
2. 心跳在网络推理期间续租；计划替换、分块提交、完成与失败校验 run_id、owner_token、租约和输入变更状态。新计划在短事务中清退计划外分块和逐页记录并重新统计。
3. 过程 IO 放在 `runs/<run_id>/attempts/<owner_token>/`。接管只从同一 run 的旧 attempt 复制身份匹配且 done 的缓存，避免旧所有者覆盖新所有者文件。
4. `--pages` 使用 preview 模式并认领书籍，写入 `previews/<run_id>/attempts/<owner_token>/`；结束释放认领，保留整书状态、根产物和暂存。已完成书也可局部试跑。
5. 根目录 `.publish.lock` 跨进程保护恢复、根产物安装、DB 提交及发布收尾；`.publish.json` 包含 run 和 owner，attempt 内 `.publish-backup`、`.publish-prepared` 支持回滚。merge 后及根产物安装后、完成 DB 前分别 hash 来源；变化时回滚。`RunStore.complete_book` 在同一 BEGIN IMMEDIATE 内替换完整 pages 并更新 books/scan_runs。提交后的清理、导出或收尾故障保留 done。文件系统与 SQLite 采用可恢复协议。
6. done 只有来源与实际配置一致才跳过。旧 done 的 output_provenance=legacy_unverified，保留产物并提示 force 重扫；当前来源 baseline 仅用于识别之后的变化，重扫成功才写 verified。目录首次队列包含 done 用于来源/实际配置比较；后续 watch 不反复 force done。done 跳过也恢复 journal 并补做清理。

## 4. 暂存生命周期与并发

预上传只使用可信预检来源/策略且无 input_changed 的快照，新来源或缺策略时等待预检；出队 claim 前重新读取书籍与页面快照。扫描按每 chunk 实际 minPixels 对应的逐页加强策略核对 render fingerprint，只消费匹配 chunk 的暂存，部分不匹配时该部分直传。

暂存状态：uploading → ready → cleanup_pending → cleaned；失败写 failed 和 retry_after，后续退避到期重建版本。上传心跳与过期租约控制竞争，删除公共索引、重置或进程重启后按实际状态重新发现任务，使用当前状态替代永久 ID 去重。

整书发布及完成提交后才请求清理；preview 保留暂存。清理核对 stage_id、来源、版本 marker、SSH 节点和允许路径，并校验远端 realpath；旧任务只清理自身版本，不删除新公共索引。失败保留 cleanup_pending、错误和下次重试时间。完成回收同源及本轮开始前旧代次，每代使用自己的来源指纹，保护本轮开始后准备的新来源代次；startup/watch 在后台限频重试。

OCR 每次真实 HTTP attempt 选定节点后同时取得 node semaphore 和全局 inflight semaphore，finally 释放；错误、换节点、backoff 和 staged fallback 先释放再重新申请。相同 semaphore 对象避免重复 acquire。Session 保持 thread-local，错误时关闭并重建；stats.requests 计真实 attempts，成功批次带宽汇总保留原口径。

## 5. 共用渲染与质量策略

渲染 Interface：`compute_effective_dpi(width_pt, height_pt, target_dpi, max_long_edge, min_long_edge=1500) -> int`。保留普通页 1500–1800 px、加强页 1800–2200 px 和 DPI 12–6000；整数 DPI 舍入可能造成边长小幅偏差。本地 RGB 裁图沿用识别图尺寸坐标与原有缩放规则。

PyMuPDF 多线程调用继续持有 splitter.PYMUPDF_LOCK，HTTP 位于锁外；预上传继续使用进程池。

质量 Interface：should_retry_repetition、repetition_retry_payload、quality_rank、is_better_quality。客户端至多补救一次，使用 repetitionPenalty=1.2、temperature=0.1；按 passed 优先、score 次优严格比较，同分或补救失败保留首次有效结果。现有 --no-auto-retry-repetition 同时适用于两个后端；强制关闭参数统一引用 models。

## 6. 验证与剩余验收

默认使用标准库 unittest、临时数据库、fake/mock HTTP 和真实小 PDF：

```bash
uv run python -m unittest discover -s tests -v
uv run python -m compileall -q main.py ocr_client.py preupload.py splitter.py db.py batch_quality.py src tests
```

主集成最终验证：77 项 unittest 全部通过，用时 22.005 秒。覆盖临时 SQLite、真实小 PDF + fake 后端、来源与配置失效、计划缩短、恢复/预览/租约竞争、共用质量补救、HTTP 双配额、暂存可信性和清理重试，以及发布故障回滚与 post-commit 故障保留 done。

`uv sync` 成功，安装后 book_quality、scan_core、NumPy 导入成功；全源码与 tests 的 compileall、main/preupload/db/book_quality 四个帮助入口均通过。真实 3 页 PDF 配合 loopback `/health` fixture 的 main `--dry-run` 通过，未创建输出。以上验证未连接真实 GPU 或 SSH 节点。

本地完成范围：

- [x] 内容/策略/实际配置/计划指纹、缓存恢复和计划替换。
- [x] preview、有效租约竞争、过期接管及旧所有者提交校验。
- [x] 发布日志和跨进程锁、来源二次校验、pages/book/run 事务完成及故障恢复。
- [x] done 首轮比较、watch 避免反复 force、跳过时恢复日志和补清理。
- [x] 暂存可信预检、chunk 渲染匹配、旧代次回收与持久清理重试。

待环境联调：

- [ ] 真实 SSH 上传、故障重启、远端版本清理与 watch 长时运行。
- [ ] 真实 GPU 小页码/整书推理和进程中断恢复。
- [ ] 混合节点吞吐与资源占用测量；本轮不声称已实测性能提升。

## 7. 迁移与回退

停止所有写入进程，先用 SQLite backup 保存一致数据库快照，并备份索引和已有输出；在副本上执行迁移与回归，再迁移正式数据库。旧 scanning 无运行归属时转为 pending，旧完成产物标为 legacy_unverified；迁移不清理远端数据。

从小书开始，依次验证局部、整书、中断恢复，再扩大批量队列。回退同时恢复旧代码与对应数据库、索引快照，保留新运行目录供核对。

本轮新增 CLI 参数为 0。更细的历史分块数据库查询和质量评分内部重组留待当前行为稳定后另行设计。
