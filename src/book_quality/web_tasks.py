"""Loopback workspace for book-v1 jobs and optional local preflight."""

from collections import deque
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import RLock, Thread
import base64
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import pymupdf
from .store import connect

PYMUPDF_LOCK = RLock()


def review_reasons(row):
    if "reviewLevel" not in row:
        return [code for code in row["issues"] if code != "blank"]
    if row["reviewLevel"] in ("required", "check"):
        return row["reviewReasons"]
    return []


REVIEW_LABELS = {
    "text_incomplete": "局部文字识别失败",
    "coverage_short": "文字明显少于原文字层",
    "repetition": "疑似重复输出",
    "image_only": "整页仅有图片",
    "table_cell": "单元格内容存疑",
    "table_image": "表格仅保留原图",
    "vertical_review": "竖排文字待核对",
    "layout_review": "图文边界存疑",
    "margin_review": "页边内容待核对",
    "uncertain_background": "背景可能含浅色内容",
    "formula_review": "公式分段待核对",
}


def review_notes(row):
    notes = []
    for reason in review_reasons(row):
        label = REVIEW_LABELS.get(reason, reason)
        regions = [r for r in row.get("regions", []) if reason in r.get("issues", [])]
        for region in regions:
            detail = f"{label} · 区域 {region['box']}"
            if region.get("uncertainCells"):
                detail += f" · 单元格 {region['uncertainCells']}"
            notes.append(detail)
        if not regions:
            notes.append(f"{label} · 整页")
    return notes


def home():
    return (
        Path(
            os.environ.get("SCAN_CONFIG_DIR")
            or Path.home() / ".config" / "paddleocr-scan"
        )
        .expanduser()
        .resolve()
    )


def _atomic_write_json(path, data):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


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


