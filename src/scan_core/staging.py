"""Versioned staging, leases and retryable cleanup behind one local interface."""
from __future__ import annotations

import json
import os
import posixpath
import shutil
import re
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .sqlite_db import connect, migrate_runtime_schema
from .fingerprints import config_fingerprint


RENDER_RULE_VERSION = 1


def stage_render_fingerprint(*, render_dpi: int, max_long_edge: int, jpeg_quality: int,
                             grayscale: bool, hi_res_pages, book_min_pixels: bool) -> str:
    """Identity of the rendering rules actually used by staged and direct pages."""
    return config_fingerprint({
        'renderRuleVersion': RENDER_RULE_VERSION, 'renderDpi': render_dpi,
        'maxLongEdge': max_long_edge, 'jpegQuality': jpeg_quality,
        'grayscale': grayscale, 'hiResPages': sorted(set(hi_res_pages)),
        'bookMinPixels': bool(book_min_pixels),
    })


def _resolve_ssh_bin() -> str:
    if os.name == 'nt':
        git_ssh = r'C:\Program Files\Git\usr\bin\ssh.exe'
        if os.path.exists(git_ssh):
            return git_ssh
    return shutil.which('ssh') or 'ssh'


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_remote_dir(path: str, stage_id: str | None = None) -> str:
    if not isinstance(path, str) or not path.startswith('/root/autodl-tmp/'):
        raise ValueError('remote path must be below /root/autodl-tmp/')
    if '\x00' in path or posixpath.normpath(path) != path or path.endswith('/'):
        raise ValueError('remote path must be an absolute normalized directory')
    if stage_id is not None and (not re.fullmatch(r'[a-f0-9]{32}', stage_id)
                                 or posixpath.basename(path) != stage_id):
        raise ValueError('remote directory must identify the exact stage generation')
    return path


def remote_command(path: str, *, cleanup: bool = False) -> str:
    """Quote all paths and reject symlink/realpath escapes on the remote host."""
    validate_remote_dir(path)
    q = shlex.quote(path)
    check = f'test "$(realpath -m -- {q})" = {q}'
    if cleanup:
        return f'{check} && rm -rf -- {q}'
    return f'{check} && mkdir -p -- {q} && test "$(realpath -- {q})" = {q} && tar -xf - -C {q}'


def _read_marker(path: Path) -> dict[str, Any] | None:
    try:
        meta = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(meta, dict) or meta.get('schemaVersion') != 2:
            return None
        sid = meta['stageId']
        validate_remote_dir(meta['remoteDir'], sid)
        if not meta.get('sourceFingerprint') or not meta.get('renderFingerprint'):
            return None
        pages = meta['pageCount']
        if isinstance(pages, bool) or not isinstance(pages, int) or pages <= 0:
            return None
        dims = meta['dims']
        if not isinstance(dims, dict) or set(dims) != {str(n) for n in range(1, pages + 1)}:
            return None
        if any(not isinstance(d, list) or len(d) != 2
               or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in d)
               for d in dims.values()):
            return None
        if not meta.get('endpoint') or not meta.get('sshHost'):
            return None
        return meta
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_stage(stage_dir: str | Path, book_id: int, source_fingerprint: str | None = None,
               render_fingerprint: str | None = None) -> dict[str, Any] | None:
    meta = _read_marker(Path(stage_dir) / f'book_{book_id:03d}.json')
    if meta is None or meta.get('bookId') != book_id:
        return None
    if source_fingerprint is not None and meta['sourceFingerprint'] != source_fingerprint:
        return None
    if render_fingerprint is not None and meta['renderFingerprint'] != render_fingerprint:
        return None
    return meta


