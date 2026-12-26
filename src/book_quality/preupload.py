from __future__ import annotations

import argparse
from collections import deque
import io
import json
import posixpath
import re
import queue
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

import pymupdf

from book_quality.config import compute_effective_dpi
from book_quality.store import connect
from book_quality.routing import add_mode_arguments, inspect_page, precheck_exclusions, resolve_route
from book_quality.db import get_book_ocr_profile

RENDER_RULE_VERSION = 1


def _resolve_ssh_bin() -> str:
    return shutil.which("ssh") or "ssh"


def _compute_effective_dpi(
    page: pymupdf.Page,
    target_dpi: int,
    max_long_edge: int,
    min_long_edge: int = 1500,
) -> int:
    rect = page.rect
    return compute_effective_dpi(rect.width, rect.height, target_dpi, max_long_edge, min_long_edge)


def _stage_marker_path(stage_dir: Path, book_id: int) -> Path:
    return stage_dir / f"book_{book_id:03d}.json"


def _stage_root(value: str) -> str:
    if (not isinstance(value, str) or not value.startswith("/") or ".." in value.split("/")
            or any(ord(c) < 32 or c == chr(92) for c in value)):
        raise ValueError("Expected an absolute POSIX staging directory without traversal")
    root = posixpath.normpath("/" + value.lstrip("/"))
    if root == "/":
        raise ValueError("Use a dedicated staging directory")
    return root


def _remote_book_dir(remote_root: str, book_id: int) -> str:
    return posixpath.join(_stage_root(remote_root), f"book_{book_id:03d}_{uuid.uuid4().hex}")


def _stage_paths(remote: str, gateway_root: str) -> dict[str, str]:
    return {"remoteDir": remote, "gatewayDir": posixpath.join(_stage_root(gateway_root), posixpath.basename(remote))}


def valid_stage_paths(meta: dict, bid: int) -> bool:
    remote, gateway = meta.get("remoteDir"), meta.get("gatewayDir")
    try:
        return (isinstance(remote, str) and isinstance(gateway, str)
                and bool(re.fullmatch(rf"book_{bid:03d}_[0-9a-f]{{32}}", posixpath.basename(remote)))
                and _stage_root(posixpath.dirname(remote)) == posixpath.dirname(remote)
                and gateway == _stage_paths(remote, posixpath.dirname(gateway))["gatewayDir"])
    except ValueError:
        return False


def _remote_swap_cmd(remote_dir: str) -> str:
    """Extract a streamed tar into a temp dir on the remote NVMe and swap atomically."""
    q_dir = shlex.quote(remote_dir)
    q_tmp = shlex.quote(f"{remote_dir}.tmp")
    parent = shlex.quote(posixpath.dirname(remote_dir))
    return (
        f"set -e; mkdir -p {parent}; mkdir {q_tmp}; "
        f"tar -xf - -C {q_tmp}; mv -T {q_tmp} {q_dir}"
    )


def _render_config(
    *,
    render_dpi: int,
    max_long_edge: int,
    jpeg_quality: int,
    grayscale: bool,
    hi_res_pages: set[int] | list[int],
    book_min_pixels: bool,
    routing: str = "full",
) -> dict[str, Any]:
    return {
        "renderRuleVersion": RENDER_RULE_VERSION,
        "routing": routing,
        "renderDpi": int(render_dpi),
        "maxLongEdge": int(max_long_edge),
        "jpegQuality": int(jpeg_quality),
        "grayscale": bool(grayscale),
        "hiResPages": sorted(int(p) for p in hi_res_pages),
        "bookMinPixels": bool(book_min_pixels),
    }


