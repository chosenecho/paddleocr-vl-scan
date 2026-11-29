from __future__ import annotations

import argparse
from collections import deque
import io
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

import pymupdf

from scan_core.fingerprints import file_fingerprint
from scan_core.rendering import compute_effective_dpi
from scan_core.sqlite_db import connect
from scan_core.staging import (StageStore, load_stage, remote_command,
                               stage_render_fingerprint, RENDER_RULE_VERSION)


def _resolve_ssh_bin() -> str:
    if os.name == "nt":
        git_ssh = r"C:\Program Files\Git\usr\bin\ssh.exe"
        if os.path.exists(git_ssh):
            return git_ssh
    return shutil.which("ssh") or "ssh"


def _compute_effective_dpi(
    page: pymupdf.Page,
    target_dpi: int,
    max_long_edge: int,
    min_long_edge: int = 1500,
) -> int:
    rect = page.rect
    return compute_effective_dpi(rect.width, rect.height, target_dpi, max_long_edge, min_long_edge)


def _load_books_to_stage(
    db_path: Path,
    target_dir: Path,
    *,
    statuses: tuple[str, ...],
    book_id: int | None = None,
) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        conn.execute('BEGIN')  # Book provenance and sampled-page flags share one read snapshot.
        placeholders = ",".join("?" for _ in statuses)
        rows = conn.execute(
            f"""
            SELECT id, file_name, file_path, status, page_count, file_size_bytes, min_pixels,
                   source_fingerprint, precheck_policy_fingerprint, input_changed
            FROM books
            WHERE file_ext = '.pdf' AND status IN ({placeholders})
              AND (? IS NULL OR id=?)
            ORDER BY CASE WHEN status = 'scanning' THEN 0 WHEN status = 'pending' THEN 1 WHEN status = 'failed' THEN 2 ELSE 3 END, id ASC
            """,
            (*statuses, book_id, book_id),
        ).fetchall()

        # Fetch per-page low-DPI flags so pre-uploaded JPEGs match AutoDlOcrClient's 180 DPI boost
        hi_res_pages_by_book: dict[int, set[int]] = {}
        try:
            pq_rows = conn.execute(
                """
                SELECT book_id, page_number
                FROM book_sampled_pages
                WHERE effective_dpi IS NOT NULL AND effective_dpi < 120.0
                """
            ).fetchall()
            for r in pq_rows:
                hi_res_pages_by_book.setdefault(int(r["book_id"]), set()).add(int(r["page_number"]))
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    target_resolved = target_dir.resolve()
    books: list[dict[str, Any]] = []
    for r in rows:
        p = Path(r["file_path"])
        if not p.exists():
            continue
        rp = p.resolve()
        if target_resolved not in rp.parents and rp.parent != target_resolved:
            continue
        bid = int(r["id"])
        reason = None
        source_fp = None
        if not r['precheck_policy_fingerprint']:
            reason = '缺少预检策略指纹'
        elif r['input_changed']:
            reason = '来源已标记变更'
        elif not r['source_fingerprint']:
            reason = '缺少预检来源指纹'
        else:
            try:
                source_fp = file_fingerprint(p)
                if source_fp != r['source_fingerprint']:
                    reason = '当前内容与预检来源指纹不一致'
            except (OSError, RuntimeError) as exc:
                reason = f'来源读取失败: {exc}'
        if reason:
            print(f'[预上传等待预检] B{bid:03d}: {reason}', flush=True)
            continue
        books.append(
            {
                "bookId": bid,
                "sourceFingerprint": source_fp,
                "fileName": r["file_name"],
                "filePath": p,
                "status": r["status"],
                "pageCount": int(r["page_count"] or 0),
                "fileSizeBytes": int(r["file_size_bytes"] or 0),
                "bookMinPixels": r["min_pixels"] is not None,
                "hiResPages": hi_res_pages_by_book.get(bid, set()),
            }
        )
    return books


def _is_book_done(db_path: Path, book_id: int) -> bool:
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT status FROM books WHERE id = ?", (book_id,)).fetchone()
        return bool(row and row[0] == "done")
    finally:
        conn.close()


def _get_pdf_page_count(pdf_path_str: str) -> int:
    doc = pymupdf.open(pdf_path_str)
    try:
        return len(doc)
    finally:
        doc.close()


