#!/usr/bin/env python3
"""helpers.py — shared harness utilities for Coortx Core feature/domain modules.

Consolidates small helpers that were copy-pasted (with subtle, drift-prone
differences) across many modules:

  - open_wconn : WAL write-connection setup — was the boilerplate inside
                 _get_wconn() in packets/cards/consolidation/gates/swarm.
                 Callers still keep their own module-level singleton, so the
                 one-connection-per-module semantics are unchanged; only the
                 setup boilerplate is shared.
  - redirect   : POST-redirect-GET response, standardized to 303 — was
                 _redirect() in 6 modules with a mix of 302/303.
  - send_json  : JSON response with charset + no-store Cache-Control — was
                 _send_json() in 4 modules, inconsistently.
  - rel_ago    : relative-time string "Xm ago / Xh ago / Xd ago" — the
                 no-"just now" variant shared verbatim by forgot/haunting/
                 work_sessions. (Other _ago/_rel copies format differently
                 and are intentionally left alone.)
  - load_json  : read a JSON file with a consistent error policy.
  - save_json  : atomically write a JSON file with a consistent error policy.

stdlib only (project rule). Import as `import helpers` or `from helpers import ...`.
"""
import json
import os
import sqlite3
import time

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

import errlog


def open_wconn(db_path, ensure_schema=None):
    """Open a write connection (WAL, busy_timeout=5s, Row factory), creating the
    parent dir. Optionally runs ensure_schema(conn) once at open time.

    Callers cache the returned connection in their own module-level singleton —
    this preserves the historical one-connection-per-module behavior (each
    module owns its own handle even when several point at the same DB file).
    """
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    if ensure_schema is not None:
        ensure_schema(conn)
    return conn


def redirect(handler, location, code=303):
    """Send a POST-redirect-GET response. Defaults to 303 (the correct status
    for redirecting after a POST action, so the browser re-fetches with GET).
    """
    handler.send_response(code)
    handler.send_header("Location", location)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def send_json(handler, data, status=200):
    """Send a JSON response with utf-8 charset and no-store Cache-Control."""
    body = json.dumps(data).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
    handler.end_headers()
    handler.wfile.write(body)


def rel_ago(ts):
    """Human-readable relative time: 'Xm ago' / 'Xh ago' / 'Xd ago'.

    Returns 'unknown' when `ts` is falsy. This is the no-"just now" variant
    shared verbatim by forgot/haunting/work_sessions; other modules keep their
    own formatting (e.g. mod_desktop takes seconds, k_desktop shows "just now").
    """
    if not ts:
        return "unknown"
    age = max(0, time.time() - ts)
    if age < 3600:
        return f"{int(age // 60)}m ago"
    if age < 86400:
        return f"{int(age // 3600)}h ago"
    return f"{int(age // 86400)}d ago"


def load_json(path, default=None):
    """Read JSON from `path`. Returns `default` ({} if unset) on any failure.

    A missing file is treated as empty (returns the default, unlogged); any
    other failure is logged via errlog so it surfaces instead of vanishing.
    """
    if default is None:
        default = {}
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        errlog.warn(f"helpers.load_json: {path}", e)
        return default


def save_json(path, data, indent=2):
    """Write `data` as JSON to `path` atomically (tmp file + os.replace).

    Returns True on success, False on failure (logged via errlog).
    """
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=indent)
        os.replace(tmp, path)
        return True
    except Exception as e:
        errlog.warn(f"helpers.save_json: {path}", e)
        return False