class Workspace:
    def __init__(self):
        self.root = home()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = RLock()
        self.file = self.root / "workspace.json"
        self.local = read(self.file, {"folder": "", "checked": {}})
        self.busy = None
        self.result = None

        self.remote = None
        self.quality = {}
        config = self.root / "config.toml"
        previous = (
            tomllib.loads(config.read_text(encoding="utf-8-sig")).get("scan", {})
            if config.exists()
            else {}
        )
        for key in ("db", "output"):
            if key not in self.local and previous.get(key):
                self.local[key] = str(
                    (self.root / Path(previous[key]).expanduser()).resolve()
                )

    def start_remote(self):
        from .task_auth import token
        from .task_runtime import Queue

        if token():
            self.remote = Queue(self.root, self.local.get("connection", "auto"))
            self.remote.thread.start()

    @property
    def work(self):
        return self.root / "work" / key(self.local["folder"])

    def books(self):
        db = Path(self.local.get("db", self.work / "scan_state.db"))
        stored = {}
        if db.is_file() and self.busy != "precheck":
            with closing(connect(db)) as conn:
                for row in conn.execute(
                    "SELECT file_path,page_count,pre_verdict FROM books"
                ):
                    name = str(Path(row["file_path"]).resolve())
                    stored[name] = dict(row)

        folder = self.local["folder"]
        paths = (
            sorted(
                p
                for p in Path(folder).iterdir()
                if p.suffix.lower() == ".pdf" and p.is_file() and not p.is_symlink()
            )
            if folder and Path(folder).is_dir()
            else []
        )
        result = []
        saved = {}
        if self.remote:
            for item in self.remote.rows():
                if item["state"] in ("saved", "ack"):
                    saved.setdefault(item["path"], item)
        for path in paths:
            name = str(path)
            row = stored.get(name, {})
            book = dict(
                path=name,
                name=path.name,
                pages=row.get("page_count"),
                verdict=row.get("pre_verdict"),
                size=path.stat().st_size,
                status="new",
                issues=[],
                checked=[],
            )
            item = saved.get(name)
            if item and (Path(item["dest"]) / "pages.json").is_file():
                root = Path(item["dest"])
                version = item["submission"]
                if version not in self.quality:
                    self.quality[version] = [
                        dict(page=r["page"], issues=reasons)
                        for r in read(root / "pages.json")
                        if (reasons := review_reasons(r))
                    ]
                changed = item["stamp"] != path.stat().st_mtime_ns
                book.update(
                    remote=True,
                    output=str(root),
                    destination=str(root),
                    pages=item["pages"],
                    version=version,
                    issues=self.quality[version],
                    checked=self.local["checked"].get(version, []),
                    status="changed" if changed else "done",
                )
            result.append(book)
        return result

    def state(self):
        return dict(
            folder=self.local["folder"],
            books=self.books(),
            config={"output": self.local.get("output", "")},
            remote=dict(
                info=self.remote.info,
                tasks=self.remote.rows(),
                mode=self.remote.client.mode,
            )
            if self.remote
            else None,
            busy=self.busy,
            result=self.result,
            defaultOutput=str(self.work / "books"),
        )

    def precheck(self):
        kind = "precheck"
        folder = directory(self.local["folder"])
        args = [
            "precheck",
            "--db",
            str(self.local.get("db", self.work / "scan_state.db")),
            "run",
            str(folder),
            "--workers",
            "2",
        ]
        env = dict(
            os.environ,
            SCAN_CONFIG_DIR=str(self.root),
            PYTHONUTF8="1",
            PYTHONUNBUFFERED="1",
        )
        self.work.mkdir(exist_ok=True, parents=True)
        if getattr(sys, "frozen", False):
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        cmd = [sys.executable]
        if not getattr(sys, "frozen", False):
            cmd += ["-m", "book_quality.command"]
        process = subprocess.Popen(
            cmd + args,
            cwd=self.work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.busy = kind
        self.result = None

        def wait():
            with process:
                tail = deque(
                    (line.strip()[:500] for line in process.stdout if line.strip()),
                    maxlen=5,
                )
            with self.lock:
                ok = process.returncode == 0
                self.result = dict(
                    kind=kind,
                    code=process.returncode,
                    detail="\n".join(tail) if not ok else "",
                    finished=time.time(),
                )
                self.busy = None

        Thread(target=wait, daemon=True).start()
        return {"started": kind}

    def page(self, book, number):
        if book["status"] != "done" or not 1 <= number <= book["pages"]:
            raise ValueError("原书已变更或页码无效")
        output = Path(book["output"])
        rel = f"pages/page_{number:04d}.md"
        return (output / rel).read_text(encoding="utf8")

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
                self.local["connection"] = mode
                _atomic_write_json(self.file, self.local)
                with q.client.lock:
                    q.client.close()
                    q.client.mode = mode
            elif op == "whole-run":
                allowed = {b["path"] for b in self.books()}
                paths = data["selected"]
                if not paths or not self.local["folder"] or not set(paths) <= allowed:
                    raise ValueError("请选择当前目录的 PDF")
                q.add(
                    list(dict.fromkeys(paths)),
                    self.local.get("output") or self.work / "books",
                )
            elif op in ("whole-pause", "whole-resume"):
                q.info = q.client.call("/control/" + op[6:], "POST")
            elif op in ("whole-retry", "whole-cancel"):
                r = next((r for r in q.rows() if r["submission"] == data["name"]), None)
                if not r or r["state"] in (
                    "saved",
                    "ack",
                    "delivered",
                    "cancelled",
                    "expired",
                ):
                    raise ValueError("任务已结束")
                if op == "whole-retry":
                    if r["state"] not in ("failed", "local_error"):
                        raise ValueError("任务没有失败")
                    q.update(
                        r["submission"],
                        state="pending",
                        command="retry" if r["remote"] else None,
                        error=None,
                    )
                else:
                    q.cancel(r["submission"])
            elif op == "whole-open":
                r = next(
                    (
                        r
                        for r in q.rows()
                        if r["submission"] == data["name"] and r["state"] == "saved"
                    ),
                    None,
                )
                if not r or not Path(r["dest"]).is_dir():
                    raise ValueError("成果目录已移动")
                if os.name == "nt":
                    os.startfile(r["dest"])
            elif op == "whole-review":
                r = next(
                    (
                        r
                        for r in q.rows()
                        if r["submission"] == data["name"] and r["state"] == "saved"
                    ),
                    None,
                )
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
            folder = directory(
                data.get("path") or self.local["folder"] or str(Path.home())
            )
            return dict(
                folder=str(folder),
                parent=str(folder.parent),
                dirs=sorted(
                    str(p)
                    for p in folder.iterdir()
                    if not p.name.startswith(".") and p.is_dir()
                ),
            )

        if op in ("page", "check", "export"):
            book = next((b for b in self.books() if b["path"] == data["path"]), None)
            if not book or not book.get("output"):
                raise ValueError("未找到可复核的成果")
            if op == "export":
                if os.name == "nt":
                    os.startfile(book["output"])
                return {"directory": book["output"]}
            number = int(data["page"])
            text = self.page(book, number)
            if op == "page":
                with PYMUPDF_LOCK, pymupdf.open(book["path"]) as pdf:
                    page = pdf[number - 1]
                    zoom = min(2, 1600 / max(page.rect.width, page.rect.height))
                    image = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes(
                        "jpeg"
                    )
                assets = []
                notes = []
                if book.get("remote"):
                    root = Path(book["output"])
                    row = read(root / "pages.json")[number - 1]
                    notes = review_notes(row)
                    if "reviewLevel" not in row:
                        notes = [
                            line.split(" · ", 2)[-1]
                            for line in (root / "quality.md")
                            .read_text(encoding="utf8")
                            .splitlines()
                            if line.startswith(f"- 第 {number} 页 · ")
                        ] or notes
                    for name in row["images"] + row["reviewImages"]:
                        if not re.fullmatch(r"(images|review)/\d+-\d+\.png", name):
                            raise ValueError("无效图片")
                        assets.append(
                            base64.b64encode((root / name).read_bytes()).decode()
                        )
                return dict(
                    text=text,
                    image=base64.b64encode(image).decode(),
                    assets=assets,
                    notes=notes,
                )
            if op == "check":
                checked = set(book["checked"])
                (checked.add if data["checked"] else checked.discard)(number)
                self.local["checked"][book["version"]] = sorted(checked)
                _atomic_write_json(self.file, self.local)
                return {}

        if self.busy:
            raise ValueError("本地预检进行中")
        if op == "folder":
            self.local["folder"] = str(directory(data["path"]))
        elif op == "settings":
            output = data["output"].strip()
            if output and not Path(output).is_absolute():
                raise ValueError("请输入绝对路径")
            self.local["output"] = output
        elif op == "precheck":
            return self.precheck()
        elif op.startswith("whole-"):
            raise ValueError("请先配置家庭算力机凭据")
        else:
            raise ValueError("未知操作")
        _atomic_write_json(self.file, self.local)
        return {}
