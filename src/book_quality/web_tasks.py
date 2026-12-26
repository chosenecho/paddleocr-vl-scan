"""Local Web workspace. CLI children own all scanning and database writes."""
from collections import deque
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import base64
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from threading import RLock, Thread
import time

import pymupdf

from book_quality import command, jobs
from book_quality.nodes import Node, profile_path
from book_quality.routing import MODES
from book_quality.scan_runtime import _atomic_write_json
from book_quality.splitter import PYMUPDF_LOCK
from book_quality.store import connect


def read(path, fallback=None):
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else fallback


def directory(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请指定本机目录")
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise ValueError("目录不存在")
    return path


def key(value):
    return sha256(str(value).encode()).hexdigest()[:24]


def records(job):
    for name, item in job["books"].items():
        yield str((Path(job["cwd"]) / name).resolve()), item


def brief(job):
    return dict(start=job["started"], target=job["options"]["target"], mode=job["options"].get("mode"),
                **jobs.summary(job, job["elapsed"]))


class Workspace:
    def __init__(self):
        self.root = jobs.home()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = RLock()
        self.file = self.root / "workspace.json"
        self.local = read(self.file, {"folder": "", "checked": {}, "format": "all"})
        self.busy = None
        self.result = None
        self.nodes = {}
        self.outputs = {}
        self.history = []
        self.recent = None
        self.quality = {}
        self.remote = None
        for path in sorted((self.root / "history").glob("*.json")):
            self.remember(read(path))
        self.refresh()

    def start_remote(self):
        from .task_auth import token
        from .task_runtime import Queue
        if token():
            self.remote = Queue(self.root, self.local.get("connection", "auto"))
            self.remote.thread.start()

    def remember(self, job):
        self.history = [brief(job), *self.history[:49]]
        self.index(job)

    def index(self, job):
        for name, item in records(job):
            if item.get("output") and not job["options"].get("pages"):
                self.outputs[name] = Path(item["output"])

    def refresh(self):
        if not (self.root / "job.json").is_file():
            return None
        job, stats = jobs.snapshot()
        if self.recent and self.recent["started"] != job["started"]:
            path = self.root / "history" / f"{int(self.recent['started'] * 1e6)}.json"
            self.remember(read(path, self.recent))
        self.recent = job
        self.index(job)
        return dict(brief(job), **stats, id=job.get("id"),
                    books=[dict(path=name, **entry) for name, entry in records(job)])

    @property
    def work(self):
        return self.root / "work" / key(self.local["folder"])

    def books(self, config):
        db = Path(config.get("db", self.work / "scan_state.db"))
        stored = {}
        if db.is_file() and self.busy != "precheck":
            with closing(connect(db)) as conn:
                for row in conn.execute("SELECT file_path,page_count,pre_verdict,output_dir,status FROM books"):
                    name = str(Path(row["file_path"]).resolve())
                    stored[name] = dict(row)
                    if row["output_dir"] and Path(row["output_dir"]).is_absolute():
                        self.outputs.setdefault(name, Path(row["output_dir"]))
        folder = self.local["folder"]
        if folder:
            paths = sorted(p for p in Path(folder).glob("*.pdf") if p.is_file() and not p.is_symlink())
        else:
            paths = sorted(Path(n) for n in set(stored) | self.outputs.keys() if Path(n).is_file())
        result = []
        saved = {}
        if self.remote:
            for item in self.remote.rows():
                if item["state"] in ("saved","ack"):
                    saved.setdefault(item["path"], item)
        for path in paths:
            name = str(path)
            row = stored.get(name, {})
            output = self.outputs.get(name)
            book = dict(path=name, name=path.name, pages=row.get("page_count"), verdict=row.get("pre_verdict"),
                        size=path.stat().st_size, status=row.get("status", "new"), issues=[], checked=[])
            if output:
                meta = output / "export/metadata.json"
                flags = output / "export/quality/issues.jsonl"
                if meta.is_file() and flags.is_file():
                    stamp = (meta.stat().st_mtime_ns, flags.stat().st_mtime_ns)
                    if self.quality.get(output, (None,))[0] != stamp:
                        digest = read(output / "report.json", {}).get("outputDigest")
                        self.quality[output] = (stamp, digest, read(meta), [json.loads(line) for line in
                                                 flags.read_text(encoding="utf8").splitlines() if line])
                    _, digest, data, issues = self.quality[output]
                    version = key((name, data["bookId"], data["configHash"], digest))
                    source = data["source"]
                    changed = (source["mtimeNs"], source["size"]) != (path.stat().st_mtime_ns, book["size"])
                    fmt = self.local["format"]
                    dest = output / "export" if fmt == "all" else output.with_name(output.name + "-export-" + fmt)
                    book.update(output=str(output), destination=str(dest), pages=data["lastPage"], issues=issues, version=version,
                                checked=self.local["checked"].get(version, []), status="changed" if changed else "done")
            item = saved.get(name)
            if item and (Path(item["dest"])/"pages.json").is_file():
                root = Path(item["dest"])
                version = item["submission"]
                if version not in self.quality:
                    self.quality[version] = [dict(page=r["page"],issues=r["issues"])
                         for r in read(root/"pages.json") if set(r["issues"])-{"blank"}]
                changed = item["stamp"] != path.stat().st_mtime_ns
                book.update(remote=True, output=str(root), destination=str(root), pages=item["pages"],
                            version=version, issues=self.quality[version], checked=self.local["checked"].get(version,[]),
                            status="changed" if changed else "done")
            result.append(book)
        return result

    def state(self):
        config = command.settings()
        job = self.refresh()
        nodes = [dict(asdict(Node.load(p.stem)), **self.nodes.get(p.stem, {}))
                 for p in sorted(profile_path("all").parent.glob("*.toml"))]
        return dict(folder=self.local["folder"], books=self.books(config), config=config, nodes=nodes,
                    remote=dict(info=self.remote.info, tasks=self.remote.rows(), mode=self.remote.client.mode,
                                enabled=self.local.get("whole",True)) if self.remote else None,
                    job=job, history=self.history, busy=self.busy, result=self.result,
                    format=self.local["format"], defaultOutput=str(self.work / "books"))

    def launch(self, kind, args, selection=None):
        env = dict(os.environ, SCAN_CONFIG_DIR=str(self.root), PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        env.pop("SCAN_WEB_SELECTION", None)
        self.work.mkdir(exist_ok=True, parents=True)
        if getattr(sys, "frozen", False):
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        if selection:
            path = self.work / "selection.json"
            _atomic_write_json(path, selection)
            env["SCAN_WEB_SELECTION"] = str(path)
        cmd = [sys.executable]
        if not getattr(sys, "frozen", False):
            cmd += ["-m", "book_quality.command"]
        process = subprocess.Popen(cmd + args, cwd=self.work, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding="utf8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.busy = kind
        self.result = None

        def wait():
            with process:
                tail = deque((line.strip()[:500] for line in process.stdout if line.strip()), maxlen=5)
            with self.lock:
                ok = process.returncode == 0
                if kind in ("status", "deploy"):
                    self.nodes[args[2]] = dict(ready=ok, tested=time.time())
                self.result = dict(kind=kind, code=process.returncode, detail="\n".join(tail) if not ok else "",
                                   finished=time.time())
                self.busy = None

        Thread(target=wait, daemon=True).start()
        return {"started": kind}

    def save_settings(self, data):
        values = data["config"]
        command.validate_config({"scan": values.copy()}, self.root / "config.toml")
        if data["format"] not in ("all", "jsonl", "markdown"):
            raise ValueError("导出格式无效")
        content = "[scan]\n" + "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in values.items())
        path = self.root / "config.toml"
        tmp = self.root / "config.toml.tmp"
        tmp.write_text(content, encoding="utf8")
        tmp.replace(path)
        self.local["format"] = data["format"]

    def page(self, book, number):
        if book["status"] != "done" or not 1 <= number <= book["pages"]:
            raise ValueError("原书已变更或页码无效")
        output = Path(book["output"])
        rel = f"pages/page_{number:04d}.md"
        preview = output / f"preview_p{number}-{number}" / rel
        return (output / rel).read_text(encoding="utf8"), preview.read_text(encoding="utf8") if preview.is_file() else None

    def action(self, data):
        with self.lock:
            return self.dispatch(data)

    def dispatch(self, data):
        op = data["op"]
        if op == "state":
            return self.state()
        if op.startswith("whole-") and self.remote:
            q = self.remote
            if op == "whole-options":
                mode = data["mode"]
                if mode not in ("auto", "lan", "away"):
                    raise ValueError("无效连接")
                self.local.update(whole=data.get("backend") == "book", connection=mode)
                _atomic_write_json(self.file, self.local)
                with q.client.lock:
                    q.client.close()
                    q.client.mode = mode
            elif op == "whole-run":
                config = command.settings()
                allowed = {b["path"] for b in self.books(config)}
                paths = data["selected"]
                if not paths or not self.local["folder"] or not set(paths) <= allowed:
                    raise ValueError("请选择当前目录的 PDF")
                q.add(list(dict.fromkeys(paths)), config.get("output") or self.work / "books")
            elif op in ("whole-pause", "whole-resume"):
                q.info = q.client.call("/control/" + op[6:], "POST")
            elif op in ("whole-retry", "whole-cancel"):
                r = next((r for r in q.rows() if r["submission"] == data["name"]), None)
                if not r or r["state"] in ("saved", "ack", "delivered", "cancelled", "expired"):
                    raise ValueError("任务已结束")
                if op == "whole-retry":
                    if r["state"] not in ("failed", "local_error"):
                        raise ValueError("任务没有失败")
                    q.update(
                        r["submission"], state="pending", command="retry" if r["remote"] else None, error=None
                    )
                else:
                    q.cancel(r["submission"])
            elif op == "whole-open":
                r = next((r for r in q.rows() if r["submission"] == data["name"] and r["state"] == "saved"), None)
                if not r or not Path(r["dest"]).is_dir():
                    raise ValueError("成果目录已移动")
                if os.name == "nt":
                    os.startfile(r["dest"])
            elif op == "whole-review":
                r = next((r for r in q.rows() if r["submission"] == data["name"] and r["state"] == "saved"), None)
                if not r or not Path(r["path"]).is_file():
                    raise ValueError("原书已移动")
                self.local["folder"] = str(Path(r["path"]).parent)
                _atomic_write_json(self.file, self.local)
                return {"path": r["path"]}
            elif op == "whole-test":
                q.client.call("/capabilities")
            else:
                raise ValueError("未知操作")
            q.wake.set()
            return {}
        if op == "browse":
            folder = directory(data.get("path") or self.local["folder"] or str(Path.home()))
            return dict(
                folder=str(folder),
                parent=str(folder.parent),
                dirs=sorted(str(p) for p in folder.iterdir() if not p.name.startswith(".") and p.is_dir()),
            )
        if op == "cancel":
            current = self.refresh()
            if not current or not current["id"] or current["id"] != data["id"] or current["state"] != "running":
                raise ValueError("任务已结束或已切换")
            (self.root / ("cancel-" + current["id"])).touch()
            return {}
        if op in ("page", "check", "retry", "export"):
            book = next((b for b in self.books(command.settings()) if b["path"] == data["path"]), None)
            if not book or not book.get("output"):
                raise ValueError("未找到可复核的成果")
            if book.get("remote"):
                if op == "retry":
                    raise ValueError("整书模式不支持单页替换")
                if op == "export":
                    if os.name == "nt":
                        os.startfile(book["output"])
                    return {"directory": book["output"]}
            if op != "export":
                number = int(data["page"])
                text, preview = self.page(book, number)
                if op == "page":
                    with PYMUPDF_LOCK, pymupdf.open(book["path"]) as pdf:
                        page = pdf[number - 1]
                        zoom = min(2, 1600 / max(page.rect.width, page.rect.height))
                        image = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("jpeg")
                    assets = []
                    notes = []
                    if book.get("remote"):
                        root = Path(book["output"])
                        notes = [
                            line.split(" · ", 2)[-1]
                            for line in (root / "quality.md").read_text(encoding="utf8").splitlines()
                            if line.startswith(f"- 第 {number} 页 · ")
                        ]
                        row = read(root / "pages.json")[number - 1]
                        for name in row["images"] + row["reviewImages"]:
                            if not re.fullmatch(r"(images|review)/\d+-\d+\.png", name):
                                raise ValueError("无效图片")
                            assets.append(base64.b64encode((root / name).read_bytes()).decode())
                    return dict(text=text, preview=preview, image=base64.b64encode(image).decode(),assets=assets,notes=notes)
                if op == "check":
                    checked = set(book["checked"])
                    (checked.add if data["checked"] else checked.discard)(number)
                    self.local["checked"][book["version"]] = sorted(checked)
                    _atomic_write_json(self.file, self.local)
                    return {}
        job = self.refresh()
        if self.busy or (job and job["state"] == "running"):
            raise ValueError("已有任务在运行，请等待完成")
        if op == "folder":
            self.local["folder"] = str(directory(data["path"]))
        elif op == "settings":
            self.save_settings(data)
        elif op == "add":
            Node(data["name"], ssh=data.get("ssh", ""), url=data.get("url", ""),
                 remote_port=int(data.get("port", 8080))).save()
        elif op == "remove":
            profile_path(data["name"]).unlink()
            self.nodes.pop(data["name"], None)
        elif op in ("status", "deploy", "doctor"):
            name = Node.load(data["name"]).name
            if op == "deploy" and data.get("confirm") != name:
                raise ValueError("请输入目标节点名称确认部署")
            return self.launch(op, ["server", op, name])
        elif op == "resume":
            return self.launch(op, ["resume"])
        elif op == "export":
            fmt = self.local["format"]
            dest = book["destination"]
            return self.launch(op, ["export", book["output"], "--format", fmt, "-o", str(dest)])
        elif op in ("precheck", "run", "retry"):
            config = command.settings()
            db = Path(config.get("db", self.work / "scan_state.db"))
            if op == "retry":
                args = ["run", book["path"], "-o", book["output"], "--pages", str(number), "--force"]
            else:
                folder = directory(self.local["folder"])
                if op == "precheck":
                    return self.launch(op, ["precheck", str(folder), "--db", str(db)])
                if not self.books(config):
                    raise ValueError("目录中没有 PDF")
                args = ["run", str(folder), "-o", str(config.get("output", self.work / "books")), "--retry-failed"]
                if data.get("allow"):
                    args.append("--allow-reject")
            if db.is_file():
                args.extend(["--db", str(db)])
                if op == "retry":
                    args.append("--allow-reject")
            if data.get("mode"):
                if data["mode"] not in MODES:
                    raise ValueError("识别模式无效")
                args.extend(["--mode", data["mode"]])
            if data.get("server"):
                args.extend(["--server", Node.load(data["server"]).name])
            selected = data.get("selected") if op == "run" else None
            if selected and not set(selected) <= {b["path"] for b in self.books(config)}:
                raise ValueError("仅允许选择当前书库内的文件")
            return self.launch(op, args, selected)
        else:
            raise ValueError("未知操作")
        _atomic_write_json(self.file, self.local)
        return {}
