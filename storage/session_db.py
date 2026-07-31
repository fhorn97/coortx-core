#!/usr/bin/env python3
"""
Permanent session database — SQLite store for long-term session data.

Captures transcripts, refocus analyses, and daily metrics so data persists
even after Coortx Core cleans up lock/JSONL files. Designed for:
- Reviewing any past session's full transcript
- Long-term patterns (topics over weeks/months, focus trends)
- Data collection for personal analytics

Location: Determined by COORTX_DB_PATH or DATA_DIR/coortx.db
"""
import json
import os
import sqlite3
import threading

import time
from datetime import datetime, timedelta

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

DB_PATH = os.environ.get("COORTX_DB_PATH", os.path.join(DATA_DIR, 'coortx.db'))

# Per-thread connections. The dashboard runs on ThreadingHTTPServer (one thread
# per request), so a single shared module-global connection was being written by
# multiple request threads with no mutex — a second thread's commit() could fire
# between the two statements of a multi-statement write (e.g. capture_session,
# assign_session_category), committing a half-written row or raising "cannot
# commit - no transaction is active". Thread-local connections give each thread
# its own transaction scope; WAL + busy_timeout (set below) handle inter-connection
# write serialization. Matches the pattern in dashboard_v2._open_ro / event_ledger.
_local = threading.local()


def _get_conn():
    conn = getattr(_local, "conn", None)
    if conn is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _init_schema(conn)
        _local.conn = conn
    return conn


