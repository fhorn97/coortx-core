#!/usr/bin/env python3
"""
Coortx Core — FTS5 full-text search index for all AI chat sessions.

Replaces the brute-force file scan in /api/thread-search with a pre-built
SQLite FTS5 index. Incremental: only re-indexes files whose mtime changed.

Performance target: <15ms per search vs 4-6 seconds for raw file scan.

Usage:
    import thread_search_index as tsi
    tsi.ensure_index()            # builds/updates on first call, then cached
    results = tsi.search("branding", limit=20)
    # [{sid, title, snippet, match_count, mtime, source}, ...]
"""
import glob
import json
import os
import re
import sqlite3
import threading
import time

# ---------------------------------------------------------------------------
# Path configuration — all paths derived from a single env-var-controlled root
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

DB_PATH = os.path.join(DATA_DIR, 'search.db')
SESSIONS_DIR = os.path.join(DATA_DIR, 'sessions')

# Optional: external project sessions directory (e.g. Claude Code projects)
EXTERNAL_PROJECTS_DIR = os.environ.get('COORTX_EXTERNAL_PROJECTS_DIR', '')

# Noise filters (same as data_layer.py parse_transcript)
_NOISE_TAGS = ('<local-command-caveat>', '<command-name>',
               '<local-command-stdout>', '<system-reminder>')

# Module-level state
_thread_local = threading.local()  # per-thread connection storage
_last_index_time = 0
_INDEX_COOLDOWN = 30  # seconds between re-index checks
_BACKGROUND_INTERVAL = 60  # seconds between background index refreshes
_background_indexer_started = False
_index_lock = threading.Lock()


def _get_conn():
    """Get a per-thread SQLite connection (avoids cross-thread usage errors)."""
    conn = getattr(_thread_local, 'conn', None)
    if conn is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA mmap_size=67108864")  # 64MB mmap for faster reads
        _thread_local.conn = conn
        _ensure_schema()
    return conn


def _ensure_schema():
    conn = _get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            sid TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            title TEXT,
            source TEXT,
            mtime REAL,
            size INTEGER,
            indexed_at REAL,
            msg_count INTEGER DEFAULT 0
        )
    """)
    # Migration: add size column if upgrading from older schema
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN size INTEGER")
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_mtime ON sessions(mtime)")
    # FTS5 virtual table (can't use IF NOT EXISTS in CREATE VIRTUAL TABLE)
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE session_fts USING fts5(
                sid UNINDEXED,
                title,
                content,
                tokenize='porter unicode61'
            )
        """)
    except sqlite3.OperationalError:
        pass  # already exists
    conn.commit()


