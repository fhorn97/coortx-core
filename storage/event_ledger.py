#!/usr/bin/env python3
"""
event_ledger.py — P0 · The Event Ledger (COORTX_BACKEND_EVOLUTION.md §C1)
=========================================================================
One normalized, timestamped event stream every module can write to and read
from. Coortx Core is a timeline machine; this is the timeline's spine.

Contract:
  log_event(source, event_type, ...)  — NEVER raises. A failed log must never
                                        break the action that called it.
  query_events(...)                   — read API for surfaces.
  GET /api/events                     — JSON endpoint (read-only).

Migration stance (additive, no big-bang):
  Existing pipelines keep their tables. New writes ALSO log events here.
  Readers migrate surface-by-surface once coverage is proven.

Module contract: injected page/esc/md/db_ro from the dashboard_v2 harness.
NEVER imports dashboard_v2. Writes use a module-owned WAL connection
(same pattern as packets.py).
"""
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger(__name__)

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

# Injected by harness
page  = None
esc   = None
md    = None
db_ro = None

_DB_PATH = os.environ.get('COORTX_DB_PATH', os.path.join(DATA_DIR, 'coortx.db'))

MODULE = {
    "name": "event_ledger",
    "surface": "system",
    "version": "1.0",
    "depends_on": ["db"],
    "provides": ["events", "log_event", "query_events"],
    "jobs": [],
}

# ---------------------------------------------------------------------------
# Write connection (WAL, module-owned) — mirrors packets.py convention
# ---------------------------------------------------------------------------
_wconn = None
_wlock = threading.Lock()
_schema_ok = False

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  timestamp REAL NOT NULL,
  source TEXT NOT NULL,
  event_type TEXT NOT NULL,
  entity_type TEXT,
  entity_id TEXT,
  project TEXT,
  desktop TEXT,
  title TEXT,
  summary TEXT,
  raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity_type, entity_id);
"""


def _get_wconn():
    """Module-owned write connection with schema ensured. May raise."""
    global _wconn, _schema_ok
    with _wlock:
        if _wconn is None:
            _wconn = sqlite3.connect(_DB_PATH, timeout=5, check_same_thread=False)
            _wconn.execute("PRAGMA journal_mode=WAL")
        if not _schema_ok:
            _wconn.executescript(_SCHEMA)
            _wconn.commit()
            _schema_ok = True
        return _wconn


# ---------------------------------------------------------------------------
# Public write API — the one function everything calls
# ---------------------------------------------------------------------------

def log_event(source, event_type, entity_type=None, entity_id=None,
              project=None, desktop=None, title=None, summary=None,
              raw=None, ts=None):
    """
    Append one event to the ledger. NEVER raises — logging must never break
    the calling action. Returns event id or None.
    """
    try:
        conn = _get_wconn()
        with _wlock:
            cur = conn.execute(
                """INSERT INTO events
                   (timestamp, source, event_type, entity_type, entity_id,
                    project, desktop, title, summary, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (ts or time.time(), str(source), str(event_type),
                 entity_type, str(entity_id) if entity_id is not None else None,
                 project, str(desktop) if desktop is not None else None,
                 title, summary,
                 json.dumps(raw) if raw is not None else None),
            )
            conn.commit()
            return cur.lastrowid
    except Exception:
        log.debug("event_ledger.log_event failed (swallowed by contract)",
                  exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Read API
# ---------------------------------------------------------------------------

def query_events(since=None, until=None, types=None, entity_type=None,
                 entity_id=None, project=None, source=None, limit=200):
    """Read events, newest first. Returns list of dicts. Never raises."""
    try:
        conn = _ro()
        sql = "SELECT * FROM events WHERE 1=1"
        args = []
        if since is not None:
            sql += " AND timestamp >= ?"; args.append(since)
        if until is not None:
            sql += " AND timestamp < ?"; args.append(until)
        if types:
            sql += " AND event_type IN (%s)" % ",".join("?" * len(types))
            args.extend(types)
        if entity_type:
            sql += " AND entity_type = ?"; args.append(entity_type)
        if entity_id is not None:
            sql += " AND entity_id = ?"; args.append(str(entity_id))
        if project:
            sql += " AND project = ?"; args.append(project)
        if source:
            sql += " AND source = ?"; args.append(source)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        args.append(int(limit))
        rows = conn.execute(sql, args).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        log.debug("event_ledger.query_events failed", exc_info=True)
        return []


def last_event_ts():
    """Timestamp of the most recent event, or None. For health checks."""
    try:
        conn = _ro()
        row = conn.execute("SELECT MAX(timestamp) FROM events").fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None


def _ro():
    if db_ro:
        return db_ro()
    c = sqlite3.connect(f"file:{_DB_PATH}?mode=ro", uri=True,
                        check_same_thread=False, timeout=3)
    c.row_factory = sqlite3.Row
    return c


# ---------------------------------------------------------------------------
# API endpoint — read-only
# ---------------------------------------------------------------------------

def _api_events(handler, qs):
    """GET /api/events?since=&until=&type=&entity_type=&entity_id=&project=&limit="""
    def _f(key, cast=None):
        v = (qs.get(key) or [None])[0]
        if v is None or v == "":
            return None
        if cast:
            try:
                return cast(v)
            except (ValueError, TypeError):
                return None
        return v

    types = qs.get("type") or None
    evs = query_events(
        since=_f("since", float), until=_f("until", float), types=types,
        entity_type=_f("entity_type"), entity_id=_f("entity_id"),
        project=_f("project"), source=_f("source"),
        limit=_f("limit", int) or 200,
    )
    return json.dumps({"events": evs, "count": len(evs)})


ROUTES  = {}
API     = {"/api/events": _api_events}


def _action_log_event(handler, qs, body=''):
    """POST /api/events - log an event from client-side JS."""
    try:
        data = json.loads(body) if body else {}
        log_event(source=data.get('source', 'client'),
                  event_type=data.get('kind', 'unknown'),
                  desktop=data.get('desktop'),
                  raw=data.get('data', ''))
        payload = json.dumps({"ok": True}).encode("utf-8")
    except Exception:
        payload = json.dumps({"ok": False}).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


ACTIONS = {'/api/events': _action_log_event}
CSS = ""
JS = ""
