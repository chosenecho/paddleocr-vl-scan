import concurrent.futures
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scan_core.sqlite_db import connect, migrate_runtime_schema


class SQLiteRuntimeTests(unittest.TestCase):
    def test_policy_and_concurrent_additive_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.db'
            conn = connect(path)
            conn.execute("CREATE TABLE books(id INTEGER PRIMARY KEY,status TEXT)")
            conn.execute("INSERT INTO books VALUES(1,'done')")
            conn.commit()
            conn.close()
            def migrate():
                db = connect(path)
                try:
                    migrate_runtime_schema(db)
                    return db.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0]
                finally:
                    db.close()
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                self.assertEqual(list(pool.map(lambda _: migrate(), range(2))), [1, 1])
            db = connect(path)
            try:
                self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
                self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone()[0], 1)
                self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 30000)
                self.assertEqual(db.execute('PRAGMA temp_store').fetchone()[0], 2)
                self.assertEqual(db.execute('SELECT output_provenance FROM books').fetchone()[0], 'legacy_unverified')
                columns = {r[1] for r in db.execute('PRAGMA table_info(stage_artifacts)')}
                self.assertIn('retry_after', columns)
            finally:
                db.close()

    def test_version_record_does_not_hide_late_tables_or_optional_columns(self):
        conn = sqlite3.connect(':memory:')
        try:
            conn.execute('CREATE TABLE books(id INTEGER PRIMARY KEY,status TEXT)')
            conn.execute("INSERT INTO books VALUES(1,'scanning')")
            conn.commit()
            migrate_runtime_schema(conn)
            self.assertEqual(conn.execute('SELECT status,input_changed FROM books').fetchone(), ('pending', 0))
            conn.execute('CREATE TABLE scan_chunks(id INTEGER PRIMARY KEY)')
            conn.execute('CREATE TABLE scan_pages(id INTEGER PRIMARY KEY)')
            conn.execute('ALTER TABLE stage_artifacts DROP COLUMN retry_after')
            conn.execute('ALTER TABLE scan_runs DROP COLUMN report_json')
            conn.execute("UPDATE books SET status='scanning'")
            conn.commit()
            migrate_runtime_schema(conn)
            self.assertEqual(conn.execute('SELECT status,input_changed FROM books').fetchone(), ('scanning', 0))
            for table, required in [('scan_chunks', {'run_id','cache_fingerprint'}),
                                    ('scan_pages', {'run_id'}), ('stage_artifacts', {'retry_after'}),
                                    ('scan_runs', {'report_json','last_error'})]:
                self.assertTrue(required <= {r[1] for r in conn.execute(f'PRAGMA table_info({table})')})
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0], 1)
        finally:
            conn.close()

    def test_nested_migration_does_not_commit_caller_transaction(self):
        conn = sqlite3.connect(':memory:')
        try:
            conn.execute('CREATE TABLE books(id INTEGER PRIMARY KEY)')
            conn.execute('INSERT INTO books VALUES(1)')
            migrate_runtime_schema(conn)
            conn.rollback()
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM books').fetchone()[0], 0)
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='scan_runs'").fetchone())
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
