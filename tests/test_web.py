import os
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

import requests

from book_quality.web import Server


class ReviewQueue(unittest.TestCase):
    def test_structured_and_legacy_review(self):
        from book_quality.web_tasks import review_reasons, review_notes

        row = dict(issues=["blank", "sidebar_review"])
        self.assertEqual(review_reasons(row), ["sidebar_review"])
        row.update(reviewLevel="info", reviewReasons=[])
        self.assertEqual(review_reasons(row), [])
        for level in ("required", "check"):
            row.update(
                reviewLevel=level,
                reviewReasons=["table_cell"],
                regions=[
                    dict(
                        issues=["table_cell"], box=[1, 2, 3, 4], uncertainCells=[[2, 3]]
                    )
                ],
            )
            self.assertEqual(review_reasons(row), ["table_cell"])
            self.assertEqual(
                review_notes(row), ["单元格内容存疑 · 区域 [1, 2, 3, 4] · 单元格 [[2, 3]]"]
            )


class Web(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ, SCAN_CONFIG_DIR=str(self.root / "config"), NO_PROXY="*"
            )
        )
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
        return requests.post(
            self.url + "/api",
            json=dict(op=op, **values),
            headers=self.headers,
            timeout=10,
        )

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
            time.sleep(0.1)
        self.fail("CLI did not finish")

    def test_local_only(self):
        for path in ("/", "/style.css", "/app.js"):
            r = requests.get(self.url + path, timeout=5)
            self.assertEqual(r.status_code, 200)
            self.assertIn(
                "frame-ancestors 'none'", r.headers["Content-Security-Policy"]
            )
        self.assertEqual(
            requests.get(self.url + "/job.json", timeout=5).status_code, 404
        )
        for changes in (
            {"Origin": "https://example.org"},
            {"X-Scan-Token": ""},
            {"Host": "other.test"},
        ):
            r = requests.post(
                self.url + "/api",
                headers=self.headers | changes,
                json={"op": "state"},
                timeout=5,
            )
            self.assertEqual(r.status_code, 403)
        self.assertEqual(
            self.api("page", path=str(self.root / "unknown.pdf"), page=1).status_code,
            400,
        )
        self.assertEqual(self.call("state")["books"], [])

    def test_whole_only(self):
        (self.books / "a.pdf").touch()
        self.call("folder", path=str(self.books))
        self.call("settings", output=str(self.root / "out"))
        self.assertEqual(self.call("state")["config"]["output"], str(self.root / "out"))
        for op in ("run", "deploy", "add", "whole-run"):
            self.assertEqual(self.api(op).status_code, 400)
        from unittest.mock import Mock

        q = Mock()
        q.rows.return_value = []
        self.server.workspace.remote = q
        selected = str(self.books / "a.pdf")
        self.call("whole-run", selected=[selected, selected])
        q.add.assert_called_once_with([selected], str(self.root / "out"))
        self.assertEqual(
            self.api("whole-run", selected=[str(self.root / "out.pdf")]).status_code,
            400,
        )

    def test_preflight_without_gateway(self):
        import pymupdf

        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 40), "Local preflight")
            doc.save(self.books / "sample.pdf")
        self.call("folder", path=str(self.books))
        self.call("precheck")
        self.wait()
        self.assertEqual(self.call("state")["books"][0]["pages"], 1)
