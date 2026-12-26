"""Transactional per-page checkpoints. One process owns a book until publication."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path

from book_quality.store import PAGE_SCHEMA_SQL, connect


@contextmanager
def writer_lock(root: Path):
    """The OS releases this lock on process death. Never unlink the locked inode."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".scan.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Cannot acquire scan writer lock for {root}: {exc}") from exc
        yield


def exclusive_scan(scan):
    @wraps(scan)
    def run(client, pdf_path, output_dir, **options):
        if options.get("dry_run"):
            return scan(client, pdf_path, output_dir, **options)
        root = Path(output_dir).resolve()
        if span := options.get("page_range"):
            root /= f"preview_p{span[0]}-{span[1]}"
        with writer_lock(root):
            return scan(client, pdf_path, output_dir, **options)
    return run


def prepare_journal(root: Path) -> Path:
    """Called once under writer_lock. Any running rows belong to a dead writer."""
    path = root / ".ocr-pages.sqlite3"
    with closing(connect(path)) as db, db:
        db.executescript(PAGE_SCHEMA_SQL)
        db.execute("UPDATE ocr_pages SET state='failed', owner=NULL WHERE state='running'")
    return path


def _encode(text, assets, telemetry):
    # JSON escapes embedded newlines. Keep JPEG data binary, without Base64 expansion.
    sizes = [(key, len(value)) for key, value in assets.items()]
    header = json.dumps([text, sizes, telemetry], ensure_ascii=False, separators=(",", ":")).encode()
    return b"".join((header, b"\n", *assets.values()))


def _decode(raw):
    header, data = raw.split(b"\n", 1)
    text, sizes, telemetry = json.loads(header)
    assets, offset = {}, 0
    for key, size in sizes:
        assets[key] = data[offset:offset + size]
        offset += size
    if offset != len(data):
        raise ValueError("Invalid checkpoint image lengths")
    return text, assets, telemetry


class PageJournal:
    def __init__(self, path, scope, start, source, stamp):
        self.path, self.scope, self.start = path, scope, start
        self.source, self.stamp = source, stamp
        self.owner = uuid.uuid4().hex

    def _check_source(self):
        stat = self.source.stat()
        if (stat.st_size, stat.st_mtime_ns) != self.stamp:
            raise RuntimeError("PDF changed during OCR checkpoint")

    @contextmanager
    def claim(self, count, force=False):
        """Only verified rows with intact content survive a restart or failed batch."""
        self._check_source()
        cached = {}
        with closing(connect(self.path)) as db, db:
            if not force:
                for row in db.execute(
                    "SELECT page, digest, artifact FROM ocr_pages WHERE scope=? AND state='verified' "
                    "AND page>=? AND page<?", (self.scope, self.start, self.start + count)
                ):
                    raw = row["artifact"]
                    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != row["digest"]:
                        continue
                    try:
                        cached[row["page"] - self.start] = _decode(raw)
                    except (TypeError, ValueError):
                        continue
            claimed = db.executemany(
                """INSERT INTO ocr_pages(scope,page,state,owner) VALUES (?,?,'running',?)
                   ON CONFLICT(scope,page) DO UPDATE SET state='running',owner=excluded.owner,
                   digest=NULL,artifact=NULL WHERE ocr_pages.state != 'running'""",
                ((self.scope, self.start + i, self.owner) for i in range(count) if i not in cached),
            ).rowcount
            if claimed != count - len(cached):
                raise RuntimeError("Page already claimed")
        try:
            yield cached
        finally:
            with closing(connect(self.path)) as db, db:
                db.execute("UPDATE ocr_pages SET state='failed',owner=NULL WHERE scope=? AND owner=?",
                           (self.scope, self.owner))

    def save(self, pages):
        if not pages:
            return
        rows = []
        for index, text, assets, telemetry in pages:
            raw = _encode(text, assets, telemetry)
            rows.append((hashlib.sha256(raw).hexdigest(), raw, self.scope, self.start + index, self.owner))
        self._check_source()
        with closing(connect(self.path)) as db, db:
            changed = db.executemany(
                """UPDATE ocr_pages SET state='verified',owner=NULL,digest=?,artifact=?
                   WHERE scope=? AND page=? AND owner=? AND state='running'""", rows
            ).rowcount
            if changed != len(rows):
                raise RuntimeError("Page checkpoint ownership changed")
            self._check_source()
