from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import pymupdf
import requests

from book_quality import command, jobs
from book_quality.web import Server
from book_quality.web_tasks import Workspace

spec = importlib.util.spec_from_file_location("scan_smoke", Path(__file__).resolve().parents[1]/"packaging/smoke.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class Web(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, SCAN_CONFIG_DIR=str(self.root / "config"), NO_PROXY="*"))
        self.enterContext(patch("book_quality.task_auth.token", return_value=""))
        self.server = self.host(Server())
        self.url = self.server.origin
        self.headers = {"Origin": self.url, "X-Scan-Token": self.server.token}
        self.books = self.root / "books"
        self.books.mkdir()

    def host(self, server):
        self.enterContext(server)
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def api(self, op, **values):
        return requests.post(self.url + "/api", json=dict(op=op, **values), headers=self.headers, timeout=10)

    def call(self, op, **values):
        res = self.api(op, **values)
        self.assertEqual(res.status_code, 200, res.text[:400])
        return res.json()

    def wait(self, expected=0):
        for _ in range(250):
            state = self.call("state")
            if not state["busy"]:
                self.assertEqual(state["result"]["code"], expected, state["result"])
                return state
            time.sleep(.1)
        self.fail("CLI did not finish")

    def test_local_only(self):
        for path in ("/", "/style.css", "/app.js"):
            r = requests.get(self.url + path, timeout=5)
            self.assertEqual(r.status_code, 200)
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual(requests.get(self.url + "/job.json", timeout=5).status_code, 404)
        for changes in ({"Origin": "https://example.org"}, {"X-Scan-Token": ""}, {"Host": "other.test"}):
            r = requests.post(self.url + "/api", headers=self.headers | changes, json={"op": "state"}, timeout=5)
            self.assertEqual(r.status_code, 403)
        self.assertEqual(self.api("page", path=str(self.root / "unknown.pdf"), page=1).status_code, 400)
        self.assertEqual(self.call("state")["books"], [])

    def test_settings_and_nodes(self):
        self.call("add", name="test", ssh="example")
        self.assertEqual(self.api("deploy", name="test", confirm="wrong").status_code, 400)
        self.call("settings", config={"servers":["test"], "hourly_yuan":1.58}, format="jsonl")
        self.assertEqual(self.api("settings", config={"book_workers":0}, format="all").status_code, 400)
        self.assertEqual(command.settings()["hourly_yuan"], 1.58)
        self.assertEqual(Workspace().state()["format"], "jsonl")
        self.call("remove", name="test")
        self.assertFalse(self.call("state")["nodes"])

    def test_concurrent_cancel_resume_review(self):
        entered, release = Event(), Event()

        class Gateway(smoke.Gateway):
            def do_POST(self):
                entered.set()
                release.wait(10)
                super().do_POST()

        gateway = self.host(smoke.ThreadingHTTPServer(("127.0.0.1", 0), Gateway))
        gateway.requests = 0
        self.addCleanup(release.set)
        self.call("add", name="test", url=f"http://127.0.0.1:{gateway.server_port}")
        self.call("settings", config={"servers":["test"]}, format="jsonl")
        for name in ("a.pdf", "b.pdf"):
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((80, 80), "Physics")
                pdf.save(self.books / name)
        self.call("folder", path=str(self.books))
        target = str(self.books / "b.pdf")
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.api("run", selected=[target]).status_code, range(2)))
        self.assertEqual(sorted(codes), [200, 400])
        self.assertTrue(entered.wait(15))
        job = self.call("state")["job"]
        self.assertEqual(job["state"], "running")
        self.assertEqual(self.api("cancel", id="stale").status_code, 400)
        self.call("cancel", id=job["id"])
        release.set()
        self.assertEqual(self.wait(130)["job"]["state"], "cancelled")
        self.call("resume")
        state = self.wait()
        self.assertEqual(state["job"]["total"], 1)
        self.assertEqual(state["history"][0]["state"], "cancelled")
        self.assertEqual(gateway.requests, 1)
        original = self.call("page", path=target, page=1)
        self.assertTrue(original["image"])
        self.assertIn("公式", original["text"])
        self.call("check", path=target, page=1, checked=True)
        self.assertEqual(Workspace().state()["books"][1]["checked"], [1])
        self.call("retry", path=target, page=1)
        self.wait()
        updated = self.call("page", path=target, page=1)
        self.assertEqual(original["text"], updated["preview"])
        self.call("export", path=target)
        book = self.wait()["books"][1]
        self.assertTrue((Path(book["destination"]) / "rag/pages.jsonl").is_file())
        with open(target, "ab") as f:
            f.write(b" ")
        self.assertEqual(self.api("page", path=target, page=1).status_code, 400)
        self.assertEqual(jobs.snapshot()[1]["state"], "completed")