def _init_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sessions (
        sid TEXT PRIMARY KEY,
        title TEXT,
        topic TEXT,
        provider TEXT DEFAULT 'coortx',
        first_seen REAL,
        last_active REAL,
        msg_count INTEGER DEFAULT 0,
        user_msg_count INTEGER DEFAULT 0,
        duration_seconds INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active'  -- active/closed/parked
    );

    CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sid TEXT NOT NULL,
        captured_at REAL NOT NULL,
        msg_count INTEGER,
        transcript_json TEXT,
        refocus_json TEXT,
        FOREIGN KEY(sid) REFERENCES sessions(sid)
    );

    CREATE TABLE IF NOT EXISTS metrics (
        date TEXT PRIMARY KEY,
        sessions_active INTEGER DEFAULT 0,
        total_messages INTEGER DEFAULT 0,
        total_user_messages INTEGER DEFAULT 0,
        topics_json TEXT,
        avg_focus_score REAL,
        context_switches INTEGER DEFAULT 0,
        total_duration_seconds INTEGER DEFAULT 0
    );

    CREATE INDEX IF NOT EXISTS idx_snapshots_sid ON snapshots(sid);
    CREATE INDEX IF NOT EXISTS idx_snapshots_time ON snapshots(captured_at);
    CREATE INDEX IF NOT EXISTS idx_sessions_last ON sessions(last_active);

    -- Auxiliary tables consolidated here so their DDL runs once at connection
    -- setup, not on every hot write/read call.
    CREATE TABLE IF NOT EXISTS shell_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL NOT NULL,
        command TEXT NOT NULL,
        cwd TEXT,
        exit_code INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_shell_history_ts ON shell_history(timestamp);

    CREATE TABLE IF NOT EXISTS session_lineage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_sid TEXT NOT NULL,
        child_sid TEXT NOT NULL,
        relationship TEXT DEFAULT 'continuation',
        confidence REAL DEFAULT 1.0,
        created_at REAL NOT NULL,
        UNIQUE(parent_sid, child_sid)
    );
    CREATE INDEX IF NOT EXISTS idx_lineage_parent ON session_lineage(parent_sid);
    CREATE INDEX IF NOT EXISTS idx_lineage_child ON session_lineage(child_sid);

    CREATE TABLE IF NOT EXISTS git_commits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        commit_hash TEXT NOT NULL,
        sid TEXT,
        repo_path TEXT,
        message TEXT,
        timestamp REAL,
        UNIQUE(commit_hash, repo_path)
    );
    CREATE INDEX IF NOT EXISTS idx_git_sid ON git_commits(sid);

    CREATE TABLE IF NOT EXISTS categories (
        name TEXT PRIMARY KEY,
        color TEXT,
        created_at REAL
    );
    CREATE TABLE IF NOT EXISTS session_categories (
        sid TEXT NOT NULL,
        category TEXT NOT NULL,
        assigned_at REAL,
        PRIMARY KEY(sid, category)
    );
    CREATE INDEX IF NOT EXISTS idx_session_categories_cat ON session_categories(category);

    CREATE TABLE IF NOT EXISTS starred_sessions (sid TEXT PRIMARY KEY, starred_at REAL);

    CREATE TABLE IF NOT EXISTS starred_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL,
        item_type TEXT DEFAULT 'next',
        session_title TEXT,
        starred_at REAL,
        resolved_at REAL
    );

    CREATE TABLE IF NOT EXISTS brain_dumps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL NOT NULL,
        raw_text TEXT NOT NULL,
        tasks_json TEXT,
        source TEXT DEFAULT 'dashboard'
    );
    CREATE INDEX IF NOT EXISTS idx_brain_dumps_ts ON brain_dumps(timestamp);
    """)


def upsert_session(sid, title=None, topic=None, provider="coortx",
                   msg_count=0, user_msg_count=0, duration_seconds=0, status="active"):
    """Insert or update a session record."""
    conn = _get_conn()
    now = time.time()
    conn.execute("""
        INSERT INTO sessions (sid, title, topic, provider, first_seen, last_active,
                              msg_count, user_msg_count, duration_seconds, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sid) DO UPDATE SET
            title = COALESCE(excluded.title, title),
            topic = COALESCE(excluded.topic, topic),
            last_active = excluded.last_active,
            msg_count = MAX(msg_count, excluded.msg_count),
            user_msg_count = MAX(user_msg_count, excluded.user_msg_count),
            duration_seconds = MAX(duration_seconds, excluded.duration_seconds),
            status = excluded.status
    """, (sid, title, topic, provider, now, now,
          msg_count, user_msg_count, duration_seconds, status))
    conn.commit()


def save_snapshot(sid, transcript, refocus=None):
    """Save a point-in-time snapshot of a session's transcript and refocus."""
    conn = _get_conn()
    msg_count = len(transcript) if transcript else 0
    conn.execute("""
        INSERT INTO snapshots (sid, captured_at, msg_count, transcript_json, refocus_json)
        VALUES (?, ?, ?, ?, ?)
    """, (sid, time.time(), msg_count,
          json.dumps(transcript, ensure_ascii=False) if transcript else None,
          json.dumps(refocus, ensure_ascii=False) if refocus else None))
    conn.commit()


def save_daily_metrics(sessions_active=0, total_messages=0, total_user_messages=0,
                       topics=None, avg_focus_score=None, context_switches=0,
                       total_duration_seconds=0):
    """Upsert today's aggregate metrics."""
    conn = _get_conn()
    today = datetime.now().strftime("%Y-%m-%d")
    conn.execute("""
        INSERT INTO metrics (date, sessions_active, total_messages, total_user_messages,
                             topics_json, avg_focus_score, context_switches, total_duration_seconds)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(date) DO UPDATE SET
            sessions_active = excluded.sessions_active,
            total_messages = excluded.total_messages,
            total_user_messages = excluded.total_user_messages,
            topics_json = excluded.topics_json,
            avg_focus_score = excluded.avg_focus_score,
            context_switches = excluded.context_switches,
            total_duration_seconds = excluded.total_duration_seconds
    """, (today, sessions_active, total_messages, total_user_messages,
          json.dumps(topics or []), avg_focus_score, context_switches, total_duration_seconds))
    conn.commit()


# ---------------------------------------------------------------------------
# Query functions
# ---------------------------------------------------------------------------

