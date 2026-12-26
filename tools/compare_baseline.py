"""Check report and SQLite compatibility against the local b504c85 revision."""
from contextlib import closing
from itertools import product
from pathlib import Path
from random import Random
import subprocess
import sys
import tempfile
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from book_quality.discovery import DiscoveredBook
from book_quality.store import QualityStore
from ocr_client import evaluate_chunk_markdown_quality


def baseline(filename):
    source = subprocess.check_output(["git", "show", f"b504c85:{filename}"], cwd=ROOT)
    module = ModuleType("baseline")
    exec(compile(source, filename, "exec"), module.__dict__)
    return module


def replay(store, sequence):
    book = DiscoveredBook(1, "a.pdf", Path("a.pdf"), ".pdf", 100, .01, True)
    store.init_schema()
    snapshots = []
    for operation in sequence:
        if operation == "scan":
            with closing(store.connect()) as db, db:
                db.execute("UPDATE books SET status='scanning', last_error='existing'")
        elif operation == "fail":
            store.upsert_pdf_error(book, "bad PDF")
        else:
            store.upsert_skipped_file(book)
        with closing(store.connect()) as db:
            snapshots.append([{k: v for k, v in dict(row).items() if not k.endswith("_at")}
                              for row in db.execute("SELECT * FROM books")])
            snapshots.append([tuple(row) for row in db.execute(
                "SELECT book_id,event_type,detail_json FROM scan_events ORDER BY rowid")])
    return snapshots


if __name__ == "__main__":
    old = baseline("ocr_client.py")
    rng = Random(180)
    for _ in range(1000):
        texts = rng.choices(["", "x", "text from a scientific article", "公式与实验",
                             "repeated lines\n" * 20, "\ufffd" * 10, "<table>", "$$\nx+y"], k=rng.randrange(15))
        counts = rng.choices([0, 0, 1, 2], k=len(texts))
        telemetry = [dict(avgLayoutScore=rng.choice([0.2, 0.5, 0.9]), blockCount=2) for t in texts]
        args = ("stable", texts, counts, telemetry)
        if evaluate_chunk_markdown_quality(*args) != old.evaluate_chunk_markdown_quality(*args):
            raise AssertionError(args)
    print("1000 identical quality reports")
    prior = baseline("src/book_quality/store.py")
    with tempfile.TemporaryDirectory() as tmp:
        for i, actions in enumerate(product(("fail", "skip", "scan"), repeat=3)):
            original = replay(prior.QualityStore(Path(tmp) / f"old{i}.db"), actions)
            current = replay(QualityStore(Path(tmp) / f"new{i}.db"), actions)
            if original != current:
                raise AssertionError(actions)
    print("27 identical SQLite state and event sequences")