def _load_books_to_stage(
    db_path: Path,
    target_dir: Path,
    *,
    statuses: tuple[str, ...],
    book_id: int | None = None,
) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        placeholders = ",".join("?" for _ in statuses)
        rows = conn.execute(
            f"""
            SELECT id, file_name, file_path, status, page_count, file_size_bytes, file_mtime_ns, min_pixels
            FROM books
            WHERE file_ext = '.pdf' AND status IN ({placeholders})
              AND (? IS NULL OR id = ?)
            ORDER BY CASE WHEN status = 'scanning' THEN 0 WHEN status = 'pending' THEN 1 WHEN status = 'failed' THEN 2 ELSE 3 END, id ASC
            """,
            (*statuses, book_id, book_id),
        ).fetchall()

        hi_res_pages_by_book: dict[int, set[int]] = {}
        try:
            for r in conn.execute(
                "SELECT book_id, page_number FROM book_sampled_pages WHERE effective_dpi IS NOT NULL AND effective_dpi < 120.0"
            ).fetchall():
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
        try:
            st = p.stat()
        except OSError:
            continue
        if (st.st_size, st.st_mtime_ns) != (r["file_size_bytes"], r["file_mtime_ns"]):
            continue  # changed since preflight
        bid = int(r["id"])
        books.append(
            {
                "bookId": bid,
                "fileName": r["file_name"],
                "filePath": p,
                "status": r["status"],
                "pageCount": int(r["page_count"] or 0),
                "fileSizeBytes": int(st.st_size),
                "fileMtimeNs": int(st.st_mtime_ns),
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


def _needs_upload(
    stage_dir: Path,
    book: dict[str, Any],
    render_cfg: dict[str, Any],
    nodes: dict[str, str],
    remote_root: str,
    gateway_root: str,
) -> bool:
    marker_path = _stage_marker_path(stage_dir, int(book["bookId"]))
    if not marker_path.is_file():
        return True
    try:
        meta = json.loads(marker_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    return not (
        isinstance(meta, dict)
        and meta.get("bookId") == book["bookId"]
        and all(meta.get(k) == book[k] for k in ("fileSizeBytes", "fileMtimeNs"))
        and all(meta.get(k) == value for k, value in render_cfg.items())
        and isinstance(meta.get("sshHost"), str)
        and nodes.get(meta["sshHost"]) == meta.get("endpoint") and bool(meta.get("endpoint"))
        and valid_stage_paths(meta, book["bookId"])
        and posixpath.dirname(meta["remoteDir"]) == remote_root
        and posixpath.dirname(meta["gatewayDir"]) == gateway_root
    )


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
    routing: str = "full",
    blocked: set[int] | None = None,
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
            if routing in {"hybrid", "economy"} and not hi and not (blocked and pnum in blocked):
                from book_quality.ocr_client import _detect_repetition_loop
                try:
                    reason, text = inspect_page(page, _detect_repetition_loop)
                except (RuntimeError, ValueError, TypeError, KeyError, IndexError, OverflowError):
                    text = None
                if text is not None and (reason != "short_prose" or routing == "economy"):
                    continue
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
    gateway_root: str,
    stage_dir: Path,
    render_dpi: int,
    max_long_edge: int,
    jpeg_quality: int,
    grayscale: bool,
    render_workers: int,
    render_pool: _RenderPool,
    routing: str = "full",
    blocked: set[int] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    bid = int(book["bookId"])
    pdf_path: Path = book["filePath"]
    pdf_path_str = str(pdf_path)
    remote_dir = _remote_book_dir(remote_root, bid)

    pool_ref, count_fut = render_pool.submit(_get_pdf_page_count, pdf_path_str)
    try:
        total_pages = int(count_fut.result())
    except BrokenProcessPool:
        render_pool.reset(pool_ref)
        raise

    batch_sz = 12
    page_batches = [list(range(i, min(i + batch_sz, total_pages))) for i in range(0, total_pages, batch_sz)]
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
            _remote_swap_cmd(remote_dir),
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
                    routing,
                    blocked,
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

    st_now = pdf_path.stat()
    if st_now.st_size != book["fileSizeBytes"] or st_now.st_mtime_ns != book["fileMtimeNs"]:
        raise RuntimeError(f"source file modified during staging: {pdf_path}")

    meta = {
        "bookId": bid,
        "fileName": book["fileName"],
        "fileSizeBytes": book["fileSizeBytes"],
        "fileMtimeNs": book["fileMtimeNs"],
        "sshHost": ssh_host,
        "endpoint": endpoint.rstrip("/"),
        **_stage_paths(remote_dir, gateway_root),
        "pageCount": total_pages,
        "uploadBytes": total_bytes,
        "stagedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dims": dims,
        **_render_config(
            render_dpi=render_dpi,
            max_long_edge=max_long_edge,
            jpeg_quality=jpeg_quality,
            grayscale=grayscale,
            hi_res_pages=book["hiResPages"],
            book_min_pixels=book["bookMinPixels"],
            routing=routing,
        ),
    }
    marker = _stage_marker_path(stage_dir, bid)
    tmp_marker = marker.with_suffix(f".{uuid.uuid4().hex}.tmp")
    tmp_marker.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_marker.replace(marker)

    elapsed = max(0.01, time.monotonic() - t0)
    return {
        "bookId": bid,
        "pages": total_pages,
        "sent": len(dims),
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


def main(argv=None, default_mode=None, require_nodes=False) -> int:
    parser = argparse.ArgumentParser(
        description="持续并行预上传工具：本地渲染压缩 JPEG 并通过 tar|ssh 预存至 AutoDL NVMe"
    )
    parser.add_argument("target", help="书籍文件夹路径")
    parser.add_argument("--db", default="scan_state.db", help="SQLite 状态库路径")
    parser.add_argument(
        "--nodes", required=require_nodes,
        default="autodl-ocr=http://127.0.0.1:8080,autodl-ocr-2=http://127.0.0.1:8081",
        help="逗号分隔的 sshHost=endpoint 列表",
    )
    parser.add_argument("--remote-root", default="/root/autodl-tmp/scan_stage", help="远端暂存根目录")
    parser.add_argument("--gateway-root", help="网关可见的暂存根目录，Docker 通常为 /data，默认同 --remote-root")
    parser.add_argument("--stage-dir", default="output/_staged", help="本地暂存索引目录")
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-long-edge", type=int, default=1800)
    parser.add_argument("--jpeg-quality", type=int, default=75)
    parser.add_argument("--render-color", action="store_true")
    parser.add_argument("--render-workers", type=int, default=4, help="每个上传线程内部的 PyMuPDF 渲染并发数")
    parser.add_argument("--max-staged-per-node", type=int, default=25, help="单节点最大未消费暂存书数")
    parser.add_argument("--include-scanning", action="store_true", help="也包含 status=scanning 的书")
    parser.add_argument("--watch", action="store_true", help="持续监听 DB 新增待扫书籍")
    parser.add_argument("--watch-poll-sec", type=float, default=15.0)
    parser.add_argument("--watch-idle-sec", type=float, default=600.0)
    add_mode_arguments(parser)
    args = parser.parse_args(argv)
    if not args.routing and not args.mode:
        args.mode = default_mode
    routing = resolve_route(args)

    nodes = _parse_nodes(args.nodes)
    try:
        args.remote_root = _stage_root(args.remote_root)
        args.gateway_root = _stage_root(args.remote_root if args.gateway_root is None else args.gateway_root)
    except ValueError as exc:
        parser.error(str(exc))
    endpoints = dict(nodes)
    db_path = Path(args.db)
    target_dir = Path(args.target)
    stage_dir = Path(args.stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    statuses = ("pending", "failed", "scanning") if args.include_scanning else ("pending", "failed")
    node_queues: dict[str, queue.Queue[dict[str, Any]]] = {h: queue.Queue() for h, _ in nodes}
    node_pages: dict[str, int] = {h: 0 for h, _ in nodes}
    enqueued_ids: set[int] = set()
    queue_lock = threading.Lock()
    feeder_done = threading.Event()
    total_enqueued = 0

    def _enqueue_new_books() -> int:
        nonlocal total_enqueued
        books = _load_books_to_stage(db_path, target_dir, statuses=statuses)
        added = 0
        for b in books:
            bid = b["bookId"]
            rcfg = _render_config(
                render_dpi=args.render_dpi,
                max_long_edge=args.max_long_edge,
                jpeg_quality=args.jpeg_quality,
                grayscale=not args.render_color,
                hi_res_pages=b["hiResPages"],
                book_min_pixels=b["bookMinPixels"],
                routing=routing,
            )
            with queue_lock:
                if bid in enqueued_ids:
                    continue
                if not _needs_upload(stage_dir, b, rcfg, endpoints, args.remote_root, args.gateway_root):
                    continue
                best_host = min(node_pages, key=lambda h: node_pages[h])
                enqueued_ids.add(bid)
                node_queues[best_host].put(b)
                node_pages[best_host] += max(1, b["pageCount"])
                added += 1
                total_enqueued += 1
        return added

    initial_added = _enqueue_new_books()
    print(
        f"[预上传启动] 节点={len(nodes)} ({', '.join(h for h, _ in nodes)}) | "
        f"首批待上传={initial_added} 本 ({sum(node_pages.values())} 页) | watch={args.watch} | remote={args.remote_root}",
        flush=True,
    )
    if not args.watch:
        feeder_done.set()
        if initial_added == 0:
            print("[预上传结束] 没有可上传任务。", flush=True)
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
                    print(f"[预上传监听] 新增 +{n_new} 本（累计 {total_enqueued} 本）", flush=True)
                elif not enqueued_ids and (time.monotonic() - last_new_ts) >= args.watch_idle_sec:
                    feeder_done.set()
                    return

        threading.Thread(target=_feeder, name="preup-feeder", daemon=True).start()

    lock = threading.Lock()
    done_cnt = 0
    fail_cnt = 0
    total_up_bytes = 0
    total_raw_bytes = 0
    t_all = time.monotonic()
    render_pool = _RenderPool(max_workers=max(2, min(6, max(1, args.render_workers) * len(nodes))))

    def _count_staged_for_host(ssh_host: str) -> int:
        cnt = 0
        for p in stage_dir.glob("book_*.json"):
            try:
                meta = json.loads(p.read_text(encoding="utf-8"))
                if (meta.get("sshHost") == ssh_host and meta.get("endpoint") == endpoints[ssh_host]
                        and valid_stage_paths(meta, int(meta["bookId"]))
                        and posixpath.dirname(meta["remoteDir"]) == args.remote_root
                        and posixpath.dirname(meta["gatewayDir"]) == args.gateway_root):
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
            try:
                while args.max_staged_per_node > 0 and _count_staged_for_host(ssh_host) >= args.max_staged_per_node:
                    if _is_book_done(db_path, bid):
                        break
                    time.sleep(5.0)
                if _is_book_done(db_path, bid):
                    continue
                fresh = _load_books_to_stage(db_path, target_dir, statuses=statuses, book_id=bid)
                if not fresh:
                    continue
                book_cur = {**fresh[0], "pageCount": book["pageCount"]}
                profile = get_book_ocr_profile(db_path, book_cur["fileName"]) if routing in {"hybrid", "economy"} else None
                info = _stage_one_book(
                    book_cur,
                    ssh_host=ssh_host,
                    endpoint=endpoint,
                    remote_root=args.remote_root,
                    gateway_root=args.gateway_root,
                    stage_dir=stage_dir,
                    render_dpi=args.render_dpi,
                    max_long_edge=args.max_long_edge,
                    jpeg_quality=args.jpeg_quality,
                    grayscale=not args.render_color,
                    render_workers=args.render_workers,
                    render_pool=render_pool,
                    routing=routing,
                    blocked=precheck_exclusions(profile, book_cur["pageCount"]),
                )
                with lock:
                    done_cnt += 1
                    total_up_bytes += info["uploadBytes"]
                    total_raw_bytes += info["rawBytes"]
                print(f"[预上传完成] B{bid:03d} -> {ssh_host} | {info['sent']}/{info['pages']}页 | {book['fileName'][:36]}", flush=True)
            except Exception as exc:
                with lock:
                    fail_cnt += 1
                print(f"[预上传失败] B{bid:03d} -> {ssh_host}: {exc}", file=sys.stderr, flush=True)
            finally:
                with queue_lock:
                    enqueued_ids.discard(bid)
                    node_pages[ssh_host] = max(0, node_pages[ssh_host] - max(1, book["pageCount"]))
                q.task_done()

    threads = [threading.Thread(target=_worker, args=(h, ep), name=f"preup-{h}") for h, ep in nodes]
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