def get_session(sid):
    """Get a single session record."""
    conn = _get_conn()
    row = conn.execute("SELECT * FROM sessions WHERE sid = ?", (sid,)).fetchone()
    return dict(row) if row else None


def get_all_sessions_from_db(limit=200, offset=0, status=None):
    """Get sessions from the SQLite DB, ordered by last_active desc.

    Canonical name — *_from_db disambiguates from data_layer.get_all_sessions
    (a JSONL file-scan returning a different shape). Prefer this name in new
    code. `get_all_sessions` remains as a back-compat alias below.
    """
    conn = _get_conn()
    if status:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE status = ? ORDER BY last_active DESC LIMIT ? OFFSET ?",
            (status, limit, offset)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY last_active DESC LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()
    return [dict(r) for r in rows]


# Back-compat alias. Existing callers (and the stale standalone copy deployed at
# DATA_DIR/session_db.py, which the runtime loads via a sys.path insert) still
# reference the short name. Kept pointing at the canonical impl so a rename can
# roll out without a deploy-ordering break. New code: use *_from_db.
get_all_sessions = get_all_sessions_from_db


def get_session_snapshots(sid, limit=10):
    """Get snapshots for a session, most recent first."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM snapshots WHERE sid = ? ORDER BY captured_at DESC LIMIT ?",
        (sid, limit)).fetchall()
    return [dict(r) for r in rows]


def get_latest_transcript(sid):
    """Get the most recent transcript for a session."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT transcript_json FROM snapshots WHERE sid = ? AND transcript_json IS NOT NULL "
        "ORDER BY captured_at DESC LIMIT 1", (sid,)).fetchone()
    if row and row["transcript_json"]:
        return json.loads(row["transcript_json"])
    return None


def get_metrics(days=30):
    """Get daily metrics for the last N *calendar* days.

    metrics has one row per active day keyed by a local YYYY-MM-DD date. The
    old query used `days` as a row LIMIT, so on days with no activity "last 30
    days" silently returned the 30 most recent rows — which could span months.
    Filter by a date-window cutoff instead. The `date` keys are local dates
    (session_db writes them via datetime.now()), so the cutoff is local too.
    """
    conn = _get_conn()
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT * FROM metrics WHERE date > ? ORDER BY date DESC", (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def get_session_count():
    """Total sessions ever recorded."""
    conn = _get_conn()
    row = conn.execute("SELECT COUNT(*) as n FROM sessions").fetchone()
    return row["n"] if row else 0


def get_topic_stats(days=30):
    """Aggregate topic frequency from recent metrics."""
    from collections import Counter
    metrics = get_metrics(days)
    topic_counts = Counter()
    for m in metrics:
        topics = json.loads(m.get("topics_json") or "[]")
        for t in topics:
            topic_counts[t] += 1
    return topic_counts.most_common(20)


# ---------------------------------------------------------------------------
# Capture helper (called by watcher)
# ---------------------------------------------------------------------------

def capture_session(session_dict, transcript, refocus=None, topic=None):
    """
    Full capture: upsert session record + save snapshot if transcript grew.

    session_dict: from data_layer.get_sessions() — has sid_full, title, msgs, etc.
    transcript: list of {role, text} dicts from parse_transcript()
    refocus: dict with goal/done/holes/next or None
    topic: inferred topic string or None
    """
    sid = session_dict["sid_full"]
    user_msgs = sum(1 for m in transcript if m.get("role") == "user")

    # Check if we need a new snapshot (msg count grew)
    existing = get_session(sid)
    need_snapshot = (not existing) or (len(transcript) > (existing.get("msg_count") or 0))

    # Real duration = span of the session (last_active - first_active), computed
    # from the JSONL timestamps by data_layer. NOT age_seconds — that is staleness
    # (time since last activity), which climbs monotonically for idle/dead sessions
    # and, under the MAX() upsert below, would ratchet duration_seconds ever upward.
    try:
        import data_layer
        duration = int(data_layer.get_duration_seconds(sid) or 0)
    except Exception:
        duration = 0

    upsert_session(
        sid=sid,
        title=session_dict.get("title"),
        topic=topic,
        provider=session_dict.get("provider", "coortx"),
        msg_count=len(transcript),
        user_msg_count=user_msgs,
        duration_seconds=duration,
        status="active" if session_dict.get("active") else "closed",
    )

    if need_snapshot and transcript:
        save_snapshot(sid, transcript, refocus)


