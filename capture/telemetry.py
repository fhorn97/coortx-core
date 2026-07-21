#!/usr/bin/env python3
"""
Work telemetry — app segments, AI app text capture, day blocks, CEO-style stats.

Coortx Core capture telemetry module.
Data under $COORTX_DATA_DIR/telemetry/ (segments.jsonl, captures.jsonl, memory.db).
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

TELEMETRY_DIR = os.path.join(DATA_DIR, 'telemetry')
SEGMENTS_PATH = os.path.join(TELEMETRY_DIR, "segments.jsonl")
CAPTURES_PATH = os.path.join(TELEMETRY_DIR, "captures.jsonl")
DB_PATH = os.path.join(TELEMETRY_DIR, "memory.db")
PREFS_PATH = os.path.join(TELEMETRY_DIR, "prefs.json")

# Apps we try to read chat text from (Accessibility)
CAPTURE_PROVIDERS = {
    "claude": ("Claude", "Claude Helper"),
    "chatgpt": ("ChatGPT",),
    "gemini": ("Gemini", "Google Gemini"),
}

# CLI / terminal emulators — infer AI provider from window title when possible
TERMINAL_APPS = frozenset({
    "Terminal", "iTerm2", "Warp", "Alacritty", "WezTerm", "kitty", "Ghostty",
})

# All apps tracked for day timeline (extend via prefs)
DEFAULT_TRACK_APPS = None  # None = track everything

SEGMENT_INTERVAL = 10
CAPTURE_INTERVAL = 30
CAPTURE_MIN_CHARS = 40
DEDUPE_WINDOW_SEC = 120

# JXA: walk accessibility tree of front window (best-effort for Electron apps)
AX_TEXT_JXA = r"""
function run() {
  const se = Application("System Events");
  const procs = se.processes.whose({ frontmost: true });
  if (!procs.length) return "";
  const proc = procs[0];
  const appName = proc.name();
  let win;
  try { win = proc.windows()[0]; } catch (e) { return appName + "\n"; }
  const parts = [];
  function walk(el, depth) {
    if (depth > 14 || parts.length > 400) return;
    try {
      const role = el.role();
      if (role === "AXStaticText" || role === "AXTextArea" || role === "AXTextField") {
        const v = el.value();
        if (v && String(v).trim().length > 2) parts.push(String(v).trim());
      }
    } catch (e) {}
    try {
      const kids = el.uiElements();
      for (let i = 0; i < kids.length; i++) walk(kids[i], depth + 1);
    } catch (e) {}
  }
  try { walk(win, 0); } catch (e) {}
  return parts.join("\n").slice(0, 50000);
}
"""


def _ensure_dir():
    os.makedirs(TELEMETRY_DIR, exist_ok=True)


def load_prefs():
    _ensure_dir()
    defaults = {
        "track_all_apps": True,
        "capture_providers": list(CAPTURE_PROVIDERS.keys()),
        "segment_interval": SEGMENT_INTERVAL,
        "capture_interval": CAPTURE_INTERVAL,
        "excluded_apps": ["1Password", "Keychain Access"],
    }
    if not os.path.exists(PREFS_PATH):
        return defaults
    try:
        with open(PREFS_PATH) as f:
            data = json.load(f)
        defaults.update(data)
        return defaults
    except Exception:
        return defaults


def save_prefs(prefs):
    _ensure_dir()
    with open(PREFS_PATH, "w") as f:
        json.dump(prefs, f, indent=2)


def init_db():
    _ensure_dir()
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS segment (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            app TEXT,
            bundle TEXT,
            window_title TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_segment_ts ON segment(ts);

        CREATE TABLE IF NOT EXISTS capture (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            provider TEXT NOT NULL,
            app TEXT,
            window_title TEXT,
            text TEXT,
            text_hash TEXT,
            char_count INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_capture_ts ON capture(ts);
        CREATE INDEX IF NOT EXISTS idx_capture_hash ON capture(text_hash);

        CREATE VIRTUAL TABLE IF NOT EXISTS capture_fts USING fts5(
            text, provider, window_title, app
        );
    """)
    conn.commit()
    conn.close()