def _atomic_json(path: Path, meta: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class StageStore:
    def __init__(self, db_path: str | Path, *, clock: Callable[[], float] = time.time):
        self.db_path = db_path
        self.clock = clock
        conn = connect(db_path)
        try:
            migrate_runtime_schema(conn)
        finally:
            conn.close()

    def needs_upload(self, stage_dir: str | Path, book_id: int, source_fingerprint: str,
                     render_fingerprint: str, endpoints: list[str]) -> bool:
        conn = connect(self.db_path)
        try:
            rows = conn.execute('SELECT * FROM stage_artifacts WHERE book_id=?', (book_id,)).fetchall()
            marker = load_stage(stage_dir, book_id, source_fingerprint, render_fingerprint)
            for row in rows:
                if row['status'] == 'uploading' and (row['lease_expires_at'] or 0) > self.clock():
                    return False
                same = (row['source_fingerprint'] == source_fingerprint and row['render_fingerprint'] == render_fingerprint
                        and row['endpoint'] in endpoints)
                if same and row['status'] in ('ready', 'uploading') and marker and marker['stageId'] == row['stage_id'] and marker['remoteDir'] == row['remote_dir']:
                    if row['status'] == 'uploading':
                        conn.execute("UPDATE stage_artifacts SET status='ready',owner_token=NULL,lease_expires_at=NULL,updated_at=? WHERE stage_id=? AND status='uploading' AND lease_expires_at<=?", (_stamp(), row['stage_id'], self.clock()))
                        conn.commit()
                    return False
                if same and row['status'] == 'failed' and (row['retry_after'] or 0) > self.clock():
                    return False
            return True
        finally:
            conn.close()

    def claim(self, book_id: int, source_fingerprint: str, render_fingerprint: str,
              endpoint: str, remote_root: str, stage_dir: str | Path,
              lease_seconds: float = 120, ssh_host: str | None = None) -> dict[str, Any] | None:
        sid, owner = uuid.uuid4().hex, uuid.uuid4().hex
        remote_dir = validate_remote_dir(f'{remote_root.rstrip("/")}/b{book_id:03d}/{sid}', sid)
        conn = connect(self.db_path)
        now = self.clock()
        try:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute('SELECT * FROM stage_artifacts WHERE book_id=? ORDER BY updated_at DESC', (book_id,)).fetchall()
            for row in rows:
                r = dict(row)
                if r['status'] == 'uploading' and (r['lease_expires_at'] or 0) > now:
                    conn.rollback()
                    return None
                same = (r['source_fingerprint'] == source_fingerprint and
                        r['render_fingerprint'] == render_fingerprint and r['endpoint'] == endpoint.rstrip('/'))
                if same and r['status'] in ('ready', 'uploading'):
                    marker = load_stage(stage_dir, book_id, source_fingerprint, render_fingerprint)
                    if marker and marker['stageId'] == r['stage_id'] and marker['remoteDir'] == r['remote_dir']:
                        conn.execute("UPDATE stage_artifacts SET status='ready',owner_token=NULL,lease_expires_at=NULL,updated_at=? WHERE stage_id=?", (_stamp(), r['stage_id']))
                        conn.commit()
                        return None
                if same and r['status'] == 'failed' and (r['retry_after'] or 0) > now:
                    conn.rollback()
                    return None
                if r['status'] in ('uploading', 'failed'):
                    conn.execute("UPDATE stage_artifacts SET status='cleanup_pending',owner_token=NULL,lease_expires_at=NULL,retry_after=NULL,updated_at=? WHERE stage_id=?", (_stamp(), r['stage_id']))
            marker_path = str((Path(stage_dir).resolve() / 'stages' / f'{sid}.json'))
            conn.execute('INSERT INTO stage_artifacts(stage_id,book_id,source_fingerprint,render_fingerprint,endpoint,remote_dir,status,owner_token,lease_expires_at,marker_path,updated_at) VALUES(?,?,?,?,?,?,\'uploading\',?,?,?,?)',
                         (sid, book_id, source_fingerprint, render_fingerprint, endpoint.rstrip('/'), remote_dir, owner, now + lease_seconds, marker_path, _stamp()))
            if ssh_host:
                _atomic_json(Path(marker_path), {'stageId': sid, 'sourceFingerprint': source_fingerprint,
                                                'remoteDir': remote_dir, 'sshHost': ssh_host})
            conn.commit()
            return dict(conn.execute('SELECT * FROM stage_artifacts WHERE stage_id=?', (sid,)).fetchone())
        finally:
            conn.close()

    def renew_lease(self, claim: dict[str, Any], lease_seconds: float = 120) -> bool:
        conn = connect(self.db_path)
        try:
            now = self.clock()
            cur = conn.execute("UPDATE stage_artifacts SET lease_expires_at=?,updated_at=? WHERE stage_id=? AND owner_token=? AND status='uploading' AND lease_expires_at>?", (now + lease_seconds, _stamp(), claim['stage_id'], claim['owner_token'], now))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def ready(self, claim: dict[str, Any], meta: dict[str, Any]) -> None:
        path = Path(claim['marker_path'])
        public = path.parent.parent / f'book_{claim["book_id"]:03d}.json'
        expected = {'schemaVersion': 2, 'stageId': claim['stage_id'], 'bookId': claim['book_id'],
                    'sourceFingerprint': claim['source_fingerprint'], 'renderFingerprint': claim['render_fingerprint'],
                    'endpoint': claim['endpoint'], 'remoteDir': claim['remote_dir']}
        meta = {**meta, **expected}
        conn = connect(self.db_path)
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("SELECT * FROM stage_artifacts WHERE stage_id=? AND owner_token=? AND status='uploading' AND lease_expires_at>?", (claim['stage_id'], claim['owner_token'], self.clock())).fetchone()
            if row is None:
                raise RuntimeError('stage lease ownership lost')
            for key in ('book_id', 'source_fingerprint', 'render_fingerprint', 'endpoint', 'remote_dir', 'marker_path'):
                if row[key] != claim[key]:
                    raise ValueError('stage claim identity differs from stored generation')
            _atomic_json(path, meta)
            if _read_marker(path) is None:
                raise ValueError('stage marker failed completeness validation')
            _atomic_json(public, meta)
            conn.execute("UPDATE stage_artifacts SET status='ready',owner_token=NULL,lease_expires_at=NULL,last_error=NULL,retry_after=NULL,updated_at=? WHERE stage_id=?", (_stamp(), claim['stage_id']))
            conn.commit()
        finally:
            conn.close()

    def fail(self, claim: dict[str, Any], error: str, retry_delay: float | None = None) -> bool:
        conn = connect(self.db_path)
        try:
            if retry_delay is None:
                failures = conn.execute("SELECT COUNT(*) FROM stage_artifacts WHERE book_id=? AND source_fingerprint=? AND render_fingerprint=? AND last_error IS NOT NULL", (claim['book_id'], claim['source_fingerprint'], claim['render_fingerprint'])).fetchone()[0]
                retry_delay = min(300, 15 * (2 ** min(failures, 5)))
            cur = conn.execute("UPDATE stage_artifacts SET status='failed',owner_token=NULL,lease_expires_at=NULL,last_error=?,retry_after=?,updated_at=? WHERE stage_id=? AND owner_token=? AND status='uploading' AND lease_expires_at>?", (str(error), self.clock() + max(0, retry_delay), _stamp(), claim['stage_id'], claim['owner_token'], self.clock()))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def request_cleanup(self, stage_id: str, source_fingerprint: str) -> bool:
        conn = connect(self.db_path)
        try:
            cur = conn.execute("UPDATE stage_artifacts SET status='cleanup_pending',retry_after=NULL,updated_at=? WHERE stage_id=? AND source_fingerprint=? AND status='ready'", (_stamp(), stage_id, source_fingerprint))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def cleanup_pending(self, ssh_runner: Callable[[str, str], Any] | None = None) -> int:
        """Runner accepts (ssh_host, command); failure must raise. Never clears newer markers."""
        def run(host: str, command: str) -> None:
            subprocess.run([_resolve_ssh_bin(), '-T', '-o', 'BatchMode=yes',
                            '-o', 'ConnectTimeout=10', host, command], check=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        runner = ssh_runner or run
        conn = connect(self.db_path)
        cleaned = 0
        try:
            rows = conn.execute("SELECT * FROM stage_artifacts WHERE status='cleanup_pending' AND COALESCE(retry_after,0)<=?", (self.clock(),)).fetchall()
            for row in rows:
                r = dict(row)
                try:
                    # A consumer claims the book before accepting a ready marker. Once
                    # pending, fresh consumers use direct upload; already active readers
                    # retain the directory until their run releases its valid lease.
                    conn.execute('BEGIN IMMEDIATE')
                    pending = conn.execute("SELECT 1 FROM stage_artifacts WHERE stage_id=? AND status='cleanup_pending' AND COALESCE(retry_after,0)<=?", (r['stage_id'], self.clock())).fetchone()
                    reader = conn.execute("""SELECT 1 FROM books b JOIN scan_runs r
                        ON r.run_id=b.active_run_id WHERE b.id=? AND r.status='running'
                        AND r.lease_expires_at>?""", (r['book_id'], self.clock())).fetchone()
                    conn.commit()
                    if pending is None or reader is not None:
                        continue
                    validate_remote_dir(r['remote_dir'], r['stage_id'])
                    version = json.loads(Path(r['marker_path']).read_text(encoding='utf-8'))
                    if version is None or version['stageId'] != r['stage_id'] or version['sourceFingerprint'] != r['source_fingerprint'] or version['remoteDir'] != r['remote_dir']:
                        raise ValueError('cleanup requires matching version marker and SSH host')
                    runner(version['sshHost'], remote_command(r['remote_dir'], cleanup=True))
                    conn.execute('BEGIN IMMEDIATE')
                    public = Path(r['marker_path']).parent.parent / f'book_{r["book_id"]:03d}.json'
                    current = _read_marker(public)
                    if current and current['stageId'] == r['stage_id']:
                        public.unlink(missing_ok=True)
                    conn.execute("UPDATE stage_artifacts SET status='cleaned',last_error=NULL,retry_after=NULL,updated_at=? WHERE stage_id=? AND status='cleanup_pending'", (_stamp(), r['stage_id']))
                    conn.commit()
                    cleaned += 1
                except Exception as exc:
                    conn.rollback()
                    conn.execute("UPDATE stage_artifacts SET last_error=?,retry_after=?,updated_at=? WHERE stage_id=? AND status='cleanup_pending'", (str(exc), self.clock() + 30, _stamp(), r['stage_id']))
                    conn.commit()
            return cleaned
        finally:
            conn.close()