# ---------------------------------------------------------------------------
# Shell history capture
# ---------------------------------------------------------------------------

def log_shell_command(command, cwd=None, exit_code=None):
    """Log a terminal command with timestamp and working directory."""
    conn = _get_conn()  # schema (incl. shell_history + index) ensured at connect
    conn.execute(
        "INSERT INTO shell_history (timestamp, command, cwd, exit_code) VALUES (?, ?, ?, ?)",
        (time.time(), command, cwd, exit_code)
    )
    conn.commit()


def get_shell_history(hours_back=24, limit=100):
    """Get recent shell commands."""
    conn = _get_conn()
    try:
        cutoff = time.time() - (hours_back * 3600)
        rows = conn.execute(
            "SELECT * FROM shell_history WHERE timestamp > ? ORDER BY timestamp DESC LIMIT ?",
            (cutoff, limit)
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Cross-session lineage
# ---------------------------------------------------------------------------

def _ensure_lineage_table():
    """No-op: session_lineage + indices are created in _init_schema at connect."""
    return


def link_sessions(parent_sid, child_sid, relationship="continuation", confidence=1.0):
    """Manually or automatically link two sessions."""
    _ensure_lineage_table()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO session_lineage (parent_sid, child_sid, relationship, confidence, created_at) VALUES (?, ?, ?, ?, ?)",
            (parent_sid, child_sid, relationship, confidence, time.time())
        )
        conn.commit()
    except Exception:
        pass


def get_session_lineage(sid):
    """Get parent and child sessions for a given sid."""
    _ensure_lineage_table()
    conn = _get_conn()
    parents = conn.execute(
        "SELECT parent_sid, relationship, confidence FROM session_lineage WHERE child_sid = ?", (sid,)
    ).fetchall()
    children = conn.execute(
        "SELECT child_sid, relationship, confidence FROM session_lineage WHERE parent_sid = ?", (sid,)
    ).fetchall()
    return {
        "parents": [dict(r) for r in parents],
        "children": [dict(r) for r in children],
    }


def auto_detect_lineage(sessions):
    """
    Detect likely continuations: sessions with same topic on different days.
    Links them with confidence based on topic + title similarity.
    """
    _ensure_lineage_table()
    from collections import defaultdict
    by_topic = defaultdict(list)
    for s in sessions:
        topic = s.get("topic") or "misc"
        by_topic[topic].append(s)

    linked = 0
    for topic, group in by_topic.items():
        if len(group) < 2:
            continue
        # Sort by first_seen
        group.sort(key=lambda x: x.get("first_seen") or x.get("last_active") or 0)
        for i in range(len(group) - 1):
            parent = group[i]
            child = group[i + 1]
            # Only link if they're on different days or >2h apart
            gap = abs((child.get("first_seen") or 0) - (parent.get("last_active") or 0))
            if gap > 7200:  # 2 hours
                link_sessions(parent["sid"], child["sid"], "continuation", confidence=0.7)
                linked += 1
    return linked


# ---------------------------------------------------------------------------
# Git → session linking
# ---------------------------------------------------------------------------

def _ensure_git_links_table():
    """No-op: git_commits + index are created in _init_schema at connect."""
    return


def link_commit_to_session(commit_hash, sid, repo_path, message="", timestamp=None):
    """Record that a git commit was produced during a session."""
    _ensure_git_links_table()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO git_commits (commit_hash, sid, repo_path, message, timestamp) VALUES (?, ?, ?, ?, ?)",
            (commit_hash, sid, repo_path, message, timestamp or time.time())
        )
        conn.commit()
    except Exception:
        pass