def _sync_fts(conn, rowid):
    row = conn.execute(
        "SELECT text, provider, window_title, app FROM capture WHERE id = ?", (rowid,)
    ).fetchone()
    if not row:
        return
    conn.execute("DELETE FROM capture_fts WHERE rowid = ?", (rowid,))
    conn.execute(
        "INSERT INTO capture_fts(rowid, text, provider, window_title, app) VALUES (?, ?, ?, ?, ?)",
        (rowid, row[0], row[1], row[2], row[3]),
    )


def provider_for_app(app_name, window_title=None):
    if not app_name:
        return None
    for provider, names in CAPTURE_PROVIDERS.items():
        if app_name in names:
            return provider
    low = app_name.lower()
    if "claude" in low:
        return "claude"
    if "chatgpt" in low or "chat gpt" in low:
        return "chatgpt"

    win = (window_title or "").lower()
    is_terminal = app_name in TERMINAL_APPS or "terminal" in low or low in ("iterm", "iterm2")
    if is_terminal and win:
        if "claude" in win:
            return "claude"
        if "chatgpt" in win or "chat gpt" in win:
            return "chatgpt"
        if "kiro" in win:
            return "kiro"
    return None


def get_frontmost():
    """Return (app, bundle, window_title) via System Events."""
    script = '''
    tell application "System Events"
      set p to first application process whose frontmost is true
      set appName to name of p
      set bid to bundle identifier of p
      try
        set wn to name of front window of p
      on error
        set wn to ""
      end try
    end tell
    return appName & tab & bid & tab & wn
    '''
    try:
        out = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=8,
        )
        if out.returncode != 0:
            return None, None, None
        parts = out.stdout.strip().split("\t", 2)
        while len(parts) < 3:
            parts.append("")
        return parts[0], parts[1], parts[2]
    except Exception:
        return None, None, None


def extract_ax_text():
    """Best-effort UI text from frontmost window (needs Accessibility)."""
    try:
        out = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", AX_TEXT_JXA],
            capture_output=True, text=True, timeout=25,
        )
        if out.returncode != 0:
            return ""
        return (out.stdout or "").strip()
    except Exception:
        return ""


def _append_jsonl(path, obj):
    _ensure_dir()
    with open(path, "a") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def append_segment(ts=None, app=None, bundle=None, window_title=None):
    ts = ts or time.time()
    row = {"ts": ts, "app": app or "", "bundle": bundle or "", "window": window_title or ""}
    _append_jsonl(SEGMENTS_PATH, row)
    init_db()
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO segment (ts, app, bundle, window_title) VALUES (?, ?, ?, ?)",
        (ts, row["app"], row["bundle"], row["window"]),
    )
    conn.commit()
    conn.close()
    return row


def append_capture(provider, text, app="", window_title="", ts=None):
    text = (text or "").strip()
    if len(text) < CAPTURE_MIN_CHARS:
        return None
    ts = ts or time.time()
    text_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    row = {
        "ts": ts,
        "provider": provider,
        "app": app,
        "window": window_title,
        "text": text[:80000],
        "text_hash": text_hash,
        "char_count": len(text),
    }
    _append_jsonl(CAPTURES_PATH, row)
    init_db()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        "INSERT INTO capture (ts, provider, app, window_title, text, text_hash, char_count) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ts, provider, app, window_title, row["text"], text_hash, row["char_count"]),
    )
    rid = cur.lastrowid
    _sync_fts(conn, rid)
    conn.commit()
    conn.close()
    return row


def last_capture_hash(provider, within_sec=300):
    init_db()
    cutoff = time.time() - within_sec
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT text_hash FROM capture WHERE provider = ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
        (provider, cutoff),
    ).fetchone()
    conn.close()
    return row[0] if row else None


def load_segments(since_ts=None, until_ts=None):
    init_db()
    conn = sqlite3.connect(DB_PATH)
    q = "SELECT ts, app, bundle, window_title FROM segment WHERE 1=1"
    args = []
    if since_ts is not None:
        q += " AND ts >= ?"
        args.append(since_ts)
    if until_ts is not None:
        q += " AND ts <= ?"
        args.append(until_ts)
    q += " ORDER BY ts ASC"
    rows = conn.execute(q, args).fetchall()
    conn.close()
    return [
        {"ts": r[0], "app": r[1] or "", "bundle": r[2] or "", "window": r[3] or ""}
        for r in rows
    ]


