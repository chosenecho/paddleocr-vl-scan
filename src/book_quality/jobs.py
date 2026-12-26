"""Latest local scan. The OS lock, not a PID, distinguishes a live writer."""
import argparse
from contextlib import chdir, contextmanager
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

from book_quality import scan_runtime
from book_quality.nodes import profile_path
from book_quality.page_journal import writer_lock


def home():
    return profile_path("all").resolve().parents[1]


def read_job(root):
    path = root / "job.json"
    if not path.exists():
        raise ValueError("No previous scan. Start with scan run PATH")
    return json.loads(path.read_text(encoding="utf8"))


def summary(data, elapsed):
    books = data["books"]
    counts = {state: sum(b["state"] == state for b in books.values())
              for state in ("done", "skipped", "failed", "running", "pending")}
    if data["state"] != "running":
        counts["pending"] += counts["running"]
        counts["running"] = 0
    finished = counts["done"] + counts["skipped"] + counts["failed"]
    progress = finished + sum(b.get("pages", 0) / b["total"] for b in books.values()
                              if b["state"] == "running" and b.get("total"))
    price = data["options"]["hourly_yuan"]
    live = data["state"] == "running"
    processed = sum(b.get("pages", 0) for b in books.values() if b["state"] in ("running", "done"))
    return dict(processedPages=processed, pagesPerMinute=round(processed * 60 / elapsed, 1) if elapsed else 0,
                state=data["state"], attempt=data["attempt"], total=len(books), **counts,
                elapsedSec=round(elapsed, 2),
                etaSec=round(elapsed * (len(books) - progress) / progress) if live and progress else None,
                estimatedYuan=round(elapsed * price / 3600, 6) if price is not None else None,
                active={p: b for p, b in books.items() if live and b["state"] == "running"},
                failures={p: b["error"] for p, b in books.items() if b["state"] == "failed"},
                metrics=data.get("metrics"))


def snapshot():
    root = home()
    data = read_job(root)
    if data["state"] == "running":
        try:
            with writer_lock(root):
                data = read_job(root)
                if data["state"] == "running":
                    data["state"] = "interrupted"
        except RuntimeError:
            pass
    elapsed = time.time() - data["started"] if data["state"] == "running" else data["elapsed"]
    result = summary(data, max(0, elapsed))
    return data, result


def status():
    data, result = snapshot()
    print(json.dumps(result, ensure_ascii=False))
    return data.get("exitCode", 130 if data["state"] == "interrupted" else 0)


class Job:
    def __init__(self, root, data):
        self.root = root
        self.data = data
        self.started = time.monotonic()
        self.last = 0
        self.lock = threading.Lock()
        self.seen = {}
        self.metrics = None
        self.cancel = root / ("cancel-" + data["id"])

    def check_cancel(self):
        if self.cancel.exists():
            raise KeyboardInterrupt

    def save(self, announce=False):
        now = time.monotonic()
        self.last = now
        self.data["elapsed"] = now - self.started
        scan_runtime._atomic_write_json(self.root / "job.json", self.data)
        if announce:
            info = summary(self.data, self.data["elapsed"])
            print("[scan]", json.dumps(info, ensure_ascii=False), flush=True)

    def queue(self, load):
        if self.data["queueLoaded"]:
            return [Path(p) for p in self.data["books"]]
        files = load()
        if selection := self.data.get("selection"):
            chosen = set(selection)
            files = [p for p in files if str(p.resolve()) in chosen]
            if len(files) != len(chosen):
                raise ValueError("选中书籍不在扫描队列，请检查路径、预检库和复核状态")
        self.extend(files)
        return files

    def extend(self, files):
        self.data["queueLoaded"] = True
        self.data["books"].update({str(p): {"state": "pending"} for p in files})
        self.save(True)

    def event(self, path, state, **values):
        if state == "running":
            self.check_cancel()
        with self.lock:
            key = str(path)
            previous = self.data["books"][key]
            self.data["books"][key] = dict(previous, state=state, **values)
            self.seen.pop(key, None)
            self.save(True)

    def plan(self, path, total):
        with self.lock:
            self.data["books"][str(path)].update(total=total, pages=0)
            self.save()

    def pages(self, path, numbers):
        self.check_cancel()
        with self.lock:
            key = str(path)
            seen = self.seen.setdefault(key, set())
            seen.update(numbers)
            book = self.data["books"][key]
            book["pages"] = min(len(seen), book["total"])
            if time.monotonic() - self.last >= 1:
                self.save(True)


@contextmanager
def origin(root, cwd):
    # Relative node profiles must still be looked up under the caller's config root.
    original = os.environ.get("SCAN_CONFIG_DIR")
    with chdir(cwd):
        if original:
            os.environ["SCAN_CONFIG_DIR"] = str(root)
        try:
            yield
        finally:
            if original:
                os.environ["SCAN_CONFIG_DIR"] = original


def run(args=None):
    root = home()
    with writer_lock(root):
        if args is None:
            previous = read_job(root)
            args = argparse.Namespace(**previous["options"])
            args.force = False
            args.retry_failed = True
            if args.upgrade_dir:
                args.upgrade_dir = Path(args.upgrade_dir)
            selection = previous.get("selection")
            loaded = previous["queueLoaded"]
            cwd = previous["cwd"]
            attempt = previous["attempt"] + 1
            books = {key: {"state": "pending"} for key in previous["books"]}
        else:
            source = os.environ.get("SCAN_WEB_SELECTION")
            selection = json.loads(Path(source).read_text(encoding="utf8")) if source else None
            loaded = False
            cwd, attempt, books = str(Path.cwd()), 1, {}
        options = vars(args).copy()
        if args.upgrade_dir:
            options["upgrade_dir"] = str(args.upgrade_dir)
        if (root / "job.json").is_file():
            old = read_job(root)
            if old["state"] == "running":
                old["state"] = "interrupted"
            scan_runtime._atomic_write_json(root / "history" / f"{int(old['started'] * 1e6)}.json", old)
        job = Job(root, dict(id=uuid.uuid4().hex, cwd=cwd, attempt=attempt, started=time.time(), state="running",
                             options=options, books=books, queueLoaded=loaded, selection=selection))
        with origin(root, cwd):
            job.save()
            code = 1
            try:
                code = scan_runtime.execute(args, job)
            except KeyboardInterrupt:
                code = 130
                print("Scan cancelled. Continue with scan resume", file=sys.stderr)
            finally:
                if code == 130:
                    state = "cancelled"
                elif code:
                    state = "partial" if any(b["state"] in ("done", "skipped") for b in books.values()) else "failed"
                else:
                    state = "completed" if books else "empty"
                job.data.update(state=state, exitCode=code, metrics=job.metrics)
                job.save(True)
                job.cancel.unlink(missing_ok=True)
            return code