def get_session_commits(sid):
    """Get all commits linked to a session."""
    _ensure_git_links_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM git_commits WHERE sid = ? ORDER BY timestamp DESC", (sid,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_recent_commits(limit=20):
    """Get recent commits across all repos."""
    _ensure_git_links_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM git_commits ORDER BY timestamp DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Session categories
# ---------------------------------------------------------------------------

def _ensure_categories_table():
    """No-op: categories + session_categories (+ index) created in _init_schema."""
    return


def add_category(name, color=None):
    _ensure_categories_table()
    conn = _get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO categories (name, color, created_at) VALUES (?, ?, ?)",
        (name.strip(), color, time.time())
    )
    conn.commit()


def get_categories():
    _ensure_categories_table()
    conn = _get_conn()
    rows = conn.execute("SELECT * FROM categories ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def assign_session_category(sid, category):
    _ensure_categories_table()
    conn = _get_conn()
    # Ensure category exists
    conn.execute("INSERT OR IGNORE INTO categories (name, color, created_at) VALUES (?, ?, ?)",
                 (category.strip(), None, time.time()))
    conn.execute("INSERT OR REPLACE INTO session_categories (sid, category, assigned_at) VALUES (?, ?, ?)",
                 (sid, category.strip(), time.time()))
    conn.commit()


def remove_session_category(sid, category):
    _ensure_categories_table()
    conn = _get_conn()
    conn.execute("DELETE FROM session_categories WHERE sid = ? AND category = ?", (sid, category))
    conn.commit()


def get_session_categories(sid):
    _ensure_categories_table()
    conn = _get_conn()
    rows = conn.execute("SELECT category FROM session_categories WHERE sid = ?", (sid,)).fetchall()
    return [r["category"] for r in rows]


def get_sessions_by_category(category):
    _ensure_categories_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT sid FROM session_categories WHERE category = ?", (category,)
    ).fetchall()
    return [r["sid"] for r in rows]


# ---------------------------------------------------------------------------
# Starred sessions
# ---------------------------------------------------------------------------

def star_session(sid):
    conn = _get_conn()  # starred_sessions created in _init_schema
    conn.execute("INSERT OR IGNORE INTO starred_sessions (sid, starred_at) VALUES (?, ?)", (sid, time.time()))
    conn.commit()


def unstar_session(sid):
    conn = _get_conn()
    conn.execute("DELETE FROM starred_sessions WHERE sid = ?", (sid,))
    conn.commit()


def get_starred_sids():
    conn = _get_conn()
    try:
        rows = conn.execute("SELECT sid FROM starred_sessions ORDER BY starred_at DESC").fetchall()
        return [r["sid"] for r in rows]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Starred items (goals, next steps from refocus)
# ---------------------------------------------------------------------------

def star_item(text, item_type="next", session_title=""):
    """Star a goal or next-step item for later."""
    conn = _get_conn()  # starred_items created in _init_schema
    conn.execute("INSERT INTO starred_items (text, item_type, session_title, starred_at) VALUES (?, ?, ?, ?)",
                 (text.strip(), item_type, session_title, time.time()))
    conn.commit()


def get_starred_items(include_resolved=False):
    conn = _get_conn()
    try:
        if include_resolved:
            rows = conn.execute("SELECT * FROM starred_items ORDER BY starred_at DESC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM starred_items WHERE resolved_at IS NULL ORDER BY starred_at DESC").fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def resolve_starred_item(item_id):
    conn = _get_conn()
    conn.execute("UPDATE starred_items SET resolved_at = ? WHERE id = ?", (time.time(), item_id))
    conn.commit()


# ---------------------------------------------------------------------------
# Brain dumps — searchable text from brain dump entries
# ---------------------------------------------------------------------------

def _ensure_brain_dumps_table():
    """No-op: brain_dumps + index are created in _init_schema at connect."""
    return


