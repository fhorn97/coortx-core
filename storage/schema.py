#!/usr/bin/env python3
"""schema.py — single source of truth for shared Coortx Core SQLite tables.

Several tables were historically created with copy-pasted CREATE TABLE
statements in multiple modules (screen_captures in mod_trail / neuro_layer /
screen-capture.py; git_commits in session_db / git_commit_sync). Identical
today, but drift between the copies is a latent bug source. This module is the
one canonical definition:

  - TABLES:          {name: [DDL statement, ...]} — CREATE TABLE first, then indexes.
  - EXPECTED_COLUMNS {name: [column, ...]} — used by verify_schema().
  - ensure(conn, *names): idempotently create the named tables on `conn`
    (all of them if no names given).
  - verify_schema(db_path): read-only startup check that WARNS (never ALTERs)
    when a live table's columns differ from the canonical definition.

schema.sql holds the same DDL in plain SQL for humans / external tooling.
Keep the two in sync by hand — they are small and rarely change.

stdlib only (project rule).
"""
import logging
import os
import sqlite3

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

log = logging.getLogger(__name__)

TABLES = {
    "screen_captures": [
        """CREATE TABLE IF NOT EXISTS screen_captures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            filename TEXT NOT NULL,
            app TEXT,
            window_title TEXT,
            ocr_text TEXT,
            UNIQUE(filename)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_captures_ts ON screen_captures(timestamp)",
        "CREATE INDEX IF NOT EXISTS idx_captures_app ON screen_captures(app)",
    ],
    "git_commits": [
        """CREATE TABLE IF NOT EXISTS git_commits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            commit_hash TEXT NOT NULL,
            sid TEXT,
            repo_path TEXT,
            message TEXT,
            timestamp REAL,
            UNIQUE(commit_hash, repo_path)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_git_sid ON git_commits(sid)",
    ],
}

# Canonical column order per table (for verify_schema drift detection).
EXPECTED_COLUMNS = {
    "screen_captures": ["id", "timestamp", "filename", "app", "window_title", "ocr_text"],
    "git_commits": ["id", "commit_hash", "sid", "repo_path", "message", "timestamp"],
}


def ensure(conn, *names):
    """Idempotently create the named tables (+ indexes) on `conn`.

    With no names, ensures every table in TABLES. Commits once at the end.
    """
    for name in (names or TABLES.keys()):
        for stmt in TABLES.get(name, []):
            conn.execute(stmt)
    conn.commit()


def verify_schema(db_path=None):
    """Read-only startup check. WARNS (via logging) on column drift; never ALTERs.

    A missing table is not a warning (fresh install — ensure() creates it on
    first write). Safe to call at startup; never raises.
    """
    if db_path is None:
        db_path = os.environ.get("COORTX_DB_PATH", os.path.join(DATA_DIR, 'coortx.db'))
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception as e:
        log.warning(f"schema.verify_schema: cannot open {db_path} read-only: {e}")
        return
    try:
        for name, expected in EXPECTED_COLUMNS.items():
            try:
                rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
            except Exception as e:
                log.warning(f"schema.verify_schema: table_info({name}) failed: {e}")
                continue
            if not rows:
                continue  # table absent — fresh install, nothing to compare
            actual = [r[1] for r in rows]
            missing = [c for c in expected if c not in actual]
            extra = [c for c in actual if c not in expected]
            if missing or extra:
                log.warning(
                    f"schema.verify_schema: '{name}' column drift — "
                    f"missing={missing} extra={extra} (not auto-fixed; update new installs)"
                )
    finally:
        conn.close()
