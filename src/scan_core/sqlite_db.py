"""SQLite connection policy and transactional, additive runtime migrations."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def connect(db_path: Path | str = "scan_state.db") -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA temp_store = MEMORY")
    except BaseException:
        conn.close()
        raise
    return conn


def migrate_runtime_schema(conn: sqlite3.Connection) -> None:
    """Extend available business tables without committing a caller transaction."""
    nested = conn.in_transaction
    conn.execute("SAVEPOINT runtime_schema" if nested else "BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS scan_runs (
            run_id TEXT PRIMARY KEY, book_id INTEGER NOT NULL REFERENCES books(id),
            mode TEXT NOT NULL, source_fingerprint TEXT NOT NULL,
            config_fingerprint TEXT NOT NULL, plan_fingerprint TEXT,
            status TEXT NOT NULL, owner_token TEXT NOT NULL, lease_expires_at REAL NOT NULL,
            started_at TEXT NOT NULL, completed_at TEXT, last_error TEXT, report_json TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_scan_runs_book ON scan_runs(book_id, status)")
        conn.execute("""CREATE TABLE IF NOT EXISTS stage_artifacts (
            stage_id TEXT PRIMARY KEY, book_id INTEGER NOT NULL REFERENCES books(id),
            source_fingerprint TEXT NOT NULL, render_fingerprint TEXT NOT NULL,
            endpoint TEXT NOT NULL, remote_dir TEXT NOT NULL, status TEXT NOT NULL,
            owner_token TEXT, lease_expires_at REAL, marker_path TEXT, last_error TEXT,
            updated_at TEXT NOT NULL, retry_after REAL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_stage_artifacts_book ON stage_artifacts(book_id, status)")
        first_migration = conn.execute("SELECT 1 FROM schema_migrations WHERE version=1").fetchone() is None
        additions = {
            "books": {"source_fingerprint": "TEXT", "precheck_policy_fingerprint": "TEXT",
                      "active_run_id": "TEXT", "input_changed": "INTEGER NOT NULL DEFAULT 0",
                      "output_provenance": "TEXT"},
            "scan_chunks": {"run_id": "TEXT", "cache_fingerprint": "TEXT"},
            "scan_pages": {"run_id": "TEXT"},
            "scan_runs": {"last_error": "TEXT", "report_json": "TEXT"},
            "stage_artifacts": {"retry_after": "REAL"},
        }
        for table, columns in additions.items():
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not existing:
                continue
            for name, definition in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            if first_migration and table == "books" and "status" in existing:
                conn.execute("UPDATE books SET output_provenance='legacy_unverified' WHERE status='done' AND output_provenance IS NULL AND active_run_id IS NULL")
                conn.execute("UPDATE books SET status='pending' WHERE status='scanning' AND active_run_id IS NULL")
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES (1,?)", (datetime.now(timezone.utc).isoformat(),))
        conn.execute("RELEASE runtime_schema" if nested else "COMMIT")
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO runtime_schema")
            conn.execute("RELEASE runtime_schema")
        else:
            conn.rollback()
        raise