def save_brain_dump(raw_text, tasks=None, source="dashboard"):
    """Save a brain dump's raw text and parsed tasks to the database for full-text search.
    
    Also stores an OCR-cleaned version of the text to improve keyword search
    when input comes from screen captures with OCR errors.
    """
    _ensure_brain_dumps_table()
    conn = _get_conn()
    # Enhance raw_text with OCR-cleaned version for better search matching
    try:
        from extract_ai_threads import _clean_ocr_text
        cleaned = _clean_ocr_text(raw_text)
        # Store both: cleaned for matching, raw preserved after separator
        if cleaned != raw_text:
            stored_text = cleaned + "\n\n---RAW---\n" + raw_text
        else:
            stored_text = raw_text
    except ImportError:
        stored_text = raw_text
    conn.execute(
        "INSERT INTO brain_dumps (timestamp, raw_text, tasks_json, source) VALUES (?, ?, ?, ?)",
        (time.time(), stored_text, json.dumps(tasks, ensure_ascii=False) if tasks else None, source)
    )
    conn.commit()


def search_brain_dumps(query, limit=20):
    """Search brain dumps by raw text content. Returns list of dicts."""
    _ensure_brain_dumps_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, timestamp, raw_text, tasks_json, source FROM brain_dumps WHERE raw_text LIKE ? ORDER BY timestamp DESC LIMIT ?",
        (f"%{query}%", limit)
    ).fetchall()
    return [dict(r) for r in rows]


def get_brain_dumps(limit=50):
    """Get recent brain dumps."""
    _ensure_brain_dumps_table()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM brain_dumps ORDER BY timestamp DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Domain extraction from browser window titles
# ---------------------------------------------------------------------------

import re


def _ensure_domain_column():
    """Add domain column to screen_captures if it doesn't exist."""
    conn = _get_conn()
    cols = [r[1] for r in conn.execute('PRAGMA table_info(screen_captures)').fetchall()]
    if 'domain' not in cols:
        conn.execute('ALTER TABLE screen_captures ADD COLUMN domain TEXT')
        conn.commit()


