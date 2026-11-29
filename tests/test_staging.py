import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scan_core.sqlite_db import connect
from scan_core.staging import (StageStore, load_stage, remote_command, validate_remote_dir,
                               stage_render_fingerprint, RENDER_RULE_VERSION)


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'state.db'
        self.stage = self.root / 'staged'
        conn = connect(self.db)
        conn.execute('CREATE TABLE books(id INTEGER PRIMARY KEY,status TEXT)')
        conn.execute("INSERT INTO books VALUES(1,'pending')")
        conn.commit()
        conn.close()
        self.now = 1000.0
        self.store = StageStore(self.db, clock=lambda: self.now)

    def claim(self, source='source', render='render', owner_store=None):
        return (owner_store or self.store).claim(1, source, render, 'http://node',
                                                '/root/autodl-tmp/stage with quote\'s', self.stage,
                                                lease_seconds=30, ssh_host='node')

    def ready(self, claim):
        self.store.ready(claim, {'sshHost': 'node', 'pageCount': 2,
                                 'dims': {'1': [10, 20], '2': [10, 20]}})

    def status(self, sid):
        conn = connect(self.db)
        try:
            return dict(conn.execute('SELECT * FROM stage_artifacts WHERE stage_id=?', (sid,)).fetchone())
        finally:
            conn.close()

    def prepare_preupload_book(self):
        import preupload
        pdf = self.root / 'prechecked.pdf'
        pdf.write_bytes(b'old source')
        fp = preupload.file_fingerprint(pdf)
        conn = connect(self.db)
        try:
            for name, sqltype in [('file_name', 'TEXT'), ('file_path', 'TEXT'),
                                  ('file_ext', 'TEXT'), ('page_count', 'INTEGER'),
                                  ('file_size_bytes', 'INTEGER'), ('min_pixels', 'INTEGER')]:
                conn.execute(f'ALTER TABLE books ADD COLUMN {name} {sqltype}')
            conn.execute("""UPDATE books SET file_name=?,file_path=?,file_ext='.pdf',
                page_count=2,file_size_bytes=?,min_pixels=602112,
                source_fingerprint=?,precheck_policy_fingerprint='policy-current' WHERE id=1""",
                         (pdf.name, str(pdf), pdf.stat().st_size, fp))
            conn.execute('CREATE TABLE book_sampled_pages(book_id INTEGER,page_number INTEGER,effective_dpi REAL)')
            conn.execute('INSERT INTO book_sampled_pages VALUES(1,1,90)')
            conn.commit()
        finally:
            conn.close()
        return pdf, fp

    def test_preupload_skips_replaced_source_until_current_precheck(self):
        import preupload
        pdf, old_fp = self.prepare_preupload_book()
        original = preupload._load_books_to_stage(self.db, self.root, statuses=('pending',))
        self.assertEqual(original[0]['hiResPages'], {1})
        self.assertTrue(original[0]['bookMinPixels'])
        pdf.write_bytes(b'new source')
        with patch('builtins.print') as output:
            self.assertEqual(preupload._load_books_to_stage(self.db, self.root, statuses=('pending',)), [])
        self.assertIn('预检来源指纹不一致', output.call_args.args[0])
        new_fp = preupload.file_fingerprint(pdf)
        conn = connect(self.db)
        conn.execute('UPDATE books SET source_fingerprint=?,min_pixels=NULL WHERE id=1', (new_fp,))
        conn.execute('DELETE FROM book_sampled_pages WHERE book_id=1')
        conn.execute('INSERT INTO book_sampled_pages VALUES(1,2,100)')
        conn.commit()
        conn.close()
        refreshed = preupload._load_books_to_stage(self.db, self.root, statuses=('pending',), book_id=1)
        self.assertEqual(refreshed[0]['sourceFingerprint'], new_fp)
        self.assertNotEqual(refreshed[0]['sourceFingerprint'], old_fp)
        self.assertEqual(refreshed[0]['hiResPages'], {2})
        self.assertFalse(refreshed[0]['bookMinPixels'])
        self.assertEqual(original[0]['hiResPages'], {1})  # queued snapshots need worker refresh.

    def test_preupload_waits_for_policy_source_and_input_changed(self):
        import preupload
        pdf, fp = self.prepare_preupload_book()
        for field, value, reason in [('precheck_policy_fingerprint', None, '缺少预检策略'),
                                     ('source_fingerprint', None, '缺少预检来源'),
                                     ('input_changed', 1, '来源已标记变更')]:
            conn = connect(self.db)
            conn.execute("UPDATE books SET source_fingerprint=?,precheck_policy_fingerprint='current',input_changed=0 WHERE id=1", (fp,))
            conn.execute(f'UPDATE books SET {field}=? WHERE id=1', (value,))
            conn.commit()
            conn.close()
            with patch('builtins.print') as output:
                self.assertEqual(preupload._load_books_to_stage(self.db, self.root, statuses=('pending',)), [])
            self.assertIn(reason, output.call_args.args[0])

    def test_marker_deletion_and_config_change_are_rediscovered(self):
        first = self.claim()
        self.ready(first)
        self.assertFalse(self.store.needs_upload(self.stage, 1, 'source', 'render', ['http://node']))
        self.assertIsNone(load_stage(self.stage, 1, 'other'))
        self.assertTrue(self.store.needs_upload(self.stage, 1, 'source', 'other', ['http://node']))
        (self.stage / 'book_001.json').unlink()
        self.assertTrue(self.store.needs_upload(self.stage, 1, 'source', 'render', ['http://node']))
        second = self.claim()
        self.assertNotEqual(first['stage_id'], second['stage_id'])
        self.assertNotEqual(first['remote_dir'], second['remote_dir'])

    def test_repeated_failed_uploads_retry_after_backoff(self):
        for attempt in range(4):
            claim = self.claim()
            self.assertIsNotNone(claim)
            self.assertTrue(self.store.fail(claim, 'mock SSH failure', retry_delay=15))
            self.assertIsNone(self.claim())
            self.assertFalse(self.store.needs_upload(self.stage, 1, 'source', 'render', ['http://node']))
            self.now += 16
            self.assertTrue(self.store.needs_upload(self.stage, 1, 'source', 'render', ['http://node']))
        self.assertIsNotNone(self.claim())

    def test_ownership_and_expired_owner_cannot_publish(self):
        claim = self.claim()
        other = StageStore(self.db, clock=lambda: self.now)
        self.assertIsNone(self.claim(owner_store=other))
        forged = {**claim, 'owner_token': 'wrong'}
        self.assertFalse(self.store.renew_lease(forged))
        self.assertFalse(self.store.fail(forged, 'wrong'))
        self.now += 31
        replacement = self.claim(owner_store=other)
        self.assertIsNotNone(replacement)
        self.assertFalse(self.store.renew_lease(claim))
        self.assertFalse(self.store.fail(claim, 'stale'))
        with self.assertRaises(RuntimeError):
            self.ready(claim)
        self.assertIsNone(load_stage(self.stage, 1))
        self.ready(replacement)

    def test_cleanup_old_generation_keeps_new_marker_and_directory(self):
        old = self.claim()
        self.ready(old)
        new = self.claim(source='new-source')
        self.ready(new)
        self.assertEqual(self.status(old['stage_id'])['status'], 'ready')
        self.assertFalse(self.store.request_cleanup(old['stage_id'], 'wrong-source'))
        self.assertTrue(self.store.request_cleanup(old['stage_id'], 'source'))
        runner = Mock()
        self.assertEqual(self.store.cleanup_pending(runner), 1)
        command = runner.call_args.args[1]
        self.assertIn(old['stage_id'], command)
        self.assertNotIn(new['stage_id'], command)
        self.assertEqual(load_stage(self.stage, 1)['stageId'], new['stage_id'])
        self.assertEqual(self.status(old['stage_id'])['status'], 'cleaned')
        self.assertEqual(self.status(new['stage_id'])['status'], 'ready')

    def test_cleanup_failure_remains_retryable(self):
        claim = self.claim()
        self.ready(claim)
        self.store.request_cleanup(claim['stage_id'], 'source')
        fail = Mock(side_effect=RuntimeError('mock SSH offline'))
        self.assertEqual(self.store.cleanup_pending(fail), 0)
        self.assertEqual(self.status(claim['stage_id'])['status'], 'cleanup_pending')
        self.assertIn('offline', self.status(claim['stage_id'])['last_error'])
        retry = Mock()
        self.assertEqual(self.store.cleanup_pending(retry), 0)
        self.now += 31
        self.assertEqual(self.store.cleanup_pending(retry), 1)
        self.assertIsNone(load_stage(self.stage, 1))

    def test_concurrent_claims_and_heartbeat(self):
        import concurrent.futures
        other = StageStore(self.db, clock=lambda: self.now)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.claim, owner_store=store) for store in (self.store, other)]
            claims = [f.result() for f in futures]
        winners = [claim for claim in claims if claim is not None]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.now += 25
        self.assertTrue(self.store.renew_lease(winner, lease_seconds=30))
        self.now += 10
        self.assertIsNone(self.claim())
        self.ready(winner)

    def test_failed_partial_upload_keeps_cleanup_identity(self):
        first = self.claim()
        self.assertTrue(self.store.fail(first, 'partial upload', retry_delay=0))
        next_claim = self.claim()
        self.assertNotEqual(first['stage_id'], next_claim['stage_id'])
        runner = Mock()
        self.assertEqual(self.store.cleanup_pending(runner), 1)
        self.assertIn(first['stage_id'], runner.call_args.args[1])
        self.assertNotIn(next_claim['stage_id'], runner.call_args.args[1])

    def test_default_backoff_increases_and_remains_bounded(self):
        delays = []
        for _ in range(4):
            claim = self.claim()
            self.store.fail(claim, 'offline')
            delay = self.status(claim['stage_id'])['retry_after'] - self.now
            delays.append(delay)
            self.now += delay + 1
        self.assertEqual(delays, [15, 30, 60, 120])

    def activate_reader(self, *, mode='preview', lease=None):
        conn = connect(self.db)
        try:
            conn.execute("""INSERT INTO scan_runs(run_id,book_id,mode,source_fingerprint,
                config_fingerprint,status,owner_token,lease_expires_at,started_at)
                VALUES('reader',1,?,'source','config','running','reader-owner',?,'now')""",
                         (mode, self.now + 120 if lease is None else lease))
            conn.execute("UPDATE books SET active_run_id='reader' WHERE id=1")
            conn.commit()
        finally:
            conn.close()

    def test_active_preview_retains_pending_cleanup_until_release(self):
        claim = self.claim()
        self.ready(claim)
        self.activate_reader()
        self.assertTrue(self.store.request_cleanup(claim['stage_id'], 'source'))
        runner = Mock()
        self.assertEqual(self.store.cleanup_pending(runner), 0)
        runner.assert_not_called()
        self.assertEqual(self.status(claim['stage_id'])['status'], 'cleanup_pending')
        self.assertIsNotNone(load_stage(self.stage, 1))
        conn = connect(self.db)
        conn.execute("UPDATE scan_runs SET status='done',lease_expires_at=0 WHERE run_id='reader'")
        conn.execute('UPDATE books SET active_run_id=NULL WHERE id=1')
        conn.commit()
        conn.close()
        self.assertEqual(self.store.cleanup_pending(runner), 1)

    def test_preview_starting_during_cleanup_sees_pending_and_uses_direct(self):
        claim = self.claim()
        self.ready(claim)
        self.store.request_cleanup(claim['stage_id'], 'source')
        consumed = []
        def runner(host, command):
            self.activate_reader()
            # Same ordering as main: claim book, check DB-ready status, then load.
            status = self.status(claim['stage_id'])['status']
            if status == 'ready':
                consumed.append(load_stage(self.stage, 1))
        self.assertEqual(self.store.cleanup_pending(runner), 1)
        self.assertEqual(consumed, [])
        self.assertIsNone(load_stage(self.stage, 1))

    def test_expired_reader_does_not_prevent_cleanup(self):
        claim = self.claim()
        self.ready(claim)
        self.activate_reader(lease=self.now - 1)
        self.store.request_cleanup(claim['stage_id'], 'source')
        self.assertEqual(self.store.cleanup_pending(Mock()), 1)

    def test_shared_render_fingerprint_tracks_effective_inputs(self):
        base = dict(render_dpi=144, max_long_edge=1800, jpeg_quality=75,
                    grayscale=True, hi_res_pages={1, 3}, book_min_pixels=False)
        fp = stage_render_fingerprint(**base)
        self.assertEqual(fp, stage_render_fingerprint(**{**base, 'hi_res_pages': [3, 1, 3]}))
        for key, value in [('render_dpi', 180), ('max_long_edge', 2200),
                           ('jpeg_quality', 90), ('grayscale', False),
                           ('hi_res_pages', {2}), ('book_min_pixels', True)]:
            self.assertNotEqual(fp, stage_render_fingerprint(**{**base, key: value}))

    def test_default_cleanup_ssh_has_timeout_and_no_output_pipes(self):
        import subprocess
        claim = self.claim()
        self.ready(claim)
        self.store.request_cleanup(claim['stage_id'], 'source')
        with patch('scan_core.staging._resolve_ssh_bin', return_value='git-ssh.exe'), patch('scan_core.staging.subprocess.run') as run:
            self.assertEqual(self.store.cleanup_pending(), 1)
        self.assertEqual(run.call_args.args[0][0], 'git-ssh.exe')
        self.assertIn('ConnectTimeout=10', run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs['stdout'], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs['stderr'], subprocess.DEVNULL)
        self.assertNotIn('capture_output', run.call_args.kwargs)

    def test_paths_are_quoted_and_remote_realpath_checked(self):
        claim = self.claim()
        command = remote_command(claim['remote_dir'], cleanup=True)
        self.assertIn('realpath -m --', command)
        self.assertIn("'\"'\"'", command)
        self.assertIn('rm -rf --', command)
        self.assertNotIn('rm -rf', remote_command(claim['remote_dir']))
        for bad in ('/root/autodl-tmp', '/etc/a', '/root/autodl-tmp/../etc', '/root/autodl-tmp/a/../../etc'):
            with self.assertRaises(ValueError):
                validate_remote_dir(bad)
        with self.assertRaises(ValueError):
            validate_remote_dir(claim['remote_dir'], 'a' * 32)

    def test_invalid_or_legacy_marker_is_not_ready(self):
        self.stage.mkdir()
        path = self.stage / 'book_001.json'
        path.write_text(json.dumps({'bookId': 1, 'remoteDir': '/root/autodl-tmp/old'}))
        self.assertIsNone(load_stage(self.stage, 1))
        claim = self.claim()
        with self.assertRaises(ValueError):
            self.store.ready(claim, {'sshHost': 'node', 'pageCount': 2, 'dims': {'1': [10, 20]}})
        self.assertIsNone(load_stage(self.stage, 1))

    def test_publish_crash_window_reconciles_to_ready(self):
        claim = self.claim()
        self.ready(claim)
        conn = connect(self.db)
        conn.execute("UPDATE stage_artifacts SET status='uploading',owner_token='dead',lease_expires_at=0 WHERE stage_id=?", (claim['stage_id'],))
        conn.commit()
        conn.close()
        self.assertFalse(self.store.needs_upload(self.stage, 1, 'source', 'render', ['http://node']))
        self.assertEqual(self.status(claim['stage_id'])['status'], 'ready')

    def test_preupload_mock_ssh_publishes_complete_marker(self):
        import preupload
        pdf = self.root / 'source.pdf'
        pdf.write_bytes(b'mock pdf bytes')
        from scan_core.fingerprints import file_fingerprint
        claim = self.claim(source=file_fingerprint(pdf))
        book = {'bookId': 1, 'filePath': pdf, 'fileName': 'source.pdf', 'hiResPages': set(),
                'bookMinPixels': False, 'fileSizeBytes': pdf.stat().st_size}
        pool = Mock()
        count_future, render_future = Mock(), Mock()
        count_future.result.return_value = 2
        render_future.result.return_value = [(1, b'jpeg1', 10, 20), (2, b'jpeg2', 10, 20)]
        pool.submit.side_effect = [(None, count_future), (None, render_future)]
        proc = Mock()
        proc.stdin = io.BytesIO()
        proc.stderr = io.BytesIO()
        proc.wait.return_value = 0
        with patch.object(preupload.subprocess, 'Popen', return_value=proc) as popen:
            result = preupload._stage_one_book(book, ssh_host='node', endpoint='http://node',
                remote_root='/root/autodl-tmp/stage', stage_dir=self.stage, render_dpi=144,
                max_long_edge=1800, jpeg_quality=75, grayscale=True, render_workers=1,
                render_pool=pool, stage_store=self.store, claim=claim)
        self.assertEqual(result['pages'], 2)
        marker = load_stage(self.stage, 1)
        self.assertEqual(marker['stageId'], claim['stage_id'])
        self.assertEqual(marker['maxLongEdge'], 1800)
        self.assertEqual(marker['hiResPages'], [])
        self.assertFalse(marker['bookMinPixels'])
        self.assertEqual(marker['renderRuleVersion'], RENDER_RULE_VERSION)
        self.assertIn('realpath', popen.call_args.args[0][-1])


if __name__ == '__main__':
    unittest.main()
