import hashlib
import io
import json
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase
from book_quality.task_runtime import Queue
from book_quality.task_results import receive


class Fake:
    def __init__(self, extra=False, info=None):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("document.md", "<!-- page 1 -->\n\n正文")
            z.writestr("quality.md", "ok")
            if info is not None:
                z.writestr("manifest.json", json.dumps(info))
            z.writestr(
                "pages.json",
                json.dumps(
                    [
                        dict(
                            page=1,
                            images=[],
                            reviewImages=[],
                            issues=[],
                            **(
                                {
                                    "reviewLevel": "ok",
                                    "reviewReasons": [],
                                    "assetDigests": {},
                                }
                                if info is not None
                                else {}
                            ),
                            bodyDigest=hashlib.sha256("正文".encode()).hexdigest(),
                        )
                    ]
                ),
            )
            if extra:
                z.writestr("../unsafe", "bad")
        self.data = stream.getvalue()
        self.status = dict(
            id="abc",
            state="ready",
            pages=1,
            done=1,
            error=None,
            failedPage=None,
            expires=1,
            reviewPages=0,
            checksum=hashlib.sha256(self.data).hexdigest(),
            size=len(self.data),
        )
        self.calls = []
        self.keys = []
        self.drop = False

    def upload(self, stream, key):
        self.keys.append(key)
        if self.drop:
            raise RuntimeError("lost")
        return "abc"

    def call(self, path, method="GET", out=None, **kwargs):
        self.calls.append(path)
        if out is not None:
            out.write(self.data)
        return self.status


class Remote(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.doc = self.root / "sample.pdf"
        self.doc.write_bytes(b"PDF")
        self.q = Queue(self.root, "auto")
        self.q.add([self.doc], self.root)
        self.fake = Fake()
        self.q.client = self.fake

    def test_book_artifact(self):
        info = {
            "format": "book",
            "version": "1.1",
            "pageCount": 1,
            "future": True,
            "generator": {"model": "test"},
            "quality": {"reviewPages": 0},
            "source": {"sha256": hashlib.sha256(b"PDF").hexdigest()},
        }
        for change in (
            {"format": "other"},
            {"version": "2.0"},
            {"pageCount": 2},
            {"quality": {"reviewPages": 1}},
            {"source": {"sha256": "0" * 64}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.q.client = Fake(info=info | change)
                self.q.sync(self.q.rows()[0])
            self.assertFalse(Path(self.q.rows()[0]["dest"]).exists())
        self.q.client = Fake(info=info)
        self.q.sync(self.q.rows()[0])
        dest = Path(self.q.rows()[0]["dest"])
        self.assertEqual(json.loads((dest / "manifest.json").read_bytes()), info)

    def test_lost_upload_and_reopen(self):
        self.fake.drop = True
        with self.assertRaises(RuntimeError):
            self.q.sync(self.q.rows()[0])
        q = Queue(self.root, "away")
        q.client = self.fake
        self.fake.drop = False
        q.sync(q.rows()[0])
        self.assertEqual(self.fake.keys[0], self.fake.keys[1])
        row = q.rows()[0]
        self.assertEqual(row["state"], "ack")
        self.assertNotIn("/tasks/abc/ack", self.fake.calls)
        self.assertEqual(
            json.loads((Path(row["dest"]) / "pages.jsonl").read_text(encoding="utf8"))[
                "text"
            ],
            "正文",
        )
        q.sync(row)
        self.assertEqual(q.rows()[0]["state"], "saved")
        self.assertEqual(self.fake.calls[-1], "/tasks/abc/ack")

    def test_cancel_after_snapshot(self):
        row = self.q.rows()[0]
        self.q.cancel(row["submission"])
        self.q.sync(row)
        self.assertFalse(self.fake.keys)

    def test_upload_changed(self):
        self.doc.write_bytes(b"other")
        with self.assertRaises(ValueError):
            self.q.sync(self.q.rows()[0])
        self.assertFalse(self.fake.keys)

    def test_archive(self):
        bad = Fake(True)
        with self.assertRaises(ValueError):
            receive(bad, bad.status, self.root / "new")
        self.assertFalse((self.root / "new").exists())
        self.assertFalse((self.root / "unsafe").exists())

    def test_collision(self):
        with self.assertRaises(FileExistsError):
            receive(self.fake, self.fake.status, self.doc)
        self.assertEqual(self.doc.read_bytes(), b"PDF")

    def test_corrupt(self):
        self.fake.data += b"x"
        with self.assertRaises(ValueError):
            self.q.sync(self.q.rows()[0])
        self.assertNotIn("/tasks/abc/ack", self.fake.calls)