def load_captures(since_ts=None, limit=50):
    init_db()
    conn = sqlite3.connect(DB_PATH)
    q = "SELECT ts, provider, app, window_title, text, char_count FROM capture WHERE 1=1"
    args = []
    if since_ts is not None:
        q += " AND ts >= ?"
        args.append(since_ts)
    q += " ORDER BY ts DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(q, args).fetchall()
    conn.close()
    return [
        {
            "ts": r[0], "provider": r[1], "app": r[2], "window": r[3] or "",
            "text": r[4] or "", "char_count": r[5] or 0,
        }
        for r in rows
    ]


def day_bounds(date_str=None):
    if date_str:
        d = datetime.strptime(date_str, "%Y-%m-%d")
    else:
        d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = d.timestamp()
    end = (d + timedelta(days=1)).timestamp()
    return start, end


def build_blocks(segments, gap_sec=90):
    """Merge consecutive segments with same app+window; gap ends a block."""
    if not segments:
        return []
    blocks = []
    cur = None
    for seg in segments:
        key = (seg["app"], seg["window"])
        if cur is None:
            cur = {"app": seg["app"], "window": seg["window"], "start": seg["ts"], "end": seg["ts"], "samples": 1}
            continue
        gap = seg["ts"] - cur["end"]
        same = (seg["app"], seg["window"]) == (cur["app"], cur["window"])
        if same and gap <= gap_sec:
            cur["end"] = seg["ts"]
            cur["samples"] += 1
        else:
            blocks.append(cur)
            cur = {"app": seg["app"], "window": seg["window"], "start": seg["ts"], "end": seg["ts"], "samples": 1}
    if cur:
        blocks.append(cur)
    for b in blocks:
        b["duration_sec"] = max(0, b["end"] - b["start"])
        b["provider"] = provider_for_app(b["app"], b.get("window"))
    return blocks


def count_switches(segments):
    if len(segments) < 2:
        return 0
    switches = 0
    prev = (segments[0]["app"], segments[0]["window"])
    for seg in segments[1:]:
        key = (seg["app"], seg["window"])
        if key != prev:
            switches += 1
            prev = key
    return switches


def app_minutes(blocks, app_names):
    names = set(app_names)
    sec = sum(b["duration_sec"] for b in blocks if b["app"] in names)
    return round(sec / 60, 1)


def provider_minutes(blocks, provider):
    sec = sum(b["duration_sec"] for b in blocks if b.get("provider") == provider)
    return round(sec / 60, 1)


def build_day_stats(date_str=None):
    start, end = day_bounds(date_str)
    segments = load_segments(since_ts=start, until_ts=end)
    blocks = build_blocks(segments)
    captures = load_captures(since_ts=start, limit=200)
    switches = count_switches(segments)

    durations = [b["duration_sec"] for b in blocks if b["duration_sec"] > 0]
    longest = max(durations) if durations else 0
    ai_blocks = [b for b in blocks if b.get("provider") in ("claude", "chatgpt")]

    # Rapid switching: 3+ app changes in 10 minutes
    waste_spikes = 0
    if len(segments) >= 3:
        for i in range(len(segments)):
            t0 = segments[i]["ts"]
            apps = set()
            for seg in segments[i:]:
                if seg["ts"] - t0 > 600:
                    break
                apps.add(seg["app"])
            if len(apps) >= 4:
                waste_spikes += 1

    insights = []
    claude_m = provider_minutes(blocks, "claude")
    chatgpt_m = provider_minutes(blocks, "chatgpt")
    if switches > 40:
        insights.append(f"High switching day ({switches} context changes) — batch similar work.")
    if claude_m + chatgpt_m > 90 and longest < 1200:
        insights.append("Lots of AI app time but no long focus blocks — pick one thread and pin it.")
    if longest >= 2700:
        insights.append(f"Strong deep block ({int(longest // 60)} min) — protect that window tomorrow.")
    if not segments:
        insights.append("No telemetry yet — run `coortx telemetry start` and grant Accessibility.")

    return {
        "date": date_str or datetime.now().strftime("%Y-%m-%d"),
        "segment_count": len(segments),
        "block_count": len(blocks),
        "capture_count": len(captures),
        "switches": switches,
        "longest_block_sec": longest,
        "longest_block_min": round(longest / 60, 1),
        "claude_min": claude_m,
        "chatgpt_min": chatgpt_m,
        "ai_capture_chars": sum(c.get("char_count", 0) for c in captures),
        "waste_spikes": waste_spikes,
        "blocks": blocks,
        "captures": captures[:15],
        "insights": insights[:5],
        "active_minutes": round(sum(b["duration_sec"] for b in blocks) / 60, 1),
    }


