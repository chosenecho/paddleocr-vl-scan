import concurrent.futures
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import db
from scan_core.models import LeaseLostError
from scan_core.run_store import RunStore
from scan_core.sqlite_db import connect


def plan(index=1, start=1, end=2):
    return {'index': index, 'startPage': start, 'endPage': end, 'cacheFingerprint': f'{start}:{end}'}


class RunStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'scan.db'
        conn = db.init_db(self.path)
        conn.execute("""INSERT INTO books(id,file_name,file_path,file_ext,file_size_bytes,file_size_mb,status,created_at,updated_at)
            VALUES(1,'book.pdf','book.pdf','.pdf',10,0,'pending','now','now')""")
        conn.commit()
        conn.close()
        self.store = RunStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, sql, params=()):
        conn = connect(self.path)
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def expire(self):
        conn = connect(self.path)
        conn.execute('UPDATE scan_runs SET lease_expires_at=0')
        conn.commit()
        conn.close()

    def test_simultaneous_claim_has_one_owner(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            claims = list(pool.map(lambda _: self.store.claim_book(1, 'src', 'cfg'), range(2)))
        self.assertEqual(sum(c is not None for c in claims), 1)

    def test_takeover_preserves_plan_and_fences_old_owner(self):
        old = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(old, [plan()])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=old,
            chunk_record={'plan': plan(), 'status': 'done'})
        self.expire()
        new = self.store.claim_book(1, 'src', 'cfg')
        self.assertEqual(old.run_id, new.run_id)
        self.assertNotEqual(old.owner_token, new.owner_token)
        self.store.replace_plan(new, [plan()])
        self.assertEqual(self.rows('SELECT status FROM scan_chunks')[0]['status'], 'done')
        for action in (lambda: self.store.assert_owned(old), lambda: self.store.finish_book(old, {}),
                       lambda: self.store.complete_book(old, {}, []),
                       lambda: self.store.fail_run(old, 'stale'), lambda: db.sync_book_scan_state(self.path, 'book.pdf', run_claim=old, status='failed')):
            with self.assertRaises(LeaseLostError):
                action()
        self.assertFalse(self.store.renew_lease(old))

    def test_completed_cache_added_after_planning_survives_resume(self):
        bare_plan = {'index': 1, 'startPage': 1, 'endPage': 2}
        old = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(old, [bare_plan])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=old,
            chunk_record={'plan': bare_plan, 'status': 'done', 'cacheFingerprint': 'computed-cache'})
        self.store.fail_run(old, 'interrupted')
        new = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(new, [bare_plan])
        self.assertEqual(self.rows('SELECT status,cache_fingerprint FROM scan_chunks')[0],
                         {'status': 'done', 'cache_fingerprint': 'computed-cache'})

    def test_full_resume_survives_intervening_preview(self):
        old = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(old, [plan()])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=old,
            chunk_record={'plan': plan(), 'status': 'done'})
        self.store.fail_run(old, 'interrupted')
        preview = self.store.claim_book(1, 'src', 'preview-cfg', mode='preview')
        self.assertIsNone(self.store.claim_book(1, 'src', 'cfg'))
        self.store.finish_book(preview, {})
        resumed = self.store.claim_book(1, 'src', 'cfg')
        self.assertEqual(resumed.run_id, old.run_id)
        self.assertNotEqual(resumed.owner_token, old.owner_token)
        self.store.replace_plan(resumed, [plan()])
        self.assertEqual(self.rows('SELECT status FROM scan_chunks')[0]['status'], 'done')
        with self.assertRaises(LeaseLostError):
            self.store.finish_book(old, {})

    def test_expired_full_resume_survives_intervening_preview(self):
        old = self.store.claim_book(1, 'src', 'cfg')
        self.expire()
        preview = self.store.claim_book(1, 'src', 'preview-cfg', mode='preview')
        self.store.finish_book(preview, {})
        resumed = self.store.claim_book(1, 'src', 'cfg')
        self.assertEqual(resumed.run_id, old.run_id)

    def test_changed_plan_removes_old_chunks_and_pages(self):
        claim = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(claim, [plan(), plan(2, 3, 4)])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim,
            chunk_record={'plan': plan(), 'status': 'done'}, page_records=[{
                'pageNumber': 1, 'chunkIndex': 1, 'chunkKey': 'old', 'localPageNumber': 1, 'pageMdPath': 'old.md'}])
        self.store.replace_plan(claim, [plan(1, 1, 4)])
        self.assertEqual(len(self.rows('SELECT * FROM scan_chunks')), 1)
        self.assertEqual(self.rows('SELECT status,run_id FROM scan_chunks')[0], {'status': 'pending', 'run_id': claim.run_id})
        self.assertEqual(self.rows('SELECT * FROM scan_pages'), [])
        self.assertEqual(self.rows('SELECT total_chunks,done_chunks FROM books')[0], {'total_chunks': 1, 'done_chunks': 0})

    def test_preview_preserves_whole_book_scan_state(self):
        conn = connect(self.path)
        conn.execute("UPDATE books SET status='done',output_dir='published',done_chunks=5,total_chunks=5")
        conn.commit()
        conn.close()
        claim = self.store.claim_book(1, 'src', 'cfg', mode='preview')
        self.store.replace_plan(claim, [plan()])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim, status='scanning', plans=[plan()])
        self.store.finish_book(claim, {'outputDir': 'preview'})
        self.assertEqual(self.rows('SELECT status,output_dir,total_chunks,done_chunks FROM books')[0],
                         {'status': 'done', 'output_dir': 'published', 'total_chunks': 5, 'done_chunks': 5})

    def test_input_change_blocks_publish_and_all_state_writes(self):
        claim = self.store.claim_book(1, 'src', 'cfg')
        conn = connect(self.path)
        conn.execute('UPDATE books SET input_changed=1')
        conn.commit()
        conn.close()
        with self.assertRaises(LeaseLostError):
            self.store.finish_book(claim, {})
        with self.assertRaises(LeaseLostError):
            db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim, status='done')
        self.store.fail_run(claim, 'input changed')
        new = self.store.claim_book(1, 'newsrc', 'cfg')
        self.assertNotEqual(new.run_id, claim.run_id)

    def test_heartbeat_renews_during_long_operation(self):
        store = RunStore(self.path, lease_seconds=0.15)
        claim = store.claim_book(1, 'src', 'cfg')
        with store.heartbeat(claim):
            time.sleep(0.35)
            store.assert_owned(claim)
        store.finish_book(claim, {'outputDir': 'out', 'merge': {'documentMd': 'out/document.md', 'totalMergedPages': 2, 'totalAssets': 3}})
        self.assertEqual(self.rows('SELECT status,merged_md_path,total_assets FROM books')[0],
                         {'status': 'done', 'merged_md_path': 'out/document.md', 'total_assets': 3})

    def test_failed_page_write_rolls_back_chunk_commit(self):
        claim = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(claim, [plan()])
        with self.assertRaises(KeyError):
            db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim,
                chunk_record={'plan': plan(), 'status': 'done'}, page_records=[{'pageNumber': 1}])
        self.assertEqual(self.rows('SELECT status FROM scan_chunks')[0]['status'], 'pending')
        self.assertEqual(self.rows('SELECT done_chunks FROM books')[0]['done_chunks'], 0)

    def test_new_source_replaces_run_and_discards_old_done_cache(self):
        old = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(old, [plan()])
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=old,
            chunk_record={'plan': plan(), 'status': 'done'})
        self.store.fail_run(old, 'interrupted')
        conn = connect(self.path)
        conn.execute("UPDATE books SET precheck_policy_fingerprint='oldpolicy'")
        conn.commit()
        conn.close()
        new = self.store.claim_book(1, 'newsrc', 'cfg')
        self.store.replace_plan(new, [plan()])
        self.assertNotEqual(new.run_id, old.run_id)
        self.assertEqual(self.rows('SELECT status,run_id FROM scan_chunks')[0], {'status': 'pending', 'run_id': new.run_id})
        profile = db.get_book_ocr_profile(self.path, 'book.pdf')
        self.assertEqual(profile['activeRunId'], new.run_id)
        self.assertEqual(profile['sourceFingerprint'], 'newsrc')
        self.assertFalse(profile['inputChanged'])
        self.assertIsNone(profile['precheckPolicyFingerprint'])

    def test_atomic_completion_rolls_back_pages_book_and_run_after_late_error(self):
        claim = self.store.claim_book(1, 'src', 'cfg')
        self.store.replace_plan(claim, [plan()])
        old_page = {'pageNumber': 1, 'chunkIndex': 1, 'chunkKey': 'part_01_p0001-0002',
                    'localPageNumber': 1, 'pageMdPath': 'old.md'}
        db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim, page_records=[old_page])
        conn = connect(self.path)
        conn.execute('UPDATE books SET total_merged_pages=7,total_assets=11')
        conn.execute("""CREATE TRIGGER interrupt_completion BEFORE UPDATE OF status ON scan_runs
            WHEN NEW.status='done' BEGIN SELECT RAISE(ABORT,'injected completion failure'); END""")
        conn.commit()
        conn.close()
        report = {'outputDir': 'new', 'merge': {'documentMd': 'new/document.md', 'totalMergedPages': 2, 'totalAssets': 3}}
        new_page = {**old_page, 'pageMdPath': 'new.md'}
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected completion failure'):
            self.store.complete_book(claim, report, [new_page])
        self.assertEqual(self.rows('SELECT page_md_path,run_id FROM scan_pages')[0],
                         {'page_md_path': 'old.md', 'run_id': claim.run_id})
        self.assertEqual(self.rows('SELECT status,total_merged_pages,total_assets,active_run_id FROM books')[0],
                         {'status': 'pending', 'total_merged_pages': 7, 'total_assets': 11, 'active_run_id': claim.run_id})
        self.assertEqual(self.rows('SELECT status FROM scan_runs')[0]['status'], 'running')
        conn = connect(self.path)
        conn.execute('DROP TRIGGER interrupt_completion')
        conn.commit()
        conn.close()
        self.store.complete_book(claim, report, [new_page])
        self.assertEqual(self.rows('SELECT page_md_path FROM scan_pages')[0]['page_md_path'], 'new.md')
        self.assertEqual(self.rows('SELECT status,total_merged_pages,total_assets,active_run_id FROM books')[0],
                         {'status': 'done', 'total_merged_pages': 2, 'total_assets': 3, 'active_run_id': None})
        self.assertEqual(self.rows('SELECT status FROM scan_runs')[0]['status'], 'done')

    def test_caller_connection_remains_open_and_uncommitted(self):
        claim = self.store.claim_book(1, 'src', 'cfg')
        conn = connect(self.path)
        try:
            conn.execute('BEGIN IMMEDIATE')
            db.sync_book_scan_state(self.path, 'book.pdf', run_claim=claim, status='scanning', _connection=conn)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(conn.execute('SELECT status FROM books').fetchone()[0], 'scanning')
            self.assertEqual(self.rows('SELECT status FROM books')[0]['status'], 'pending')
            conn.rollback()
            self.assertEqual(conn.execute('SELECT status FROM books').fetchone()[0], 'pending')
        finally:
            conn.close()

    def test_atomic_preview_completion_preserves_full_page_records(self):
        db.sync_book_scan_state(self.path, 'book.pdf', page_records=[{
            'pageNumber': 1, 'chunkIndex': 1, 'chunkKey': 'original', 'localPageNumber': 1, 'pageMdPath': 'original.md'}])
        claim = self.store.claim_book(1, 'src', 'cfg', mode='preview')
        self.store.complete_book(claim, {'outputDir': 'preview'}, [])
        self.assertEqual(self.rows('SELECT page_md_path FROM scan_pages')[0]['page_md_path'], 'original.md')
        self.assertEqual(self.rows('SELECT status FROM books')[0]['status'], 'pending')
        self.assertEqual(self.rows('SELECT status FROM scan_runs')[0]['status'], 'done')

    def test_legacy_plan_replacement_clears_obsolete_results(self):
        db.sync_book_scan_state(self.path, 'book.pdf', plans=[plan(), plan(2, 3, 4)])
        db.sync_book_scan_state(self.path, 'book.pdf', plans=[plan(1, 1, 4)])
        self.assertEqual(len(self.rows('SELECT * FROM scan_chunks')), 1)


if __name__ == '__main__':
    unittest.main()
