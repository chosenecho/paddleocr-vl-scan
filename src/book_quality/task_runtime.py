"""One durable book-v1 outbox per workspace."""

from contextlib import closing
from pathlib import Path
import threading
import uuid
import zipfile
from .store import init_db, connect
from .task_results import digest, receive
from .task_client import Client, RemoteError


class Queue:
    def __init__(self, root, mode):
        self.db = root / "remote.sqlite"
        init_db(self.db).close()
        self.client = Client(mode)
        self.info = {"worker": "connecting"}
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def rows(self):
        with closing(connect(self.db)) as c:
            return [
                dict(r)
                for r in c.execute("select * from remote_books order by rowid desc")
            ]

    def update(self, key, **fields):
        with closing(connect(self.db)) as c, c:
            c.execute(
                "update remote_books set "
                + ",".join(f"{k}=?" for k in fields)
                + " where submission=?",
                (*fields.values(), key),
            )

    def add(self, paths, output):
        prepared = []
        for name in paths:
            path = Path(name)
            before = path.stat()
            if before.st_size > 512 * 1024**2:
                raise ValueError("单本上限 512 MiB")
            sha = digest(path)
            if before.st_mtime_ns != path.stat().st_mtime_ns:
                raise ValueError("原书已变更")
            prepared.append((path, sha, before.st_mtime_ns))
        with closing(connect(self.db)) as c, c:
            for path, sha, stamp in prepared:
                key = uuid.uuid4().hex
                dest = Path(output).resolve() / (path.stem[:75] + "-" + key[:10])
                c.execute(
                    "insert into remote_books(submission,server,path,dest,digest,stamp,state) values(?,?,?,?,?,?,'pending')",
                    (
                        key,
                        "pc-gpu",
                        str(path),
                        str(dest),
                        sha,
                        stamp,
                    ),
                )
        self.wake.set()

    def sync(self, r):
        k = r["submission"]
        call = self.client.call
        if r["server"] != "pc-gpu":
            raise ValueError("未知服务器")
        if not r["remote"]:
            with closing(connect(self.db)) as c, c:
                if not c.execute(
                    "update remote_books set state='uploading' where submission=? and state in ('pending','uploading')",
                    (k,),
                ).rowcount:
                    return
            path = Path(r["path"])
            if digest(path) != r["digest"]:
                raise ValueError("原书已变更")
            with path.open("rb") as f:
                rid = self.client.upload(f, k)
            self.update(k, remote=rid, state="queued")
            r["remote"] = rid
        url = "/tasks/" + r["remote"]
        if r["command"]:
            if r["command"] == "cancel":
                call(url, "DELETE")
            elif call(url)["state"] == "failed":
                call(url + "/retry", "POST")
            self.update(k, command=None)
        archive = Path(r["dest"]) / "result.zip"
        if (
            r["state"] == "ack"
            and archive.is_file()
            and digest(archive) == r["checksum"]
        ):
            call(url + "/ack", "POST", params={"checksum": r["checksum"]})
            self.update(k, state="saved", error=None)
            return
        data = call(url)
        state = data["state"]
        error = data["error"]
        if data["failedPage"]:
            error = f"第 {data['failedPage']} 页 · {error}"
        self.update(
            k,
            state=state,
            done=data["done"],
            pages=data["pages"],
            checksum=data["checksum"],
            reviews=data["reviewPages"],
            expires=data["expires"],
            error=error,
        )
        if state == "ready":
            self.update(k, state="downloading")
            dest = Path(r["dest"])
            # A crash after rename and before recording the receipt must not overwrite the first copy.
            if dest.exists():
                dest = dest.with_name(dest.name + "-" + uuid.uuid4().hex[:8])
                self.update(k, dest=str(dest))
            receive(self.client, data, dest, source_digest=r["digest"])
            self.update(k, state="ack")

    def cancel(self, key):
        with closing(connect(self.db)) as c, c:
            c.execute(
                """update remote_books set
                state=case when state='pending' and remote is null then 'cancelled' else state end,
                command=case when state='pending' and remote is null then null else 'cancel' end
                where submission=? and state in ('pending','uploading','queued','running','failed')""",
                (key,),
            )
        self.wake.set()

    def cycle(self):
        cap = self.client.call("/capabilities")
        if cap["protocol"] != "book-v1" or cap["model"] != "PaddleOCR-VL-1.8":
            raise RuntimeError("服务版本不兼容")
        self.info = dict(
            self.client.call("/status"), host=self.client.host, version=cap["version"]
        )
        rows = self.rows()
        uncertain = [r for r in rows if not r["remote"] and r["state"] == "uploading"]
        if uncertain:
            # The response may have been lost after the server committed. The user
            # may already have moved the source PDF or switched SSH routes.
            known = {r["submission"]: r for r in self.client.call("/tasks")}
            for row in uncertain:
                found = known.get(row["submission"])
                if found and found["digest"] == row["digest"]:
                    row["remote"] = found["id"]
                    self.update(row["submission"], remote=row["remote"])
        for r in reversed(rows):
            if self.stop.is_set():
                break
            if not r["command"] and r["state"] in (
                "saved",
                "delivered",
                "cancelled",
                "expired",
                "failed",
                "local_error",
            ):
                continue
            try:
                self.sync(r)
            except RemoteError as exc:
                if exc.code >= 500 or exc.code == 401:
                    raise
                self.update(
                    r["submission"], state="local_error", command=None, error=str(exc)
                )
            except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
                self.update(
                    r["submission"], state="local_error", command=None, error=str(exc)
                )

    def loop(self):
        try:
            while not self.stop.is_set():
                try:
                    self.cycle()
                except Exception as exc:
                    self.info = {
                        "worker": "disconnected",
                        "error": str(exc)
                        if isinstance(exc, RuntimeError)
                        else type(exc).__name__,
                    }
                self.wake.wait(3 if self.info["worker"] != "disconnected" else 12)
                self.wake.clear()
        finally:
            self.client.close()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(3)
        if self.client.proc:
            self.client.proc.terminate()