def search_captures(query, limit=25):
    query = (query or "").strip()
    if not query or len(query) < 2:
        return []
    init_db()
    conn = sqlite3.connect(DB_PATH)
    rows = []
    fts_q = re.sub(r'[^\w\s-]', ' ', query).strip()
    if fts_q:
        try:
            rows = conn.execute(
                "SELECT c.ts, c.provider, c.app, c.window_title, "
                "snippet(capture_fts, 0, '', '', '…', 80) "
                "FROM capture_fts f JOIN capture c ON c.id = f.rowid "
                "WHERE capture_fts MATCH ? ORDER BY rank LIMIT ?",
                (fts_q, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    if not rows:
        rows = conn.execute(
            "SELECT ts, provider, app, window_title, substr(text, 1, 200) FROM capture "
            "WHERE text LIKE ? ORDER BY ts DESC LIMIT ?",
            (f"%{query}%", limit),
        ).fetchall()
    conn.close()
    return [
        {"ts": r[0], "provider": r[1], "app": r[2], "window": r[3] or "", "snippet": r[4] or ""}
        for r in rows
    ]


def provider_memory_quality(provider, date_str=None):
    """How much durable text we have for an AI provider today."""
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")
    stats = build_day_stats(date_str)
    caps = stats.get("capture_count", 0) or 0
    segs = stats.get("segment_count", 0) or 0
    prov_caps = sum(
        1 for c in (stats.get("captures") or [])
        if c.get("provider") == provider and (c.get("char_count") or len(c.get("text") or "")) >= 40
    )
    ok = prov_caps >= 2 or caps >= 5
    return {
        "provider": provider,
        "captures": caps,
        "provider_captures": prov_caps,
        "segments": segs,
        "reliable": ok,
        "message": (
            f"Window titles tracked; {prov_caps} rich text capture(s) today."
            if ok else
            f"Mostly window memory — only {prov_caps} full text capture(s). Keep {provider.title()} frontmost 30s+."
        ),
    }


def format_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def format_duration(sec):
    if sec < 60:
        return f"{int(sec)}s"
    m = int(sec // 60)
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h {m % 60}m"


def launchagent_running(label_fragment):
    try:
        out = subprocess.run(
            ["launchctl", "list"],
            capture_output=True, text=True, timeout=5,
        )
        return label_fragment in (out.stdout or "")
    except Exception:
        return False


def telemetry_status():
    return {
        "segment_watcher": launchagent_running("coortx-segment-watcher"),
        "ambient_capture": launchagent_running("coortx-ambient-capture"),
    }


def maybe_capture():
    """One capture cycle if front app is Claude/ChatGPT."""
    app, bundle, window = get_frontmost()
    provider = provider_for_app(app)
    if not provider:
        return None
    prefs = load_prefs()
    if provider not in prefs.get("capture_providers", list(CAPTURE_PROVIDERS.keys())):
        return None
    text = extract_ax_text()
    if not text:
        text = window or ""
    h = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    if h == last_capture_hash(provider, within_sec=DEDUPE_WINDOW_SEC):
        return None
    return append_capture(provider, text, app=app, window_title=window)


def maybe_segment():
    """Record frontmost app if not excluded."""
    app, bundle, window = get_frontmost()
    if not app:
        return None
    prefs = load_prefs()
    if app in prefs.get("excluded_apps", []):
        return None
    return append_segment(app=app, bundle=bundle, window_title=window)


def _rel_from_age(age_seconds):
    if age_seconds < 60:
        return "just now"
    if age_seconds < 3600:
        return f"{int(age_seconds / 60)}m ago"
    if age_seconds < 86400:
        return f"{int(age_seconds / 3600)}h ago"
    if age_seconds < 604800:
        return f"{int(age_seconds / 86400)}d ago"
    return f"{int(age_seconds / 604800)}wk ago"


def build_provider_sessions(provider, date_str=None, thread_gap_sec=1800):
    """
    Build session dicts from telemetry blocks + captures for Claude/ChatGPT.
    Each merged window block becomes a 'thread' you can open in the same dashboard UI.
    """
    provider = (provider or "").lower()
    if provider not in CAPTURE_PROVIDERS:
        return []
    start, end = day_bounds(date_str)
    segments = load_segments(since_ts=start, until_ts=end)
    blocks = [b for b in build_blocks(segments) if b.get("provider") == provider]
    if not blocks:
        return []
    captures = [
        c for c in load_captures(since_ts=start, limit=500)
        if c.get("provider") == provider
    ]
    threads = []
    cur = None
    for b in blocks:
        win = (b.get("window") or "").strip() or f"{provider.title()} chat"
        if cur and cur["window"] == win and b["start"] - cur["end"] <= thread_gap_sec:
            cur["end"] = max(cur["end"], b["end"])
            cur["duration_sec"] += b["duration_sec"]
        else:
            if cur:
                threads.append(cur)
            cur = {
                "window": win,
                "start": b["start"],
                "end": b["end"],
                "duration_sec": b["duration_sec"],
                "app": b.get("app", ""),
            }
    if cur:
        threads.append(cur)

    now = time.time()
    sessions = []
    for t in threads:
        sid_full = f"{provider}-{hashlib.md5((str(t['window']) + ':' + str(int(t['start']))).encode()).hexdigest()[:12]}"
        caps = [c for c in captures if t["start"] <= c["ts"] <= t["end"] + 120]
        excerpt = caps[-1]["text"] if caps else ""
        if not excerpt and t["window"]:
            excerpt = t["window"]
        age = max(0, now - t["end"])
        sessions.append({
            "sid": sid_full[:8],
            "sid_full": sid_full,
            "title": t["window"][:100],
            "msgs": max(1, len(caps) * 4 + int(t["duration_sec"] / 90)),
            "rel": _rel_from_age(age),
            "age_seconds": age,
            "active": age < 600,
            "open": age < 7200,
            "provider": provider,
            "source": "telemetry",
            "excerpt": excerpt[:8000],
            "capture_count": len(caps),
            "start_ts": t["start"],
            "end_ts": t["end"],
            "duration_sec": t["duration_sec"],
        })
    sessions.sort(key=lambda x: x["age_seconds"])
    return sessions


def get_provider_session(sid_full, provider=None):
    """Resolve a telemetry thread session by sid."""
    if not sid_full:
        return None
    prov = provider or (sid_full.split("-")[0] if "-" in sid_full else None)
    if prov not in CAPTURE_PROVIDERS:
        return None
    for s in build_provider_sessions(prov):
        if s["sid_full"] == sid_full or s["sid"] == sid_full[:8]:
            return s
    return None


def captures_for_session(session):
    """All text captures for a provider thread session."""
    if not session or session.get("source") != "telemetry":
        return []
    start = session.get("start_ts", 0) - 30
    end = session.get("end_ts", time.time()) + 120
    prov = session.get("provider")
    return [
        c for c in load_captures(since_ts=start, limit=200)
        if c.get("provider") == prov and start <= c["ts"] <= end
    ]


def ai_refocus_from_session(session):
    """Lightweight refocus-shaped dict from captured UI text."""
    text = (session.get("excerpt") or "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and len(ln.strip()) > 8]
    if not lines:
        title = session.get("title", "this thread")
        return {
            "rec": f"Continue in {session.get('provider', 'AI').title()}: {title[:80]}",
            "next": [f"Re-open {title[:60]} in the app and pick up where you left off."],
            "done": [],
            "holes": [],
        }
    tail = lines[-3:]
    return {
        "rec": tail[-1][:220],
        "next": [tail[-1][:120]],
        "done": tail[:-1][:2] if len(tail) > 1 else [],
        "holes": [],
    }