def _extract_session_text(path):
    """Extract searchable text from a session JSONL file."""
    texts = []
    title = ""
    msg_count = 0
    try:
        with open(path, "r", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    kind = obj.get("kind", "")
                    if kind in ("Prompt", "AssistantMessage"):
                        msg_count += 1
                        for c in obj.get("data", {}).get("content", []):
                            if c.get("kind") == "text":
                                t = c.get("data", "")
                                if t and not t.startswith("●"):
                                    texts.append(t)
                except (json.JSONDecodeError, AttributeError):
                    pass
        # Get title from .json sidecar
        json_path = path.replace(".jsonl", ".json")
        if os.path.exists(json_path):
            try:
                with open(json_path) as jf:
                    title = json.load(jf).get("title", "")
            except Exception:
                pass
        if not title and texts:
            title = texts[0][:80]
    except OSError:
        pass
    return title, "\n".join(texts), msg_count


def _extract_external_text(path):
    """Extract searchable text from an external project JSONL file."""
    texts = []
    title = ""
    msg_count = 0
    try:
        with open(path, "r", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    etype = obj.get("type", "")
                    if etype == "ai-title" and not title:
                        title = obj.get("aiTitle", "").strip()[:100]
                    elif etype == "user" and not obj.get("isMeta"):
                        content = obj.get("message", {}).get("content", "")
                        if isinstance(content, str):
                            t = content.strip()
                            if t and not t.startswith(_NOISE_TAGS):
                                texts.append(t)
                                msg_count += 1
                        elif isinstance(content, list):
                            for blk in content:
                                if isinstance(blk, dict) and blk.get("type") == "text":
                                    t = blk.get("text", "").strip()
                                    if t and not t.startswith(_NOISE_TAGS):
                                        texts.append(t)
                                        msg_count += 1
                                        break
                    elif etype == "assistant":
                        for blk in (obj.get("message", {}).get("content") or []):
                            if isinstance(blk, dict) and blk.get("type") == "text":
                                t = blk.get("text", "").strip()
                                if t:
                                    texts.append(t)
                                    break
                except (json.JSONDecodeError, AttributeError):
                    pass
        if not title and texts:
            title = texts[0].split("\n")[0][:80]
    except OSError:
        pass
    return title, "\n".join(texts), msg_count


def _discover_files():
    """Find all session JSONL files with their mtimes and sizes."""
    files = []
    # Primary sessions directory
    if os.path.isdir(SESSIONS_DIR):
        for f in glob.glob(os.path.join(SESSIONS_DIR, "*.jsonl")):
            sid = os.path.basename(f).replace(".jsonl", "")
            stat = os.stat(f)
            files.append((sid, f, stat.st_mtime, stat.st_size, "coortx"))
    # External project sessions (if configured)
    if EXTERNAL_PROJECTS_DIR and os.path.isdir(EXTERNAL_PROJECTS_DIR):
        for pd in glob.glob(os.path.join(EXTERNAL_PROJECTS_DIR, "*")):
            if os.path.isdir(pd):
                for f in glob.glob(os.path.join(pd, "*.jsonl")):
                    sid = os.path.basename(f).replace(".jsonl", "")
                    stat = os.stat(f)
                    files.append((sid, f, stat.st_mtime, stat.st_size, "external"))
    return files


def ensure_index(force=False):
    """Build or incrementally update the FTS5 index.

    Only re-indexes files whose mtime OR size changed since last index.
    Checking both avoids re-indexing when a file is touched but not modified.
    Called automatically by search() with a cooldown to avoid
    hammering disk on every keystroke.
    """
    global _last_index_time
    now = time.time()
    if not force and (now - _last_index_time) < _INDEX_COOLDOWN:
        return
    _last_index_time = now

    conn = _get_conn()
    files = _discover_files()

    # Get existing indexed mtimes and sizes
    existing = {}
    for row in conn.execute("SELECT sid, mtime, size FROM sessions"):
        existing[row["sid"]] = (row["mtime"], row["size"])

    # Find what needs (re)indexing — skip if both mtime and size unchanged
    to_index = []
    current_sids = set()
    for sid, path, mtime, size, source in files:
        current_sids.add(sid)
        if sid not in existing:
            to_index.append((sid, path, mtime, size, source))
        else:
            old_mtime, old_size = existing[sid]
            if old_mtime != mtime or old_size != size:
                to_index.append((sid, path, mtime, size, source))

    # Remove deleted sessions
    deleted = set(existing.keys()) - current_sids
    if deleted:
        for sid in deleted:
            conn.execute("DELETE FROM sessions WHERE sid = ?", (sid,))
            conn.execute("DELETE FROM session_fts WHERE sid = ?", (sid,))
        conn.commit()

    if not to_index:
        return

    # Index changed files
    for sid, path, mtime, size, source in to_index:
        if source == "coortx":
            title, content, msg_count = _extract_session_text(path)
        else:
            title, content, msg_count = _extract_external_text(path)

        if not content:
            continue

        # Upsert into sessions table
        conn.execute("""INSERT OR REPLACE INTO sessions (sid, path, title, source, mtime, size, indexed_at, msg_count)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                     (sid, path, title, source, mtime, size, now, msg_count))

        # Upsert into FTS (delete old, insert new)
        conn.execute("DELETE FROM session_fts WHERE sid = ?", (sid,))
        # Truncate content for FTS (keep first 50KB — enough for search, avoids bloat)
        conn.execute("INSERT INTO session_fts (sid, title, content) VALUES (?, ?, ?)",
                     (sid, title or "", content[:50000]))

    conn.commit()


def search(query, limit=30):
    """Search all sessions using FTS5. Returns results with highlighted snippets.

    Returns: [{sid, title, snippet, match_count, rel, source, mtime}]
    """
    if not query or len(query) < 2:
        return []

    ensure_index()
    conn = _get_conn()
    now = time.time()

    # FTS5 search with snippet extraction
    # Use MATCH for FTS, with snippet() for context
    # Primary path: FTS5 MATCH (fast, word-boundary matching)
    # Fallback: LIKE substring match (slower, but catches partial/substring matches)
    rows = []
    try:
        # Escape FTS5 special chars but allow prefix matching
        fts_query = re.sub(r'[^\w\s]', ' ', query).strip()
        if not fts_query:
            return []

        # Try phrase match first, fall back to OR terms
        terms = fts_query.split()
        if len(terms) > 1:
            fts_expr = f'"{fts_query}" OR ' + " OR ".join(terms)
        else:
            fts_expr = f"{fts_query}*"  # prefix match for single term

        rows = conn.execute("""
            SELECT
                f.sid,
                s.title,
                s.source,
                s.mtime,
                s.msg_count,
                snippet(session_fts, 2, '⟨', '⟩', '…', 20) as snippet
            FROM session_fts f
            JOIN sessions s ON s.sid = f.sid
            WHERE session_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (fts_expr, limit)).fetchall()
    except Exception:
        rows = []

    # Fallback: substring LIKE match when FTS5 returns no results
    # This catches partial words, substrings, and patterns that FTS5
    # word-boundary tokenization misses (e.g., "sync" inside "DataSync")
    if not rows:
        rows = conn.execute("""
            SELECT
                f.sid,
                s.title,
                s.source,
                s.mtime,
                s.msg_count,
                substr(f.content, max(1, instr(lower(f.content), lower(?)) - 80), 200) as snippet
            FROM session_fts f
            JOIN sessions s ON s.sid = f.sid
            WHERE f.content LIKE ? OR f.title LIKE ?
            ORDER BY s.mtime DESC
            LIMIT ?
        """, (query, f"%{query}%", f"%{query}%", limit)).fetchall()

    results = []
    ql = query.lower()
    for row in rows:
        mtime = row["mtime"]
        diff = now - mtime
        if diff < 3600:
            rel = f"{int(diff/60)}m ago"
        elif diff < 86400:
            rel = f"{int(diff/3600)}h ago"
        elif diff < 604800:
            rel = f"{int(diff/86400)}d ago"
        else:
            rel = f"{int(diff/604800)}wk ago"

        snippet = row["snippet"] or ""
        # Count matches in snippet (approximate)
        match_count = snippet.lower().count(ql) if snippet else 1
        # Fallback: count ⟨⟩ markers from FTS snippet
        if not match_count:
            match_count = snippet.count("⟨")
        if not match_count:
            match_count = 1

        results.append({
            "sid": row["sid"],
            "title": row["title"] or row["sid"][:8],
            "snippet": snippet.replace("⟨", "").replace("⟩", ""),  # clean markers for display
            "snippet_marked": snippet,  # with ⟨⟩ markers for bold
            "match_count": match_count,
            "rel": rel,
            "source": row["source"],
            "active": diff < 600,
            "desktop": None,  # caller can enrich
            "win_id": None,
        })

    return results


def index_stats():
    """Return stats about the index."""
    conn = _get_conn()
    total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    by_source = conn.execute("SELECT source, COUNT(*) FROM sessions GROUP BY source").fetchall()
    last = conn.execute("SELECT MAX(indexed_at) FROM sessions").fetchone()[0]
    return {
        "total_sessions": total,
        "by_source": {r[0]: r[1] for r in by_source},
        "last_indexed": last,
        "db_size_kb": os.path.getsize(DB_PATH) // 1024 if os.path.exists(DB_PATH) else 0,
    }


def rebuild():
    """Force full rebuild of the index."""
    global _last_index_time
    # Connections live in _thread_local.conn (per-thread), NOT a _db_conn global.
    # Close this thread's handle BEFORE deleting the file — otherwise the process
    # keeps a live handle to the now-deleted inode and later writes vanish silently.
    conn = getattr(_thread_local, 'conn', None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _thread_local.conn = None
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    _last_index_time = 0
    ensure_index(force=True)


def start_background_indexer():
    """Launch a daemon thread that refreshes the index every 60s.
    Safe to call multiple times — only starts one thread."""
    global _background_indexer_started
    if _background_indexer_started:
        return
    _background_indexer_started = True

    def _indexer_loop():
        # Initial delay to let the server start up
        time.sleep(5)
        while True:
            try:
                with _index_lock:
                    ensure_index(force=True)
            except Exception:
                pass
            time.sleep(_BACKGROUND_INTERVAL)

    t = threading.Thread(target=_indexer_loop, daemon=True, name="thread-search-indexer")
    t.start()


# Auto-start background indexer on import (dashboard process)
start_background_indexer()


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"

    if cmd == "build":
        start = time.time()
        rebuild()
        elapsed = time.time() - start
        stats = index_stats()
        print(f"  ✅ Index built in {elapsed:.1f}s")
        print(f"  {stats['total_sessions']} sessions indexed ({stats['by_source']})")
        print(f"  DB size: {stats['db_size_kb']}KB")

    elif cmd == "search":
        q = " ".join(sys.argv[2:])
        if not q:
            print("Usage: thread_search_index.py search <query>")
            sys.exit(1)
        start = time.time()
        ensure_index()
        results = search(q)
        elapsed = time.time() - start
        print(f"  {len(results)} results for \"{q}\" in {elapsed*1000:.0f}ms")
        for r in results[:10]:
            print(f"    [{r['sid'][:8]}] {r['match_count']}× | {r['rel']:>7} | {r['title'][:50]}")
            if r.get("snippet"):
                print(f"      …{r['snippet'][:80]}…")

    elif cmd == "stats":
        ensure_index()
        stats = index_stats()
        print(f"  Sessions: {stats['total_sessions']} ({stats['by_source']})")
        print(f"  DB size: {stats['db_size_kb']}KB")
        last = stats['last_indexed']
        if last:
            print(f"  Last indexed: {time.strftime('%H:%M:%S', time.localtime(last))}")

    else:
        print("Commands: build, search <query>, stats")