def extract_domain_from_title(window_title):
    """
    Parse browser window titles to extract the domain being viewed.

    Common patterns:
      'Aurora Research — https://example.com/docs' → 'example.com'
      'Personal — docs.google.com/spreadsheets/d/...' → 'docs.google.com'
      'Work — Amazon.com: Product Name' → 'amazon.com'
      'Personal — ChatGPT' → 'chatgpt.com'
      'Personal — Meeting Notes - Google Gemini' → 'gemini.google.com'
      'Work — user/repo-name' → 'github.com'
      'Work — search query - Google Search' → 'google.com'

    Returns domain string or None if no domain detected.
    """
    if not window_title:
        return None

    title = window_title.strip()

    # Strip common Safari profile prefixes: 'ProfileName — '
    # Safari uses em-dash (—) between profile and page title
    if ' — ' in title:
        title = title.split(' — ', 1)[1].strip()
    elif ' - ' in title:
        # Some titles use regular dash
        pass  # Don't strip yet; ' - ' is common within page titles

    # 0) localhost patterns (e.g. 'localhost:7780/rewind')
    localhost_match = re.search(r'localhost(?::\d+)?', title)
    if localhost_match:
        return localhost_match.group(0)

    # 1) Look for explicit URLs (https://... or http://...)
    url_match = re.search(r'https?://([^/\s]+)', title)
    if url_match:
        domain = url_match.group(1).lower().replace('www.', '')
        return domain

    # 2) Look for domain-like patterns (word.tld or sub.word.tld)
    #    Match things like 'tailorbrands.recurly.com/account' or 'docs.google.com'
    domain_pattern = re.search(
        r'([a-zA-Z0-9][\w-]*\.(?:[a-zA-Z0-9][\w-]*\.)*(?:com|org|net|io|dev|ai|co|app|me|edu|gov|us|uk|ca|de|fr|au|xyz|tech|cloud|ly|tv|info|biz|so|gg|fm|sh|to|in|cc|ws|rocks|design|studio|store|page|pub|wiki|site|space|live|pro|world|zone|agency|digital|media|work|software|solutions|team|systems|services|tools|consulting|one))\b',
        title, re.IGNORECASE
    )
    if domain_pattern:
        domain = domain_pattern.group(1).lower().replace('www.', '')
        return domain

    # 3) Well-known site patterns in titles
    known_sites = {
        'Google Gemini': 'gemini.google.com',
        'ChatGPT': 'chatgpt.com',
        'Claude': 'claude.ai',
        'GitHub': 'github.com',
        'Gmail': 'mail.google.com',
        'Google Drive': 'drive.google.com',
        'Google Docs': 'docs.google.com',
        'Google Sheets': 'docs.google.com',
        'Google Calendar': 'calendar.google.com',
        'YouTube': 'youtube.com',
        'Stack Overflow': 'stackoverflow.com',
        'Reddit': 'reddit.com',
        'Twitter': 'x.com',
        'LinkedIn': 'linkedin.com',
        'Notion': 'notion.so',
        'Figma': 'figma.com',
        'Slack': 'slack.com',
        'Discord': 'discord.com',
        'Hacker News': 'news.ycombinator.com',
        'Amazon': 'amazon.com',
        'Wikipedia': 'wikipedia.org',
        'Vercel': 'vercel.com',
        'Netlify': 'netlify.com',
        'Firebase': 'firebase.google.com',
        'AWS Console': 'console.aws.amazon.com',
        'Jira': 'atlassian.net',
        'Confluence': 'atlassian.net',
        'Trello': 'trello.com',
        'Asana': 'asana.com',
        'Linear': 'linear.app',
        'Zoom': 'zoom.us',
        'Fireflies': 'fireflies.ai',
    }
    for pattern, domain in known_sites.items():
        if pattern.lower() in title.lower():
            return domain

    # 4) Pattern: 'SiteName.com: ...' at the start
    site_colon = re.match(r'^([A-Za-z0-9][\w-]*\.[a-z]{2,}):\s', title)
    if site_colon:
        return site_colon.group(1).lower()

    # 5) Google Search pattern: '... - Google Search'
    if title.endswith('- Google Search') or ' - Google Search' in title:
        return 'google.com'

    # 6) GitHub repo pattern: 'user/repo' or 'user/repo/path'
    github_match = re.match(r'^[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+', title)
    if github_match:
        return 'github.com'

    # 7) Local Coortx dashboard: '... · Coortx' or '... · coortx'
    if title.endswith('· Coortx') or title.endswith('· coortx'):
        return 'localhost:7780'

    # 8) Pattern: 'Title at master · user/repo' (GitHub file view)
    if ' at master · ' in title or ' at main · ' in title:
        return 'github.com'

    return None


def backfill_domains():
    """Update existing Safari captures that have no domain set."""
    conn = _get_conn()
    _ensure_domain_column()
    rows = conn.execute(
        "SELECT id, window_title FROM screen_captures WHERE (domain IS NULL OR domain = '') AND app = 'Safari'"
    ).fetchall()
    updated = 0
    for r in rows:
        domain = extract_domain_from_title(r[1] if isinstance(r, (list, tuple)) else r['window_title'])
        if domain:
            row_id = r[0] if isinstance(r, (list, tuple)) else r['id']
            conn.execute('UPDATE screen_captures SET domain = ? WHERE id = ?', (domain, row_id))
            updated += 1
    conn.commit()
    return updated, len(rows)


def get_top_domains(limit=10):
    """Get top domains by capture count."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT domain, COUNT(*) as cnt FROM screen_captures WHERE domain IS NOT NULL AND domain != '' GROUP BY domain ORDER BY cnt DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return [(r['domain'], r['cnt']) for r in rows]