def _render_range(
    pdf_path: str | Path,
    page_indices: list[int],
    hi_res_pages: set[int],
    book_hi_res: bool,
    render_dpi: int,
    max_long_edge: int,
    jpeg_quality: int,
    grayscale: bool,
) -> list[tuple[int, bytes, int, int]]:
    cs = pymupdf.csGRAY if grayscale else pymupdf.csRGB
    out: list[tuple[int, bytes, int, int]] = []
    doc = pymupdf.open(str(pdf_path))
    try:
        for idx in page_indices:
            pnum = idx + 1
            hi = book_hi_res or (pnum in hi_res_pages)
            t_dpi = max(render_dpi, 180) if hi else render_dpi
            m_edge = max(max_long_edge, 2200) if hi else max_long_edge
            min_edge = 1800 if hi else 1500
            page = doc[idx]
            eff_dpi = _compute_effective_dpi(page, t_dpi, m_edge, min_edge)
            pix = page.get_pixmap(dpi=eff_dpi, colorspace=cs, alpha=False)
            out.append((pnum, pix.tobytes("jpeg", jpg_quality=jpeg_quality), pix.width, pix.height))
    finally:
        doc.close()
    return out


class _RenderPool:
    """Process-isolated PyMuPDF render pool (libmupdf is not thread-safe across threads)."""

    def __init__(self, max_workers: int) -> None:
        self._max_workers = max(1, max_workers)
        self._lock = threading.Lock()
        self._pool: ProcessPoolExecutor | None = None

    def _get_pool(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(max_workers=self._max_workers)
            return self._pool

    def reset(self, failed_pool: ProcessPoolExecutor | None = None) -> None:
        with self._lock:
            if failed_pool is not None and self._pool is not failed_pool:
                return
            old = self._pool
            self._pool = None
        if old is not None:
            try:
                old.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def submit(self, fn: Any, *args: Any) -> tuple[ProcessPoolExecutor, Any]:
        pool = self._get_pool()
        try:
            return pool, pool.submit(fn, *args)
        except BrokenProcessPool:
            self.reset(pool)
            pool = self._get_pool()
            return pool, pool.submit(fn, *args)

    def shutdown(self) -> None:
        with self._lock:
            old = self._pool
            self._pool = None
        if old is not None:
            try:
                old.shutdown(wait=True, cancel_futures=True)
            except Exception:
                pass


def _stage_one_book(
    book: dict[str, Any],
    *,
    ssh_host: str,
    endpoint: str,
    remote_root: str,
    stage_dir: Path,
    render_dpi: int,
    max_long_edge: int,
    jpeg_quality: int,
    grayscale: bool,
    render_workers: int,
    render_pool: _RenderPool,
    stage_store: StageStore,
    claim: dict[str, Any],
) -> dict[str, Any]:
    t0 = time.monotonic()
    bid = book["bookId"]
    pdf_path: Path = book["filePath"]
    pdf_path_str = str(pdf_path)
    remote_dir = claim['remote_dir']

    pool_ref, count_fut = render_pool.submit(_get_pdf_page_count, pdf_path_str)
    try:
        total_pages = int(count_fut.result())
    except BrokenProcessPool:
        render_pool.reset(pool_ref)
        raise

    # Slice into small batches so multi-threaded rendering pipelines smoothly into the SSH tar stream
    batch_sz = 12
    page_batches = [list(range(i, min(i + batch_sz, total_pages))) for i in range(0, total_pages, batch_sz)]

    remote_cmd = remote_command(remote_dir)
    proc = subprocess.Popen(
        [
            _resolve_ssh_bin(),
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            ssh_host,
            remote_cmd,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None

    dims: dict[str, list[int]] = {}
    total_bytes = 0
    pending_futs: deque[tuple[ProcessPoolExecutor, Any]] = deque()
    inflight_limit = max(2, render_workers * 2)
    batch_iter = iter(page_batches)

    def _fill_window() -> None:
        while len(pending_futs) < inflight_limit:
            pb = next(batch_iter, None)
            if pb is None:
                break
            pending_futs.append(
                render_pool.submit(
                    _render_range,
                    pdf_path_str,
                    pb,
                    book["hiResPages"],
                    book["bookMinPixels"],
                    render_dpi,
                    max_long_edge,
                    jpeg_quality,
                    grayscale,
                )
            )

    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
            _fill_window()
            while pending_futs:
                pool_ref, fut = pending_futs.popleft()
                try:
                    batch_res = fut.result()
                except BrokenProcessPool:
                    render_pool.reset(pool_ref)
                    raise
                _fill_window()
                for pnum, jpg_bytes, w, h in batch_res:
                    info = tarfile.TarInfo(name=f"p{pnum:04d}.jpg")
                    info.size = len(jpg_bytes)
                    info.mtime = int(time.time())
                    tf.addfile(info, io.BytesIO(jpg_bytes))
                    dims[str(pnum)] = [w, h]
                    total_bytes += len(jpg_bytes)
        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ssh tar upload failed (rc={rc}): {stderr_out.strip()[:300]}")
    except Exception:
        for _, fut in pending_futs:
            fut.cancel()
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        raise

    meta = {
        "bookId": bid,
        "fileName": book["fileName"],
        "sshHost": ssh_host,
        "endpoint": endpoint.rstrip("/"),
        "remoteDir": remote_dir,
        "pageCount": total_pages,
        "uploadBytes": total_bytes,
        "renderDpi": render_dpi,
        "maxLongEdge": max_long_edge,
        "hiResPages": sorted(book['hiResPages']),
        "bookMinPixels": bool(book['bookMinPixels']),
        "renderRuleVersion": RENDER_RULE_VERSION,
        "jpegQuality": jpeg_quality,
        "grayscale": grayscale,
        "stagedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dims": dims,
    }
    # Validate the input snapshot again before publishing anything consumable.
    if file_fingerprint(pdf_path) != claim['source_fingerprint']:
        raise RuntimeError('source changed during staging')
    stage_store.ready(claim, meta)

    elapsed = max(0.01, time.monotonic() - t0)
    return {
        "bookId": bid,
        "pages": total_pages,
        "uploadBytes": total_bytes,
        "rawBytes": book["fileSizeBytes"],
        "elapsedSec": elapsed,
        "mbPerSec": (total_bytes / 1024 / 1024) / elapsed,
        "sshHost": ssh_host,
    }


def _parse_nodes(raw: str) -> list[tuple[str, str]]:
    nodes: list[tuple[str, str]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"Invalid node spec {part!r}; expected ssh_host=http://127.0.0.1:PORT")
        ssh_host, endpoint = part.split("=", 1)
        nodes.append((ssh_host.strip(), endpoint.strip().rstrip("/")))
    if not nodes:
        raise ValueError("No valid nodes specified")
    return nodes


def main() -> int:
    parser = argparse.ArgumentParser(
        description="持续并行预上传工具：本地渲染压缩 JPEG 并通过二进制 tar|ssh 流水线预存至多台 AutoDL NVMe"
    )
    parser.add_argument("target", help="书籍文件夹路径")
    parser.add_argument("--db", default="scan_state.db", help="SQLite 状态库路径")
    parser.add_argument(
        "--nodes",
        default="autodl-ocr=http://127.0.0.1:8080,autodl-ocr-2=http://127.0.0.1:8081",
        help="逗号分隔的 sshHost=endpoint 列表",
    )
    parser.add_argument("--remote-root", default="/root/autodl-tmp/scan_stage", help="远端暂存根目录")
    parser.add_argument("--stage-dir", default="output/_staged", help="本地暂存索引目录")
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-long-edge", type=int, default=1800)
    parser.add_argument("--jpeg-quality", type=int, default=75)
    parser.add_argument("--render-color", action="store_true")
    parser.add_argument("--render-workers", type=int, default=4, help="每个上传线程内部的 PyMuPDF 渲染并发数")
    parser.add_argument("--max-staged-per-node", type=int, default=25, help="单节点最大未消费暂存书数（防止占满磁盘）")
    parser.add_argument("--include-scanning", action="store_true", help="也包含 status=scanning 的书（默认优先 pending/failed）")
    parser.add_argument("--watch", action="store_true", help="持续监听 DB 新增的待扫书籍（配合 book-quality 并发质检）")
    parser.add_argument("--watch-poll-sec", type=float, default=15.0, help="--watch 轮询间隔秒数（默认 15s）")
    parser.add_argument("--watch-idle-sec", type=float, default=600.0, help="--watch 连续无新书退出等待秒数（默认 600s）")
    args = parser.parse_args()

    nodes = _parse_nodes(args.nodes)
    db_path = Path(args.db)
    target_dir = Path(args.target)
    stage_dir = Path(args.stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    statuses = ("pending", "failed", "scanning") if args.include_scanning else ("pending", "failed")
    node_queues: dict[str, queue.Queue[dict[str, Any]]] = {h: queue.Queue() for h, _ in nodes}
    node_pages: dict[str, int] = {h: 0 for h, _ in nodes}
    enqueued_ids: set[int] = set()  # queued or inflight only, never a permanent seen set
    queue_lock = threading.Lock()
    stage_store = StageStore(db_path)
    feeder_done = threading.Event()
    total_enqueued = 0

    def _enqueue_new_books() -> int:
        nonlocal total_enqueued
        books = _load_books_to_stage(db_path, target_dir, statuses=statuses)
        added = 0
        for b in books:
            bid = b["bookId"]
            with queue_lock:
                if bid in enqueued_ids:
                    continue
            b['renderFingerprint'] = stage_render_fingerprint(
                render_dpi=args.render_dpi, max_long_edge=args.max_long_edge,
                jpeg_quality=args.jpeg_quality, grayscale=not args.render_color,
                hi_res_pages=b['hiResPages'], book_min_pixels=b['bookMinPixels'],
            )
            with queue_lock:
                if bid in enqueued_ids:
                    continue
                best_host = min(node_pages, key=lambda h: node_pages[h])
                if not stage_store.needs_upload(stage_dir, bid, b['sourceFingerprint'],
                                                b['renderFingerprint'], [ep for _, ep in nodes]):
                    continue
                enqueued_ids.add(bid)
                node_queues[best_host].put(b)
                node_pages[best_host] += max(1, b['pageCount'])
                added += 1
                total_enqueued += 1
        return added

    initial_added = _enqueue_new_books()
    print(
        f"[预上传启动] 节点={len(nodes)} ({', '.join(h for h, _ in nodes)}) | "
        f"首批待上传={initial_added} 本 ({sum(node_pages.values())} 页) | watch={args.watch} | "
        f"remote={args.remote_root}",
        flush=True,
    )
    for h, _ in nodes:
        print(f"  -> {h}: 初始分配 {node_queues[h].qsize()} 本 ({node_pages[h]} 页)", flush=True)

    if not args.watch:
        feeder_done.set()
        if initial_added == 0:
            print("[预上传结束] 没有可上传任务；等待预检的书籍及原因见上方记录。", flush=True)
            return 0
    else:
        def _feeder() -> None:
            last_new_ts = time.monotonic()
            while True:
                time.sleep(max(3.0, args.watch_poll_sec))
                try:
                    n_new = _enqueue_new_books()
                except Exception as exc:
                    print(f"[预上传监听告警] 查询 DB 失败: {exc}", flush=True)
                    n_new = 0
                if n_new > 0:
                    last_new_ts = time.monotonic()
                    print(
                        f"[预上传监听] 发现新增待扫书 +{n_new} 本（累计入队 {total_enqueued} 本）",
                        flush=True,
                    )
                elif (
                    not enqueued_ids
                    and (time.monotonic() - last_new_ts) >= args.watch_idle_sec
                ):
                    feeder_done.set()
                    return

        threading.Thread(target=_feeder, name="preup-feeder", daemon=True).start()

    lock = threading.Lock()
    done_cnt = 0
    fail_cnt = 0
    total_up_bytes = 0
    total_raw_bytes = 0
    t_all = time.monotonic()
    pool_workers = max(2, min(6, max(1, args.render_workers) * len(nodes)))
    render_pool = _RenderPool(max_workers=pool_workers)

    def _count_staged_for_host(ssh_host: str) -> int:
        cnt = 0
        for p in stage_dir.glob("book_*.json"):
            try:
                bid = int(p.stem.split('_', 1)[1])
                marker = load_stage(stage_dir, bid)
                if marker and marker.get('sshHost') == ssh_host:
                    cnt += 1
            except Exception:
                pass
        return cnt

    def _worker(ssh_host: str, endpoint: str) -> None:
        nonlocal done_cnt, fail_cnt, total_up_bytes, total_raw_bytes
        q = node_queues[ssh_host]
        while True:
            try:
                book = q.get(timeout=2.0)
            except queue.Empty:
                if feeder_done.is_set():
                    break
                continue

            bid = book["bookId"]
            claim = None
            heartbeat_stop = threading.Event()
            heartbeat_thread = None
            try:
                if _is_book_done(db_path, bid):
                    continue
                while args.max_staged_per_node > 0 and _count_staged_for_host(ssh_host) >= args.max_staged_per_node:
                    time.sleep(5.0)
                    if _is_book_done(db_path, bid):
                        break
                if _is_book_done(db_path, bid):
                    continue
                # Queue waits can outlive a recheck or source replacement. Reload the
                # path, provenance and page flags together immediately before claiming.
                current = _load_books_to_stage(db_path, target_dir, statuses=statuses, book_id=bid)
                if not current:
                    continue
                fresh = current[0]
                fresh['renderFingerprint'] = stage_render_fingerprint(
                    render_dpi=args.render_dpi, max_long_edge=args.max_long_edge,
                    jpeg_quality=args.jpeg_quality, grayscale=not args.render_color,
                    hi_res_pages=fresh['hiResPages'], book_min_pixels=fresh['bookMinPixels'])
                queued_pages = book['pageCount']
                book = {**fresh, 'pageCount': queued_pages}  # Preserve queue accounting.
                claim = stage_store.claim(bid, book['sourceFingerprint'], book['renderFingerprint'],
                                          endpoint, args.remote_root, stage_dir, ssh_host=ssh_host)
                if claim is None:
                    continue

                def heartbeat(stage_claim=claim, stop=heartbeat_stop) -> None:
                    while not stop.wait(20):
                        try:
                            if not stage_store.renew_lease(stage_claim):
                                return
                        except Exception:
                            return  # ready() rejects expired/lost ownership even after heartbeat failure.

                heartbeat_thread = threading.Thread(target=heartbeat, name=f'stage-lease-{bid}', daemon=True)
                heartbeat_thread.start()
                info = _stage_one_book(
                    book, ssh_host=ssh_host, endpoint=endpoint,
                    remote_root=args.remote_root, stage_dir=stage_dir,
                    render_dpi=args.render_dpi, max_long_edge=args.max_long_edge,
                    jpeg_quality=args.jpeg_quality, grayscale=not args.render_color,
                    render_workers=args.render_workers, render_pool=render_pool,
                    stage_store=stage_store, claim=claim,
                )
                with lock:
                    done_cnt += 1
                    total_up_bytes += info['uploadBytes']
                    total_raw_bytes += info['rawBytes']
                print(f"[预上传完成] B{bid:03d} -> {ssh_host} | {info['pages']}页 | {book['fileName'][:36]}", flush=True)
            except Exception as exc:
                if claim is not None:
                    stage_store.fail(claim, str(exc))
                with lock:
                    fail_cnt += 1
                print(f"[预上传失败] B{bid:03d} -> {ssh_host}: {exc}", file=sys.stderr, flush=True)
            finally:
                heartbeat_stop.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=2)
                with queue_lock:
                    enqueued_ids.discard(bid)
                    node_pages[ssh_host] = max(0, node_pages[ssh_host] - max(1, book['pageCount']))
                q.task_done()

    threads = [
        threading.Thread(target=_worker, args=(h, ep), name=f"preup-{h}", daemon=False)
        for h, ep in nodes
    ]
    try:
        for th in threads:
            th.start()
        for th in threads:
            th.join()
    finally:
        render_pool.shutdown()

    dt = max(0.1, time.monotonic() - t_all)
    print(
        f"\n[预上传结束] 成功={done_cnt} 失败={fail_cnt} | "
        f"总上传={total_up_bytes/1024/1024/1024:.2f}GB (原PDF {total_raw_bytes/1024/1024/1024:.2f}GB) | "
        f"耗时={dt:.1f}s (均速 {total_up_bytes/1024/1024/dt:.2f}MB/s)",
        flush=True,
    )
    return 0 if fail_cnt == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
