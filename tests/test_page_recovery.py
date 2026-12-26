"""Exercise the real renderer, checkpoint store, ZIP and publication around a fake model."""
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from book_quality.page_journal import PageJournal, _decode, _encode, prepare_journal, writer_lock
from book_quality.store import connect
from main import scan_single_pdf
from ocr_client import AutoDlOcrClient, ScanClientError
from test_scan_workflow import _make_pdf


def client_for_test():
    model = dict(pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="test")
    return AutoDlOcrClient(base_url="http://fixture", batch_pages=2, sub_workers=1, model_identity=model)


def run_fixture(root, client, seen, stop=None, **opts):
    def respond(body, **kw):
        if stop is not None and len(seen) >= stop:
            if __name__ == "__main__":
                os._exit(23)
            raise ScanClientError("batch interrupted")
        results = []
        for encoded in body["files"]:
            seen.append(encoded)
            page = hashlib.sha256(encoded.encode()).hexdigest()[:10]
            text = f"Observation {page}. ![fig](imgs/img_in_image_box_10_10_200_200.jpg)"
            results.append(dict(markdown=dict(text=text, images={})))
        return {"result": {"layoutParsingResults": results}}, 1, 1

    with redirect_stdout(io.StringIO()), patch.object(client, "_post_layout_parsing", side_effect=respond):
        return scan_single_pdf(client, root / "book.pdf", root / "out", **opts)


class PageRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "out"
        self.db = self.out / ".ocr-pages.sqlite3"
        self.pdf = self.root / "book.pdf"
        _make_pdf(self.pdf, pages=5)

    def damage_output(self):
        (self.out / "document.md").unlink()
        next((self.out / "zips").glob("*.zip")).write_bytes(b"broken")

    def test_process_death_and_restart(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        result = subprocess.run([sys.executable, __file__, str(self.root)], env=env, timeout=30)
        self.assertEqual(result.returncode, 23)
        with closing(connect(self.db)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT state FROM ocr_pages ORDER BY page")],
                             ["verified"] * 2 + ["running"] * 3)
        seen = []
        report = run_fixture(self.root, client_for_test(), seen)
        self.assertEqual(len(seen), 3)
        self.assertEqual(report["chunks"][0]["bandwidth"]["cachedPages"], 2)
        self.assertEqual(report["merge"]["totalMergedPages"], 5)
        self.assertEqual(report["merge"]["totalAssets"], 5)
        self.assertTrue(run_fixture(self.root, client_for_test(), seen)["skipped"])
        self.assertEqual(len(seen), 3)

    def test_failed_batch_then_corrupt_single_page(self):
        client, first, rest = client_for_test(), [], []
        with self.assertRaisesRegex(ScanClientError, "interrupted"):
            run_fixture(self.root, client, first, stop=2)
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ocr_pages WHERE state='failed'").fetchone()[0], 3)
        initial = run_fixture(self.root, client, rest)
        self.assertEqual((len(first), len(rest)), (2, 3))
        self.damage_output()
        with closing(connect(self.db)) as db, db:
            db.execute("UPDATE ocr_pages SET artifact=x'00' WHERE page=4")
        seen = []
        repaired = run_fixture(self.root, client, seen)
        self.assertEqual(seen, [rest[1]])
        self.assertEqual(repaired["outputDigest"], initial["outputDigest"])
        self.assertEqual(repaired["chunks"][0]["bandwidth"]["cachedPages"], 4)
        self.damage_output()
        run_fixture(self.root, client, seen)
        self.assertEqual(len(seen), 1)

    def test_parallel_replay_force_and_source_change(self):
        client = client_for_test()
        client.sub_workers = 3
        seen = []
        run_fixture(self.root, client, seen)
        self.damage_output()
        run_fixture(self.root, client, seen)
        self.assertEqual(len(seen), 5)
        run_fixture(self.root, client, seen, force=True)
        self.assertEqual(len(seen), 10)
        client.render_dpi += 10
        run_fixture(self.root, client, seen)
        self.assertEqual(len(seen), 15)
        stamp = self.pdf.stat().st_mtime_ns + 100000000
        os.utime(self.pdf, ns=(stamp, stamp))
        run_fixture(self.root, client, seen)
        self.assertEqual(len(seen), 20)

    @given(st.text(), st.dictionaries(st.text(max_size=12), st.binary(max_size=128), max_size=5))
    def test_binary_checkpoint_roundtrip(self, text, assets):
        telemetry = {"blockCount": 3, "minLayoutScore": 0.7}
        self.assertEqual(_decode(_encode(text, assets, telemetry)), (text, assets, telemetry))

    def test_previous_manifest_and_changed_source_path(self):
        client = client_for_test()
        seen = []
        run_fixture(self.root, client, seen)
        path = self.out / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf8"))
        del manifest["sourceKey"]
        path.write_text(json.dumps(manifest))
        (self.out / "document.md").unlink()
        with closing(connect(self.db)) as db, db:
            db.execute("DELETE FROM ocr_pages")
        run_fixture(self.root, client, seen)
        self.assertEqual(len(seen), 5)
        # Same size and mtime, different path must bypass all three cache layers.
        other = self.root / "other.pdf"
        self.pdf.rename(other)
        with redirect_stdout(io.StringIO()), patch.object(client, "_post_layout_parsing",
                                                        side_effect=ScanClientError("new source")):
            with self.assertRaisesRegex(ScanClientError, "new source"):
                scan_single_pdf(client, other, self.out)

    def test_failed_sqlite_write_rolls_back_batch(self):
        with writer_lock(self.out):
            prepare_journal(self.out)
        with closing(connect(self.db)) as db, db:
            db.execute("""CREATE TRIGGER fail_write BEFORE UPDATE ON ocr_pages
                          WHEN NEW.page=4 AND NEW.state='verified'
                          BEGIN SELECT RAISE(ABORT, 'injected write failure'); END""")
        seen = []
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected write failure"):
            run_fixture(self.root, client_for_test(), seen)
        self.assertFalse((self.out / "document.md").exists())
        with closing(connect(self.db)) as db, db:
            db.execute("DROP TRIGGER fail_write")
            self.assertEqual([r[0] for r in db.execute("SELECT page FROM ocr_pages WHERE state='verified' ORDER BY page")],
                             [1, 2])
        retry = []
        run_fixture(self.root, client_for_test(), retry)
        self.assertEqual(len(retry), 3)
        self.assertEqual(retry[:2], seen[2:])

    def test_competing_claim_rejected(self):
        stat = self.pdf.stat()
        with writer_lock(self.out):
            path = prepare_journal(self.out)
            args = (path, "config", 1, self.pdf, (stat.st_size, stat.st_mtime_ns))
            with PageJournal(*args).claim(2):
                with self.assertRaisesRegex(RuntimeError, "already claimed"), PageJournal(*args).claim(3, True):
                    self.fail("claim unexpectedly succeeded")

    def test_writer_exclusion(self):
        with writer_lock(self.out), self.assertRaisesRegex(RuntimeError, "writer lock"):
            run_fixture(self.root, client_for_test(), [])
        self.assertFalse(self.db.exists())

    @given(st.integers(1, 10), st.integers(1, 20))
    @settings(max_examples=8, deadline=None)
    def test_stale_owner_cannot_partially_commit(self, count, start):
        stat = self.pdf.stat()
        with writer_lock(self.out):
            db_path = prepare_journal(self.out)
            journal = PageJournal(db_path, "scope", start, self.pdf, (stat.st_size, stat.st_mtime_ns))
            with journal.claim(count, force=True):
                with closing(connect(db_path)) as db, db:
                    db.execute("UPDATE ocr_pages SET owner='replacement' WHERE page=?", (start + count - 1,))
                with self.assertRaisesRegex(RuntimeError, "ownership"):
                    journal.save([(i, str(i), {}, None) for i in range(count)])
                with closing(connect(db_path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM ocr_pages WHERE state='verified'").fetchone()[0], 0)


if __name__ == "__main__":
    run_fixture(Path(sys.argv[1]), client_for_test(), [], stop=2)
