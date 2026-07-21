#!/usr/bin/env python3
"""
packets.py — Memory Packets data layer (seal, create, query, restore)
======================================================================
Coortx Core — infrastructure-only module (no UI).

Provides:
  - seal_packet(params)      — create a sealed memory packet with verification
  - create_packet(params)    — lower-level packet row insert
  - get_packets(limit)       — fetch recent packets
  - get_packet(packet_id)    — fetch a single packet by id
  - restore_packet(packet_id)— mark a packet as restored (set restored_at)

All paths are env-var-based via COORTX_DATA_DIR.
"""
import json
import logging
import os
import sqlite3
import subprocess
import time
from datetime import datetime

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

import errlog
import helpers

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_DB_PATH = os.path.join(DATA_DIR, 'coortx.db')
_SESSIONS_DIR = os.path.join(DATA_DIR, 'sessions')

# ---------------------------------------------------------------------------
# DB — write connection (packets module owns its own write path)
# ---------------------------------------------------------------------------
_wconn = None


def _get_wconn():
    """Write connection. Never used in read-only queries."""
    global _wconn
    if _wconn is None:
        _wconn = helpers.open_wconn(_DB_PATH, _ensure_schema)
    return _wconn


def _ensure_schema(conn):
    """Create memory_packets table if it doesn't exist."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS memory_packets (
        id              INTEGER PRIMARY KEY,
        created_at      REAL,
        name            TEXT,
        theme           TEXT,
        desktop         INTEGER,
        time_start      REAL,
        time_end        REAL,
        session_sids    TEXT,           -- json list
        tab_workspace_id INTEGER,       -- browser_workspaces.db ref
        capture_range   TEXT,           -- screen_captures id range
        shell_context   TEXT,           -- cwds + last commands
        open_questions  TEXT,           -- json list
        decision_gate_ids TEXT,
        reentry_summary TEXT,           -- prebuilt resume packet from proactive.resume_packet
        safe_to_close   INTEGER DEFAULT 0,  -- 1 only when snapshot+JSONL+S3 verified
        restored_at     REAL,
        cover_frame     TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_packets_created ON memory_packets(created_at);
    CREATE INDEX IF NOT EXISTS idx_packets_desktop ON memory_packets(desktop);
    """)
    # Migration: add cover_frame for existing databases
    try:
        conn.execute('ALTER TABLE memory_packets ADD COLUMN cover_frame TEXT')
    except Exception:
        pass  # Column already exists


# ---------------------------------------------------------------------------
# Verification helpers (used by seal to determine safe_to_close)
# ---------------------------------------------------------------------------

