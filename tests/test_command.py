import io
import json
import os
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from book_quality import command, jobs, scan_runtime
from book_quality.page_journal import writer_lock


HEALTH = {"modelIdentity": {"model": "PaddleOCR-VL-1.8-0.9B", "backend": "vllm-server",
                            "policy": "fixture", "pipeline": "v1.8"}}


class Commands(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, SCAN_CONFIG_DIR=str(self.root / "config")))
        self.enterContext(patch.object(scan_runtime.AutoDlOcrClient, "health", return_value=HEALTH))
        self.enterContext(redirect_stderr(io.StringIO()))
        Path("books").mkdir()

    def call(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(command.main(args), code, out.getvalue())
        return out.getvalue()

    def status(self, code=0):
        return json.loads(self.call("status", code=code))

    def test_empty_no_gateway_and_frozen_queue(self):
        self.call("run", "books", "--server", "missing")
        self.assertEqual(self.status()["state"], "empty")
        Path("books/late.pdf").touch()
        self.call("resume")
        self.assertEqual(self.status()["total"], 0)

    def test_partial_and_resume_elsewhere(self):
        Path("books/a.pdf").touch()
        Path("books/b.pdf").touch()
        with patch.object(scan_runtime, "scan_single_pdf", side_effect=[
                {"skipped": True}, ValueError("private detail")]):
            self.call("run", "books", "--force", code=1)
        state = self.status(1)
        self.assertEqual((state["state"], state["failed"], state["skipped"]), ("partial", 1, 1))
        self.assertNotIn("private detail", (jobs.home() / "job.json").read_text())
        Path("books/late.pdf").touch()
        with chdir("books"), patch.object(scan_runtime, "scan_single_pdf", return_value={"skipped": True}) as scan:
            self.call("resume")
            self.assertEqual(scan.call_count, 2)
            self.assertFalse(scan.call_args.kwargs["force"])
            self.assertEqual(self.status()["skipped"], 2)
            self.assertEqual(Path.cwd(), self.root / "books")

    def test_interrupted_process(self):
        script = """
import os
from book_quality import command, scan_runtime
def abort(args, job):
    job.queue(lambda: [])
    os._exit(17)
scan_runtime.execute = abort
command.main(['run', 'books'])
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(self.status(130)["state"], "interrupted")
        self.call("resume")
        self.assertEqual(self.status()["attempt"], 2)

    def test_live_progress_duplicates_and_cancel(self):
        Path("books/a.pdf").touch()

        def work(client, path, out, observer, **kwargs):
            observer.plan(path, 4)
            observer.last = 0
            observer.pages(path, [1, 1, 2])
            status = self.status()
            self.assertEqual(status["state"], "running")
            self.assertEqual(next(iter(status["active"].values()))["pages"], 2)
            self.assertIsNotNone(status["etaSec"])
            self.assertAlmostEqual(status["estimatedYuan"], status["elapsedSec"], delta=0.02)
            raise KeyboardInterrupt

        with patch.object(scan_runtime, "scan_single_pdf", work):
            self.call("run", "books", "--hourly-yuan", "3600", code=130)
        state = self.status(130)
        self.assertEqual((state["state"], state["running"], state["pending"]), ("cancelled", 0, 1))

    def test_writer_lock(self):
        self.call("run", "books")
        with writer_lock(jobs.home()):
            self.call("resume", code=1)
        self.assertEqual(self.status()["attempt"], 1)

    def test_config_and_overrides(self):
        path = Path(self.call("config", "init").strip())
        path.write_text('[scan]\nmode="balanced"\noutput="out"\nservers=["gpu"]\nhourly_yuan=1.58')
        self.call("config", "init", code=1)
        self.call("run", "books", "--routing", "shadow", "--server", "local")
        options = jobs.read_job(jobs.home())["options"]
        self.assertEqual(options["server"], ["local"])
        self.assertEqual(options["output"], str(path.parent / "out"))
        self.assertIsNone(options["mode"])
        self.assertEqual(options["hourly_yuan"], 1.58)
        path.write_text("[scan]\nbook_workers=false")
        self.call("run", "books", code=1)
        self.call("resume")

    def test_reject_credentials_before_saving(self):
        self.call("run", "books", "--base-url", "http://user:secret@localhost", code=1)
        with self.assertRaises(SystemExit) as raised:
            self.call("run", "books", "--extra-payload", '{"token":"secret"}')
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse((jobs.home() / "job.json").exists())

    def test_legacy_documents(self):
        self.assertFalse(command.legacy({"output_dir": None}))
        row = {"output_dir": "books"}
        Path("books/document.md").touch()
        self.assertTrue(command.legacy(row))
        Path("books/report.json").write_text(json.dumps(HEALTH))
        self.assertFalse(command.legacy(row))