def _open_ro():
    """Open a read-only connection to the coortx database."""
    conn = sqlite3.connect(f"file:{_DB_PATH}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


def _verify_snapshot(sid):
    """Return True if the database has at least one snapshot for this sid."""
    try:
        conn = _open_ro()
        row = conn.execute(
            "SELECT id FROM snapshots WHERE sid=? LIMIT 1", (sid,)
        ).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def _verify_jsonl(sid_full):
    """Return True if the JSONL file for this session exists on disk."""
    if not sid_full:
        return False
    path = os.path.join(_SESSIONS_DIR, f"{sid_full}.jsonl")
    return os.path.isfile(path)


def _verify_s3(sid_full):
    """Best-effort S3 presence check. Returns True if boto3 + bucket configured
    and object exists, or True if S3 is not configured (non-blocking)."""
    try:
        import boto3  # type: ignore
        bucket = os.environ.get("COORTX_S3_BUCKET", "")
        if not bucket:
            return True   # S3 not configured — don't block sealing
        s3 = boto3.client("s3")
        key = f"sessions/{sid_full}.jsonl"
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ImportError:
        return True       # boto3 absent — non-blocking
    except Exception:
        return False


def _compute_safe_to_close(session_sids_list):
    """Return 1 only if ALL sessions in the list pass snapshot+JSONL+S3 checks."""
    if not session_sids_list:
        return 0
    for sid in session_sids_list:
        sid = sid.strip()
        if not sid:
            continue
        # snapshot in database
        if not _verify_snapshot(sid):
            return 0
        # JSONL on disk
        if not _verify_jsonl(sid):
            return 0
        # S3 (optional; non-blocking if not configured)
        if not _verify_s3(sid):
            return 0
    return 1


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _parse_json_field(val, default=None):
    if not val:
        return default if default is not None else []
    try:
        return json.loads(val)
    except Exception:
        return default if default is not None else []


def _fmt_ts(ts):
    """Format unix timestamp to human-readable local time."""
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%b %d, %Y %I:%M %p")
    except Exception:
        return "—"


def _fmt_ts_short(ts):
    """Short relative time label."""
    if not ts:
        return "—"
    try:
        delta = time.time() - float(ts)
        if delta < 60:
            return "just now"
        if delta < 3600:
            return f"{int(delta/60)}m ago"
        if delta < 86400:
            return f"{int(delta/3600)}h ago"
        return f"{int(delta/86400)}d ago"
    except Exception:
        return "—"


# ---------------------------------------------------------------------------
# Public API — get_packets / get_packet
# ---------------------------------------------------------------------------

def get_packets(limit=50):
    """Fetch recent packets from the database.

    Returns list of dicts with packet fields.
    """
    try:
        conn = _open_ro()
        rows = conn.execute(
            """SELECT id, created_at, name, theme, desktop, time_start, time_end,
                      session_sids, capture_range, shell_context, open_questions,
                      reentry_summary, safe_to_close, restored_at, cover_frame
               FROM memory_packets
               ORDER BY created_at DESC
               LIMIT ?""",
            (limit,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        errlog.warn("packets.get_packets", e)
        return []


def get_packet(packet_id):
    """Return a single packet dict by id, or None."""
    try:
        conn = _open_ro()
        row = conn.execute(
            """SELECT id, created_at, name, theme, desktop, time_start, time_end,
                      session_sids, capture_range, shell_context, open_questions,
                      reentry_summary, safe_to_close, restored_at, cover_frame
               FROM memory_packets WHERE id=?""",
            (int(packet_id),)
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        errlog.warn("packets.get_packet", e)
        return None


# ---------------------------------------------------------------------------
# Public API — create_packet / seal_packet
# ---------------------------------------------------------------------------

def create_packet(name=None, theme=None, desktop=None, time_start=None,
                  time_end=None, session_sids=None, tab_workspace_id=None,
                  capture_range=None, shell_context=None, open_questions=None,
                  decision_gate_ids=None, reentry_summary=None):
    """Low-level packet insert. Returns the new packet id, or None on failure.

    Does NOT compute safe_to_close or take a cover-frame screenshot.
    Use seal_packet() for the full seal workflow.
    """
    now = time.time()
    sids_json = json.dumps(session_sids or [])
    qs_json = json.dumps(open_questions or [])

    try:
        conn = _get_wconn()
        cur = conn.execute(
            """INSERT INTO memory_packets
               (created_at, name, theme, desktop, time_start, time_end,
                session_sids, tab_workspace_id, capture_range, shell_context,
                open_questions, decision_gate_ids, reentry_summary, safe_to_close)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
            (now, name, theme, desktop, time_start or now - 3600, time_end or now,
             sids_json, tab_workspace_id, capture_range, shell_context,
             qs_json, decision_gate_ids, reentry_summary)
        )
        conn.commit()
        return cur.lastrowid
    except Exception as e:
        errlog.warn("packets.create_packet", e)
        return None


def seal_packet(name=None, theme=None, session_sids=None, open_questions=None,
                shell_context=None, desktop=None, capture_range=None,
                tab_workspace_id=None, decision_gate_ids=None,
                time_start=None, time_end=None):
    """Full seal workflow: create packet, verify safety, take cover frame.

    Returns dict: {ok, packet_id, safe_to_close, reentry_summary, error?}
    """
    now = time.time()

    # Normalize inputs
    if isinstance(session_sids, str):
        sids_list = [s.strip() for s in session_sids.split(",") if s.strip()]
    else:
        sids_list = session_sids or []

    if isinstance(open_questions, str):
        if open_questions.strip().startswith("["):
            try:
                qs_list = json.loads(open_questions)
            except Exception:
                qs_list = [q.strip() for q in open_questions.splitlines() if q.strip()]
        else:
            qs_list = [q.strip() for q in open_questions.splitlines() if q.strip()]
    else:
        qs_list = open_questions or []

    sids_json = json.dumps(sids_list)
    qs_json = json.dumps(qs_list)

    # Time bounds
    try:
        ts_start = float(time_start) if time_start else now - 3600
    except (ValueError, TypeError):
        ts_start = now - 3600
    try:
        ts_end = float(time_end) if time_end else now
    except (ValueError, TypeError):
        ts_end = now

    # Desktop
    desktop_val = None
    if desktop is not None:
        try:
            desktop_val = int(desktop)
        except (ValueError, TypeError):
            pass

    # Tab workspace id
    tab_ws_val = None
    if tab_workspace_id is not None:
        try:
            tab_ws_val = int(tab_workspace_id)
        except (ValueError, TypeError):
            pass

    # Prebuilt reentry_summary (best-effort)
    reentry_summary = ""
    if sids_list:
        try:
            import proactive  # type: ignore
            pkt = proactive.resume_packet("session", sids_list[0])
            if pkt:
                parts = []
                if pkt.get("mission"):
                    parts.append(f"Last mission: {pkt['mission']}")
                if pkt.get("context"):
                    parts.append(f"Context: {pkt['context']}")
                if pkt.get("open_question"):
                    parts.append(f"Open question: {pkt['open_question']}")
                if pkt.get("first_action"):
                    parts.append(f"First action: {pkt['first_action']}")
                reentry_summary = "\n".join(parts)
        except Exception:
            pass

    # Determine safe_to_close
    safe_to_close = _compute_safe_to_close(sids_list)

    # Write the packet row
    try:
        conn = _get_wconn()
        cur = conn.execute(
            """INSERT INTO memory_packets
               (created_at, name, theme, desktop, time_start, time_end,
                session_sids, tab_workspace_id, capture_range, shell_context,
                open_questions, decision_gate_ids, reentry_summary, safe_to_close)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now, name or None, theme or None, desktop_val, ts_start, ts_end,
             sids_json, tab_ws_val, capture_range or None, shell_context or None,
             qs_json, decision_gate_ids or None, reentry_summary or None, safe_to_close)
        )
        conn.commit()
        packet_id = cur.lastrowid
    except Exception as e:
        errlog.warn("packets.seal_packet: insert failed", e)
        return {"ok": False, "error": str(e)}

    # Take cover-frame screenshot (macOS, non-fatal)
    try:
        _cap_dir = os.path.join(DATA_DIR, 'captures')
        os.makedirs(_cap_dir, exist_ok=True)
        _cap_name = f'seal-{packet_id}-{int(now)}.png'
        _cap_path = os.path.join(_cap_dir, _cap_name)
        subprocess.run(['screencapture', '-x', '-C', _cap_path], timeout=5)
        if os.path.exists(_cap_path):
            conn.execute('UPDATE memory_packets SET cover_frame=? WHERE id=?',
                         (_cap_name, packet_id))
            conn.commit()
    except Exception:
        pass  # Non-fatal: sealing succeeds even without screenshot

    return {
        "ok": True,
        "packet_id": packet_id,
        "safe_to_close": safe_to_close,
        "reentry_summary": reentry_summary,
    }


# ---------------------------------------------------------------------------
# Public API — restore_packet
# ---------------------------------------------------------------------------

def restore_packet(packet_id):
    """Mark a packet as restored (sets restored_at to now).

    Returns the updated packet dict, or None on failure.
    """
    now = time.time()
    try:
        conn = _get_wconn()
        conn.execute(
            "UPDATE memory_packets SET restored_at=? WHERE id=?",
            (now, int(packet_id))
        )
        conn.commit()
        return get_packet(packet_id)
    except Exception as e:
        errlog.warn("packets.restore_packet", e)
        return None


# ---------------------------------------------------------------------------
# Custom Memory Packets — JSON-based storage
# ---------------------------------------------------------------------------
_CUSTOM_PACKETS_DIR = os.path.join(DATA_DIR, 'packets')
_CUSTOM_PACKETS_INDEX = os.path.join(_CUSTOM_PACKETS_DIR, "index.json")


def get_custom_packets():
    """Load the custom packets index. Returns list of dicts."""
    try:
        with open(_CUSTOM_PACKETS_INDEX) as f:
            return json.load(f)
    except Exception:
        return []


def get_custom_packet(packet_id):
    """Load a single custom packet by id. Returns dict or None."""
    index = get_custom_packets()
    entry = None
    for item in index:
        if str(item.get("id")) == str(packet_id):
            entry = item
            break
    if not entry:
        return None
    filename = entry.get("filename", "")
    if not filename:
        return None
    fpath = os.path.join(_CUSTOM_PACKETS_DIR,
                         filename if filename.endswith(".json") else filename + ".json")
    try:
        with open(fpath) as f:
            return json.load(f)
    except Exception:
        return None


def sync_db_to_json():
    """Migrate sealed packets from the memory_packets DB table into the
    JSON format so they are accessible via get_custom_packets().

    Sealing writes a row to the memory_packets table; this syncs those
    rows into index.json. Idempotent: only writes packets whose synthetic
    id ("seal-<db id>") is not already in index.json.
    """
    _cols = ("id", "created_at", "name", "theme", "session_sids", "open_questions",
             "reentry_summary", "safe_to_close", "restored_at")
    try:
        conn = _open_ro()
        rows = conn.execute(
            """SELECT id, created_at, name, theme, session_sids, open_questions,
                      reentry_summary, safe_to_close, restored_at
               FROM memory_packets ORDER BY created_at DESC"""
        ).fetchall()
        conn.close()
    except Exception:
        return  # table missing or DB unavailable — nothing to migrate
    if not rows:
        return

    index = get_custom_packets()
    if not isinstance(index, list):
        index = []
    existing_ids = {str(item.get("id")) for item in index if isinstance(item, dict)}

    changed = False
    for raw in rows:
        r = {_cols[i]: raw[i] for i in range(len(_cols))}
        db_id = r.get("id")
        pid = f"seal-{db_id}"
        if pid in existing_ids:
            continue

        sids = _parse_json_field(r.get("session_sids"), [])
        questions = _parse_json_field(r.get("open_questions"), [])
        try:
            created_iso = datetime.fromtimestamp(
                float(r.get("created_at") or time.time())).isoformat()
        except Exception:
            created_iso = datetime.now().isoformat()
        title = r.get("name") or r.get("theme") or f"Sealed Room {db_id}"

        sessions_fmt = [
            {"sid": s, "type": "session",
             "topic": (s[:8] if isinstance(s, str) else str(s))}
            for s in sids
        ]
        highlights_fmt = [{"snippet": str(q), "text": str(q)} for q in questions]

        detail = {
            "id": pid,
            "title": title,
            "created": created_iso,
            "notes": r.get("reentry_summary") or "",
            "tags": [r.get("theme")] if r.get("theme") else [],
            "sessions": sessions_fmt,
            "highlights": highlights_fmt,
            "sealed": True,
            "safe_to_close": r.get("safe_to_close"),
            "restored_at": r.get("restored_at"),
        }
        filename = f"{pid}.json"
        try:
            os.makedirs(_CUSTOM_PACKETS_DIR, exist_ok=True)
            with open(os.path.join(_CUSTOM_PACKETS_DIR, filename), "w") as f:
                json.dump(detail, f, indent=2)
        except Exception:
            continue  # couldn't write detail — skip index entry too

        index.append({
            "id": pid,
            "title": title,
            "created": created_iso,
            "session_count": len(sids),
            "highlight_count": len(questions),
            "tags": detail["tags"],
            "filename": filename,
        })
        existing_ids.add(pid)
        changed = True

    if changed:
        helpers.save_json(_CUSTOM_PACKETS_INDEX, index)


# ---------------------------------------------------------------------------
# Seal-suggest — heuristic auto-fill for the seal workflow
# ---------------------------------------------------------------------------

_WORKSESSION_PATH = os.path.join(DATA_DIR, 'worksession-latest.json')
_SUMMARIES_PATH = os.path.join(DATA_DIR, 'session-summaries.json')


def _load_worksession():
    try:
        with open(_WORKSESSION_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _load_summaries():
    try:
        with open(_SUMMARIES_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _sids_for_desktop(desktop_num):
    """Return list of session sids on the given desktop from worksession-latest.json."""
    snap = _load_worksession()
    sids = []
    for win in snap.get("windows", []):
        if win.get("desktop") == desktop_num:
            for sess in win.get("sessions", []):
                sid = sess.get("sid") or sess.get("sid8")
                if sid:
                    sids.append(sid)
    return sids


def seal_suggest(desktop_num):
    """Heuristic auto-fill for the seal workflow — no LLM call.

    Returns {name, theme, questions: [str]}
    """
    if desktop_num is None:
        return {"name": "", "theme": "", "questions": []}
    try:
        desktop_num = int(desktop_num)
    except (ValueError, TypeError):
        return {"name": "", "theme": "", "questions": []}

    # 1. Get session sids on this desktop
    sids = _sids_for_desktop(desktop_num)
    if not sids:
        return {"name": "", "theme": "", "questions": []}

    # 2. Load summaries
    summaries = _load_summaries()

    # Collect summary dicts for our sids (match by prefix — sids may be 8-char)
    matched = []
    for sid in sids:
        # Try exact match first, then prefix
        s = summaries.get(sid)
        if not s:
            for k, v in summaries.items():
                if k.startswith(sid) or sid.startswith(k):
                    s = v
                    break
        if s:
            matched.append(s)

    # 3. Generate heuristic name: most common keyword + 'Sealed' + date
    from collections import Counter
    words = Counter()
    _STOPWORDS = {"the", "a", "an", "is", "was", "are", "for", "to", "in", "on",
                  "of", "and", "with", "that", "this", "it", "from", "at", "by",
                  "we", "i", "he", "she", "they", "you", "or", "but", "not", "be",
                  "do", "have", "has", "had", "will", "can", "would", "could",
                  "about", "just", "some", "what", "how", "when", "where", "which"}
    for s in matched:
        what = s.get("what") or ""
        for w in what.split():
            w_clean = w.strip(".,;:!?()[]{}\"'").lower()
            if len(w_clean) > 2 and w_clean not in _STOPWORDS:
                words[w_clean] += 1

    top_word = words.most_common(1)[0][0].capitalize() if words else "Work"
    today = datetime.now().strftime("%b %d")
    name = f"{top_word} · Sealed {today}"

    # 4. Theme: combine top 3 session 'what' fields
    whats = [s.get("what", "").strip() for s in matched if s.get("what", "").strip()]
    if whats:
        parts = []
        for w in whats[:3]:
            first = w.split(".")[0].strip()
            if len(first) > 80:
                first = first[:77] + "…"
            parts.append(first)
        theme = "; ".join(parts)
    else:
        theme = ""

    # 5. Questions: collect all 'left_off' fields
    questions = []
    for s in matched:
        left = (s.get("left_off") or "").strip()
        if left and left not in questions:
            questions.append(left)

    return {"name": name, "theme": theme, "questions": questions}
