#!/usr/bin/env python3
"""
Shared data layer — session loading, refocus, titles, actions.

Extracted from dashboard.py so dashboard_v2.py can import this instead of
the entire 278KB classic dashboard. See docs/CONSOLIDATION.md Phase 1.

Coortx Core — portable session data access layer.
"""
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from urllib.parse import quote

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import intel
import memory_store

try:
    import telemetry
except ImportError:
    telemetry = None

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
PROVIDERS = ("coortx", "claude", "claude-desktop", "chatgpt", "gemini", "all")
SESSIONS_DIR = os.path.join(DATA_DIR, 'sessions')
BRAIN_DIR = os.path.join(DATA_DIR, 'logs')
SUMMARY_SCRIPT = os.path.join(DATA_DIR, "session-summary.py")
TITLE_CACHE_FILE = os.path.join(DATA_DIR, "title-cache.json")
CLAUDE_PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
HANDOFF_PATH = os.path.join(BRAIN_DIR, "handoff.md")

# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------
_sessions_cache = {"data": None, "ts": 0.0}
_all_sessions_cache = {"data": None, "ts": 0.0}
_watcher_cache = {"value": None, "ts": 0.0}
_focus_scores_cache = {"data": None, "ts": 0.0}
_claude_sessions_cache = {"data": None, "ts": 0.0}
_dur_cache = {}  # sid_full -> delta_seconds

SESSION_TTL = 5
ALL_SESSION_TTL = 30
WATCHER_TTL = 15
_FOCUS_SCORES_TTL = 60
_CLAUDE_SESSION_TTL = 30

# ---------------------------------------------------------------------------
# Per-file parse cache (redesign phase 6b perf fix)
#
# get_all_sessions()/get_claude_code_sessions() used to re-read EVERY jsonl on
# every TTL-expired pass (~28k lines over ~300 files → the 7-8s Home render).
# This cache keys each file's parsed payload on (mtime, size): only files that
# actually changed since the last pass get re-read. Age/rel strings are still
# computed fresh from mtime each pass, so output shape and values are
# identical to the uncached code for every consumer.
# ---------------------------------------------------------------------------
_file_parse_cache = {}  # path -> (mtime, size, payload)
_file_parse_lock = threading.Lock()


def _parse_cached(path, parser, mtime=None):
    """Return parser(path), re-running it only when the file's (mtime, size)
    changed. Pass mtime when the caller already stat'ed the file."""
    try:
        st = os.stat(path)
        key = (st.st_mtime if mtime is None else mtime, st.st_size)
    except OSError:
        return None
    with _file_parse_lock:
        hit = _file_parse_cache.get(path)
        if hit and (hit[0], hit[1]) == key:
            return hit[2]
    payload = parser(path)
    with _file_parse_lock:
        if len(_file_parse_cache) > 4000:  # bound growth across long uptimes
            _file_parse_cache.clear()
        _file_parse_cache[path] = (key[0], key[1], payload)
    return payload


def _count_lines(path):
    with open(path) as f:
        return sum(1 for _ in f)


# ---------------------------------------------------------------------------
# Accurate last-message timestamp (not file mtime)
#
# File mtime is unreliable: Spotlight indexing, Time Machine, session lock
# renewal, and other background processes all touch the file without adding
# a message. The real signal is the timestamp INSIDE the last message line.
# ---------------------------------------------------------------------------
_last_msg_ts_cache_dl = {}  # path -> (file_size, last_ts)


def _get_last_msg_ts(path, source="coortx"):
    """Read the last actual message timestamp from a JSONL session file.

    - Coortx format: data.meta.timestamp (Unix epoch int)
    - Claude Code format: top-level "timestamp" (ISO 8601 string)

    Cached by file size (cheaper than mtime for repeated calls in a loop).
    Returns Unix timestamp (float) or None.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None

    cached = _last_msg_ts_cache_dl.get(path)
    if cached and cached[0] == size:
        return cached[1]

    last_ts = None
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fsize = fh.tell()
            read_size = min(fsize, 32 * 1024)
            fh.seek(max(0, fsize - read_size))
            chunk = fh.read().decode("utf-8", errors="replace")

        for line in reversed(chunk.strip().split("\n")):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue

            if source == "claude":
                # Claude Code: top-level "timestamp" as ISO string
                ts_str = obj.get("timestamp")
                if ts_str and isinstance(ts_str, str):
                    try:
                        from datetime import timezone
                        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        last_ts = dt.timestamp()
                        break
                    except (ValueError, TypeError):
                        pass
            else:
                # Coortx: data.meta.timestamp as Unix epoch
                data = obj.get("data")
                if isinstance(data, dict):
                    meta = data.get("meta")
                    if isinstance(meta, dict) and "timestamp" in meta:
                        ts_val = meta["timestamp"]
                        if isinstance(ts_val, (int, float)) and ts_val > 1_000_000_000:
                            last_ts = float(ts_val)
                            break
    except (OSError, MemoryError):
        pass

    _last_msg_ts_cache_dl[path] = (size, last_ts)
    return last_ts


def _session_age_from_jsonl(jsonl_path, source="coortx"):
    """Get the age in seconds since the last real message, falling back to mtime."""
    last_ts = _get_last_msg_ts(jsonl_path, source)
    if last_ts:
        return time.time() - last_ts
    # Fallback to file mtime
    try:
        return time.time() - os.path.getmtime(jsonl_path)
    except OSError:
        return 99999

# ---------------------------------------------------------------------------
# Title cache
# ---------------------------------------------------------------------------
_title_cache = {}
_title_cache_loaded = False
_title_cache_lock = threading.Lock()


def _load_title_cache():
    global _title_cache, _title_cache_loaded
    if _title_cache_loaded:
        return
    _title_cache_loaded = True
    try:
        if os.path.exists(TITLE_CACHE_FILE):
            with open(TITLE_CACHE_FILE) as f:
                _title_cache = json.load(f)
    except Exception:
        _title_cache = {}


def _save_title_cache():
    try:
        with open(TITLE_CACHE_FILE, 'w') as f:
            json.dump(_title_cache, f)
    except Exception:
        pass


def get_title(jsonl_path):
    """Get session title — uses LLM-powered title_cache_v2 with incremental updates.
    
    Falls back to keyword matcher (session-summary.py) if LLM unavailable.
    """
    # Extract sid8 from path for title_cache_v2
    basename = os.path.basename(jsonl_path)
    sid8 = basename[:8] if len(basename) >= 8 else None

    # Primary: LLM-powered incremental title cache
    if sid8:
        try:
            import title_cache_v2
            title = title_cache_v2.get_title(sid8)
            if title and title != "untitled":
                return title
        except Exception:
            pass

    # Fallback: keyword matcher (session-summary.py) with mtime cache
    _load_title_cache()
    try:
        mtime = os.path.getmtime(jsonl_path)
        with _title_cache_lock:
            cached = _title_cache.get(jsonl_path)
        if cached and cached[1] == mtime:
            return cached[0]
        result = subprocess.run(["python3", SUMMARY_SCRIPT, jsonl_path],
                                capture_output=True, text=True, timeout=5)
        title = result.stdout.strip() or "untitled"
        with _title_cache_lock:
            _title_cache[jsonl_path] = [title, mtime]
        _save_title_cache()
        return title
    except Exception:
        return "untitled"


def _preload_titles():
    """Warm the title cache for all live sessions in a background thread."""
    _load_title_cache()
    for lock in glob.glob(os.path.join(SESSIONS_DIR, "*.lock")):
        sid = os.path.basename(lock).replace(".lock", "")
        jsonl = os.path.join(SESSIONS_DIR, f"{sid}.jsonl")
        if os.path.exists(jsonl):
            get_title(jsonl)


# ---------------------------------------------------------------------------
# Session loading
# ---------------------------------------------------------------------------

def get_sessions():
    now = time.time()
    if _sessions_cache["data"] is not None and now - _sessions_cache["ts"] < SESSION_TTL:
        return _sessions_cache["data"]

    locks = glob.glob(os.path.join(SESSIONS_DIR, "*.lock"))
    sessions = []
    for lock in locks:
        sid = os.path.basename(lock).replace(".lock", "")
        # Bug 5 fix: verify PID is alive before treating as open
        try:
            with open(lock) as f:
                lock_data = json.load(f)
            pid = lock_data.get("pid")
            if pid:
                os.kill(pid, 0)
        except ProcessLookupError:
            continue  # dead PID — skip this lock file
        except (PermissionError, OSError):
            pass  # PermissionError = alive (different user)
        except (json.JSONDecodeError, FileNotFoundError, KeyError):
            continue
        jsonl = os.path.join(SESSIONS_DIR, f"{sid}.jsonl")
        if not os.path.exists(jsonl):
            continue
        mtime = os.path.getmtime(jsonl)
        diff = _session_age_from_jsonl(jsonl, "coortx")
        msgs = _parse_cached(jsonl, _count_lines, mtime=mtime)
        if msgs is None:
            continue
        title = get_title(jsonl)
        if diff < 60:     rel = "just now"
        elif diff < 3600: rel = f"{int(diff/60)}m ago"
        elif diff < 86400: rel = f"{int(diff/3600)}h ago"
        else:             rel = f"{int(diff/86400)}d ago"
        sessions.append({
            "sid": sid[:8], "sid_full": sid, "title": title, "msgs": msgs,
            "rel": rel, "age_seconds": diff, "active": diff < 600,
            "provider": "coortx", "open": True,  # verified alive PID
        })
    sessions.sort(key=lambda x: x["age_seconds"])
    _sessions_cache.update({"data": sessions, "ts": time.time()})
    return sessions


_all_sessions_refreshing = {"on": False}


def get_all_sessions():
    """All sessions (Coortx + Claude Code), TTL-cached with stale-while-
    revalidate: an expired cache is served immediately while ONE background
    thread rebuilds it, so no page render ever waits on the ~300ms full pass
    (ps subprocess + 300-file stat sweep). First-ever call is synchronous."""
    now = time.time()
    stale = _all_sessions_cache["data"]
    if stale is not None and now - _all_sessions_cache["ts"] < ALL_SESSION_TTL:
        return stale
    if stale is not None:
        if not _all_sessions_refreshing["on"]:
            _all_sessions_refreshing["on"] = True

            def _refresh():
                try:
                    data = _build_all_sessions(time.time())
                    _all_sessions_cache.update({"data": data, "ts": time.time()})
                except Exception:
                    pass
                finally:
                    _all_sessions_refreshing["on"] = False
            threading.Thread(target=_refresh, daemon=True).start()
        return stale
    data = _build_all_sessions(now)
    _all_sessions_cache.update({"data": data, "ts": time.time()})
    return data


def _build_all_sessions(now):
    # Bug 5 fix: Check which lock files have alive PIDs.
    # Stale locks (dead PID) should not count as "open".
    _alive_lock_sids = set()
    for l in glob.glob(os.path.join(SESSIONS_DIR, "*.lock")):
        sid = os.path.basename(l).replace(".lock", "")
        try:
            with open(l) as f:
                lock_data = json.load(f)
            pid = lock_data.get("pid")
            if pid:
                os.kill(pid, 0)  # signal 0 = check existence
                _alive_lock_sids.add(sid)
        except ProcessLookupError:
            # PID is dead — stale lock file, don't count as open
            pass
        except (PermissionError, OSError):
            # PermissionError = PID exists but different user — still alive
            _alive_lock_sids.add(sid)
        except (json.JSONDecodeError, FileNotFoundError, KeyError):
            pass
    lock_sids = _alive_lock_sids
    sessions = []
    for jsonl in glob.glob(os.path.join(SESSIONS_DIR, "*.jsonl")):
        sid = os.path.basename(jsonl).replace(".jsonl", "")
        mtime = os.path.getmtime(jsonl)
        diff = _session_age_from_jsonl(jsonl, "coortx")
        msgs = _parse_cached(jsonl, _count_lines, mtime=mtime)
        if not msgs:
            continue
        title = get_title(jsonl)
        if diff < 60:       rel = "just now"
        elif diff < 3600:   rel = f"{int(diff/60)}m ago"
        elif diff < 86400:  rel = f"{int(diff/3600)}h ago"
        elif diff < 604800: rel = f"{int(diff/86400)}d ago"
        else:               rel = f"{int(diff/604800)}wk ago"
        has_lock = sid in lock_sids
        sessions.append({
            "sid": sid[:8], "sid_full": sid, "title": title, "msgs": msgs,
            "rel": rel, "age_seconds": diff, "active": has_lock and diff < 600,
            "open": has_lock, "provider": "coortx",
        })
    sessions.extend(get_claude_code_sessions())
    # Deduplicate by sid_full
    seen = set()
    sessions = [s for s in sessions if s["sid_full"] not in seen and not seen.add(s["sid_full"])]
    sessions.sort(key=lambda x: x["age_seconds"])
    return sessions


def get_scoped_sessions(scope="today"):
    if scope == "today":
        return get_sessions()
    if scope == "3h":
        return [s for s in get_all_sessions() if s.get("age_seconds", 999999) < 10800]
    if scope == "week":
        return [s for s in get_all_sessions() if s.get("age_seconds", 999999) < 7 * 86400]
    return get_sessions()


def get_open_sessions():
    return [s for s in get_all_sessions() if s.get("open")]


# ---------------------------------------------------------------------------
# Claude Code sessions
# ---------------------------------------------------------------------------

def _claude_code_title(jsonl_path):
    # Check title cache first (refocus may have generated a better title)
    _load_title_cache()
    try:
        mtime = os.path.getmtime(jsonl_path)
        with _title_cache_lock:
            cached = _title_cache.get(jsonl_path)
        if cached and cached[1] == mtime:
            return cached[0]
    except Exception:
        pass
    try:
        with open(jsonl_path) as f:
            first_user = None
            for line in f:
                try:
                    d = json.loads(line)
                    if d.get("type") == "ai-title":
                        t = d.get("aiTitle", "").strip()
                        if t:
                            return t[:100]
                    if d.get("type") == "user" and first_user is None:
                        content = d.get("message", {}).get("content", "")
                        if isinstance(content, str):
                            first_user = content.strip().split("\n")[0][:80]
                        elif isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict) and block.get("type") == "text":
                                    first_user = block.get("text", "").strip().split("\n")[0][:80]
                                    break
                except Exception:
                    pass
            return first_user or "untitled"
    except Exception:
        return "untitled"


def _scan_claude_jsonl(path):
    """One pass over a Claude Code transcript: user-message count + fallback
    title (first ai-title record, else first user line — the same values
    _claude_code_title extracts, without a second full read). Cached per
    (mtime, size) via _parse_cached."""
    user_msgs = 0
    ai_title = None
    first_user = None
    _NOISE_TAGS = ('<local-command-caveat>', '<command-name>',
                   '<local-command-stdout>', '<system-reminder>')
    try:
        with open(path) as f:
            for line in f:
                is_user = '"type":"user"' in line or '"type": "user"' in line
                if is_user:
                    # Don't count tool_result entries or meta/noise as user msgs
                    if '"tool_result"' in line or '"isMeta":true' in line or '"isMeta": true' in line:
                        continue
                    # Fast check for noise tags (avoid full parse)
                    if '<local-command' in line or '<command-name>' in line or '<system-reminder>' in line:
                        continue
                    user_msgs += 1
                if ai_title is None and '"ai-title"' in line:
                    try:
                        rec = json.loads(line)
                        if rec.get("type") == "ai-title":
                            t = rec.get("aiTitle", "").strip()
                            if t:
                                ai_title = t[:100]
                    except Exception:
                        pass
                if first_user is None and is_user and '"tool_result"' not in line:
                    try:
                        rec = json.loads(line)
                        if rec.get("type") == "user" and not rec.get("isMeta"):
                            content = rec.get("message", {}).get("content", "")
                            if isinstance(content, str):
                                text = content.strip()
                                if text and not text.startswith(_NOISE_TAGS):
                                    first_user = text.split("\n")[0][:80]
                            elif isinstance(content, list):
                                for block in content:
                                    if isinstance(block, dict) and block.get("type") == "text":
                                        text = block.get("text", "").strip()
                                        if text and not text.startswith(_NOISE_TAGS):
                                            first_user = text.split("\n")[0][:80]
                                            break
                    except Exception:
                        pass
    except OSError:
        return None
    return {"user_msgs": user_msgs, "title": ai_title or first_user or "untitled"}


def get_claude_code_sessions():
    global _claude_sessions_cache
    now = time.time()
    if _claude_sessions_cache["data"] is not None and now - _claude_sessions_cache["ts"] < _CLAUDE_SESSION_TTL:
        return _claude_sessions_cache["data"]

    # Check which Claude CLI processes are running (open terminal windows)
    claude_ttys = set()
    try:
        import subprocess as _sp
        result = _sp.run(["ps", "-eo", "tty,command"], capture_output=True, text=True, timeout=3)
        for line in result.stdout.splitlines():
            if line.strip().endswith("claude") or "\tclaude" in line:
                tty = line.split()[0]
                if tty != "??":
                    claude_ttys.add(tty)
    except Exception:
        pass
    has_running_claude = len(claude_ttys) > 0
    sessions = []
    if not os.path.exists(CLAUDE_PROJECTS_DIR):
        _claude_sessions_cache.update({"data": [], "ts": now})
        return []
    for project_dir in glob.glob(os.path.join(CLAUDE_PROJECTS_DIR, "*")):
        if not os.path.isdir(project_dir):
            continue
        for jsonl in glob.glob(os.path.join(project_dir, "*.jsonl")):
            sid = os.path.basename(jsonl).replace(".jsonl", "")
            try:
                mtime = os.path.getmtime(jsonl)
                diff = _session_age_from_jsonl(jsonl, "claude")
                scan = _parse_cached(jsonl, _scan_claude_jsonl, mtime=mtime)
                if not scan or scan["user_msgs"] == 0:
                    continue
                user_msgs = scan["user_msgs"]
                # Title cache first (refocus may have generated a better title),
                # then the scanned fallback — same precedence _claude_code_title used.
                _load_title_cache()
                with _title_cache_lock:
                    cached_t = _title_cache.get(jsonl)
                title = cached_t[0] if (cached_t and cached_t[1] == mtime) else scan["title"]
                if diff < 60:       rel = "just now"
                elif diff < 3600:   rel = f"{int(diff/60)}m ago"
                elif diff < 86400:  rel = f"{int(diff/3600)}h ago"
                elif diff < 604800: rel = f"{int(diff/86400)}d ago"
                else:               rel = f"{int(diff/604800)}wk ago"
                sessions.append({
                    "sid": sid[:8], "sid_full": sid, "title": title, "msgs": user_msgs,
                    "rel": rel, "age_seconds": diff, "active": diff < 600,
                    "open": has_running_claude and diff < 86400, "provider": "claude", "source": "claude-code",
                    "jsonl_path": jsonl,
                })
            except Exception:
                continue
    sessions.sort(key=lambda x: x["age_seconds"])
    _claude_sessions_cache.update({"data": sessions, "ts": now})
    return sessions


# ---------------------------------------------------------------------------
# Provider helpers
# ---------------------------------------------------------------------------

def normalize_provider(provider):
    p = (provider or "coortx").lower().strip()
    return p if p in PROVIDERS else "coortx"


def phref(path, provider="coortx", **params):
    parts = []
    if normalize_provider(provider) != "coortx":
        parts.append(f"provider={quote(provider)}")
    for key, val in params.items():
        if val is not None and val != "":
            parts.append(f"{quote(key)}={quote(str(val))}")
    return path if not parts else f"{path}?{'&'.join(parts)}"


def session_provider(session):
    if not session:
        return "coortx"
    return normalize_provider(session.get("provider") or "coortx")


def provider_tag_html(session):
    p = session_provider(session)
    labels = {
        "coortx": "Coortx CLI",
        "claude": "Claude Code",
        "claude-desktop": "Claude Desktop",
        "claude-web": "Claude.ai",
        "chatgpt": "ChatGPT",
        "gemini": "Gemini",
        "cursor": "Cursor",
    }
    return f'<span class="src-tag {p}">{escape_html(labels.get(p, p.title()))}</span>'


def is_claude_code_session(session):
    return bool(session and session.get("source") == "claude-code")


def is_ai_session(session):
    return bool(session and session.get("provider") in ("claude", "chatgpt")
                and session.get("source") != "claude-code")


def provider_brand(provider):
    return {
        "coortx": "coortx", "claude": "claude", "chatgpt": "chatgpt", "all": "all sources",
    }.get(normalize_provider(provider), "coortx")


def get_dashboard_sessions(provider="coortx", active_only=False):
    p = normalize_provider(provider)
    if p == "coortx":
        return get_sessions() if active_only else get_all_sessions()
    if p in ("claude", "chatgpt") and telemetry:
        return telemetry.build_provider_sessions(p)
    if p == "all":
        base = get_open_sessions() if active_only else get_all_sessions()
        if telemetry:
            extra = []
            for pr in ("claude", "chatgpt"):
                extra.extend(telemetry.build_provider_sessions(pr))
            base = base + extra
            base.sort(key=lambda x: x["age_seconds"])
        return base
    return get_sessions() if active_only else get_all_sessions()


def find_session_by_sid(sid, sessions=None, provider="coortx"):
    if not sid:
        return None
    sid = sid.strip()
    if telemetry and "-" in sid:
        prefix = sid.split("-", 1)[0]
        if prefix in ("claude", "chatgpt"):
            found = telemetry.get_provider_session(sid, prefix)
            if found:
                return found
    if sessions is None:
        sessions = get_dashboard_sessions(provider, active_only=False)
    for s in sessions:
        if s["sid_full"] == sid or s["sid"] == sid[:8]:
            return s
        if len(sid) >= 8 and s["sid_full"].startswith(sid):
            return s
    return None


# ---------------------------------------------------------------------------
# Refocus & duration
# ---------------------------------------------------------------------------

def get_session_refocus(sid_short):
    content = intel.get_insights_content()
    if not content:
        return None
    entries = [e.strip() for e in content.split("## ") if e.strip()]
    match = None
    for e in entries:
        if sid_short in e:
            match = e
    if not match:
        return None

    def extract(label, text):
        m = re.search(r'\*{0,2}' + label + r':\*{0,2}[ \t]*(.+)', text)
        return m.group(1).strip() if m else ""

    def extract_list(label, text):
        m = re.search(r'\*{0,2}' + label + r'[^*\n]*\*{0,2}:?[ \t]*\n((?:[ \t]*(?:\d+\.|-) .+\n?)+)', text)
        if not m:
            return []
        return [re.sub(r'^(?:\d+\.|-)[ \t]*', '', l).strip() for l in m.group(1).strip().splitlines() if l.strip()]

    return {
        "heading": match.split("\n")[0],
        "goal": extract("Original Goal", match),
        "done": extract_list("Done", match),
        "holes": extract_list("Rabbit Holes", match),
        "next": extract_list("What Actually Matters Next", match),
        "rec": extract("Recommendation", match),
    }


def refocus_for_session(session):
    if not session:
        return None
    # Defensive: callers (intel.estimate_time_on_topics) may pass a sid string
    if isinstance(session, str):
        return get_session_refocus(session)
    if is_ai_session(session) and telemetry:
        return telemetry.ai_refocus_from_session(session)
    return get_session_refocus(session["sid"])


def get_all_today_refocus():
    content = intel.get_insights_content()
    if not content:
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    entries = [e.strip() for e in content.split("## ") if e.strip()]

    def extract(label, text):
        m = re.search(r'\*{0,2}' + label + r':\*{0,2}[ \t]*(.+)', text)
        return m.group(1).strip() if m else ""

    def extract_list(label, text):
        m = re.search(r'\*{0,2}' + label + r'[^*\n]*\*{0,2}:?[ \t]*\n((?:[ \t]*(?:\d+\.|-) .+\n?)+)', text)
        if not m:
            return []
        return [re.sub(r'^(?:\d+\.|-)[ \t]*', '', l).strip() for l in m.group(1).strip().splitlines() if l.strip()]

    results = []
    for e in entries:
        if today in e or len(results) == 0:
            results.append({
                "heading": e.split("\n")[0],
                "goal": extract("Original Goal", e),
                "done": extract_list("Done", e),
                "holes": extract_list("Rabbit Holes", e),
                "next": extract_list("What Actually Matters Next", e),
                "rec": extract("Recommendation", e),
            })
    return results


def _parse_duration_seconds(sid_full):
    jsonl = os.path.join(SESSIONS_DIR, f"{sid_full}.jsonl")
    if not os.path.exists(jsonl):
        return None, None, 0
    timestamps = []
    try:
        with open(jsonl) as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    ts = entry.get("data", {}).get("meta", {}).get("timestamp")
                    if ts:
                        timestamps.append(ts)
                except Exception:
                    pass
    except Exception:
        return None, None, 0
    if len(timestamps) < 2:
        return None, None, 0
    start, end = min(timestamps), max(timestamps)
    return start, end, int(end - start)


def _fmt_duration(delta):
    if delta <= 0:
        return None
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m"
    h, m = divmod(delta // 60, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def get_session_duration(sid_full):
    start, end, delta = _parse_duration_seconds(sid_full)
    return start, end, _fmt_duration(delta)


def get_duration_seconds(sid_full):
    if sid_full not in _dur_cache:
        _, _, delta = _parse_duration_seconds(sid_full)
        _dur_cache[sid_full] = delta
    return _dur_cache[sid_full]


# ---------------------------------------------------------------------------
# Watcher, focus scores, telemetry
# ---------------------------------------------------------------------------

def get_watcher_on():
    now = time.time()
    if _watcher_cache["value"] is not None and now - _watcher_cache["ts"] < WATCHER_TTL:
        return _watcher_cache["value"]
    result = os.popen("launchctl list 2>/dev/null | grep -c coortx-session-watcher").read().strip()
    val = result == "1"
    _watcher_cache.update({"value": val, "ts": now})
    return val


def get_all_focus_scores():
    global _focus_scores_cache
    now = time.time()
    if _focus_scores_cache["data"] is not None and now - _focus_scores_cache["ts"] < _FOCUS_SCORES_TTL:
        return _focus_scores_cache["data"]
    content = intel.get_insights_content()
    if not content:
        _focus_scores_cache.update({"data": {}, "ts": now})
        return {}
    entries = [e.strip() for e in content.split("## ") if e.strip()]
    scores = {}

    def extract_list(label, text):
        m = re.search(r'\*{0,2}' + label + r'[^*\n]*\*{0,2}:?[ \t]*\n((?:[ \t]*(?:\d+\.|-) .+\n?)+)', text)
        if not m:
            return []
        return [l.strip() for l in m.group(1).strip().splitlines() if l.strip()]

    for e in entries:
        sid_m = re.search(r'Session ID.*?`([a-f0-9-]{8,})`', e)
        if not sid_m:
            continue
        sid_short = sid_m.group(1)[:8]
        done = extract_list("Done", e)
        holes = extract_list("Rabbit Holes", e)
        if not done and not holes:
            continue
        if len(done) >= 3 and len(holes) <= 2:
            scores[sid_short] = "focused"
        elif len(holes) > len(done):
            scores[sid_short] = "spiraling"
        else:
            scores[sid_short] = "mixed"
    _focus_scores_cache.update({"data": scores, "ts": now})
    return scores


def _telemetry_stats():
    if not telemetry:
        return None, {"segment_watcher": False, "ambient_capture": False}
    try:
        return telemetry.build_day_stats(), telemetry.telemetry_status()
    except Exception:
        return None, telemetry.telemetry_status()


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def escape_html(text):
    return (text
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;'))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def _popen_detached(args):
    subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def _saveall_script():
    sessions_dir = SESSIONS_DIR.replace("'", "\\'")
    brain_dir = BRAIN_DIR.replace("'", "\\'")
    summary_script = SUMMARY_SCRIPT.replace("'", "\\'")
    upsert_script = os.path.join(DATA_DIR, "upsert-session-log.py").replace("'", "\\'")
    export_dir = os.path.expanduser("~/Documents/ai-sessions").replace("'", "\\'")
    return f"""
import os, glob, subprocess, time, re, shutil
from datetime import datetime

SESSIONS_DIR = '{sessions_dir}'
BRAIN_DIR = '{brain_dir}'
SUMMARY_SCRIPT = '{summary_script}'
UPSERT_SCRIPT = '{upsert_script}'
EXPORT_DIR = '{export_dir}'

today = datetime.now().strftime('%Y-%m-%d')
daily_log = os.path.join(BRAIN_DIR, f'{{today}}.md')
os.makedirs(EXPORT_DIR, exist_ok=True)
os.makedirs(BRAIN_DIR, exist_ok=True)

if not os.path.exists(daily_log):
    with open(daily_log, 'w') as f:
        f.write(f'---\\ntitle: \"Sessions — {{today}}\"\\ndate: {{today}}\\n---\\n\\n# Sessions — {{today}}\\n')

locks = glob.glob(os.path.join(SESSIONS_DIR, '*.lock'))
for lock in locks:
    sid = os.path.basename(lock).replace('.lock', '')
    jsonl = os.path.join(SESSIONS_DIR, f'{{sid}}.jsonl')
    if not os.path.exists(jsonl):
        continue
    file_date = datetime.fromtimestamp(os.path.getmtime(jsonl)).strftime('%Y-%m-%d')
    if file_date != today:
        continue
    msgs = str(sum(1 for _ in open(jsonl)))
    try:
        r = subprocess.run(['python3', SUMMARY_SCRIPT, jsonl], capture_output=True, text=True, timeout=8)
        title = r.stdout.strip() or 'untitled'
    except Exception:
        title = 'untitled'
    words = title.split()
    project = words[1] if len(words) > 1 else (words[0] if words else 'misc')
    shutil.copy2(jsonl, os.path.join(EXPORT_DIR, f'{{sid}}-transcript.jsonl'))
    subprocess.run(['python3', UPSERT_SCRIPT, daily_log, sid, title, project, msgs],
                   capture_output=True)

try:
    subprocess.run(['git', '-C', BRAIN_DIR, 'add', '-A'], capture_output=True)
    subprocess.run(['git', '-C', BRAIN_DIR, 'commit', '-m', f'log: saveall {{today}}', '--quiet'],
                   capture_output=True)
except Exception:
    pass
"""


def run_action_and_redirect(action, param=None, extra_qs=None):
    """Dispatch dashboard actions — returns HTML with meta-refresh redirect."""
    import search_index as search_idx

    redirect = "/"

    if action == "saveall":
        _popen_detached(["python3", "-c", _saveall_script()])
        redirect = "/?saved=1"
    elif action == "refocus-id" and param:
        sid = param
        session = find_session_by_sid(sid)
        if session:
            sid = session["sid_full"]
        jsonl = (session.get("jsonl_path") if session else None) or os.path.join(SESSIONS_DIR, f"{sid}.jsonl")
        if os.path.exists(jsonl):
            subprocess.run(
                ["python3", os.path.join(DATA_DIR, "refocus-log.py"), jsonl, sid],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120
            )
        redirect = f"/thread?sid={sid}"
    elif action == "resume-id" and param:
        sid = param
        session = find_session_by_sid(sid)
        title = (session.get("title", "") if session else "")[:40] or "coortx session"
        if session:
            sid = session["sid_full"]

        # Bug 4 fix: check if session is already alive before opening a new terminal
        _alive = False
        lock_path = os.path.join(SESSIONS_DIR, f"{sid}.lock")
        if os.path.exists(lock_path):
            try:
                with open(lock_path) as _lf:
                    _lock_data = json.load(_lf)
                _pid = _lock_data.get("pid")
                if _pid:
                    os.kill(_pid, 0)  # check if process exists
                    _alive = True
            except (ProcessLookupError, json.JSONDecodeError, FileNotFoundError, KeyError):
                _alive = False
            except (PermissionError, OSError):
                _alive = True  # PermissionError means PID exists

        if _alive:
            # Session is alive — try to focus its existing window via yabai
            _focused = False
            try:
                _yabai = "/opt/homebrew/bin/yabai"
                _raw = subprocess.check_output(
                    [_yabai, "-m", "query", "--windows"],
                    timeout=3, stderr=subprocess.DEVNULL,
                )
                _windows = json.loads(_raw)
                _target = f"[{sid[:8]}]"
                for _w in _windows:
                    if _w.get("app") == "Terminal" and _target in (_w.get("title") or ""):
                        subprocess.run([_yabai, "-m", "space", "--focus", str(_w["space"])],
                                       timeout=3, capture_output=True)
                        subprocess.run([_yabai, "-m", "window", "--focus", str(_w["id"])],
                                       timeout=3, capture_output=True)
                        _focused = True
                        break
            except Exception:
                pass
            redirect = (extra_qs or {}).get("back", [f"/session/{sid}?mode=focus"])[0]
        else:
            # Session is dead — normal behavior: open new terminal
            # Use a temp shell script to avoid AppleScript escaping hell
            import tempfile
            _resume_script = os.path.join(tempfile.gettempdir(), f"coortx-resume-{sid[:8]}.sh")
            with open(_resume_script, "w") as _sf:
                _sf.write(f'#!/bin/bash\ncoortx-cli chat --resume-id {sid}\n')
            os.chmod(_resume_script, 0o755)
            _popen_detached([
                "osascript", "-e",
                f'tell application "Terminal" to do script "{_resume_script}"'
            ])
            redirect = f"/detail?sid={sid}"
    elif action == "save-intention":
        text = (extra_qs or {}).get("text", [""])[0]
        memory_store.save_daily_intention(text)
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "pin-id" and param:
        intel.pin_session(param)
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "unpin-id":
        intel.unpin_session()
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "park-id" and param:
        reason = (extra_qs or {}).get("reason", [""])[0]
        sid = param
        session = find_session_by_sid(sid)
        if session:
            sid = session["sid_full"]
        intel.park_session(sid, reason=reason)
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "unpark-id" and param:
        intel.unpark_session(param)
        redirect = f"/detail?sid={param}"
    elif action == "save-search":
        q = (extra_qs or {}).get("text", [""])[0].strip()
        if q:
            search_idx.save_search_query(q)
        redirect = f"/search?q={quote(q)}&mode=semantic" if q else "/search"
    elif action == "dismiss-nudge":
        prefs = intel.load_nd_prefs()
        prefs["nudge_dismissed_date"] = datetime.now().strftime("%Y-%m-%d")
        intel.save_nd_prefs(prefs)
        redirect = "/"
    elif action == "save-nd-prefs":
        prefs = intel.load_nd_prefs()
        for key in (
            "notify_idle", "notify_refocus_done", "auto_refresh_pages", "soft_labels",
            "calm_mode", "reading_focus", "comfortable_text", "auto_calm_on_scatter",
            "wip_cap_enabled", "hide_scatter_on_today",
        ):
            if key in (extra_qs or {}):
                prefs[key] = (extra_qs[key][0] == "1")
        if "wip_cap" in (extra_qs or {}):
            try:
                prefs["wip_cap"] = max(2, min(8, int(extra_qs["wip_cap"][0])))
            except ValueError:
                pass
        intel.save_nd_prefs(prefs)
        redirect = (extra_qs or {}).get("back", ["/prefs"])[0] or "/prefs"
    elif action == "watcher-start":
        subprocess.run(["launchctl", "start", "com.coortx.session-watcher"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _watcher_cache.update({"value": None, "ts": 0.0})
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "watcher-stop":
        subprocess.run(["launchctl", "stop", "com.coortx.session-watcher"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _watcher_cache.update({"value": None, "ts": 0.0})
        redirect = (extra_qs or {}).get("back", ["/"])[0] or "/"
    elif action == "assign-category" and param:
        category = (extra_qs or {}).get("cat", [""])[0].strip()
        if category:
            import session_db
            session_db.assign_session_category(param, category)
        redirect = "/organize"
    elif action == "star-session" and param:
        import session_db
        session_db.star_session(param)
        redirect = (extra_qs or {}).get("back", ["/organize"])[0]
    elif action == "star-item":
        import session_db
        text = (extra_qs or {}).get("text", [""])[0]
        itype = (extra_qs or {}).get("type", ["next"])[0]
        stitle = (extra_qs or {}).get("session", [""])[0]
        if text:
            session_db.star_item(text, itype, stitle)
        redirect = (extra_qs or {}).get("back", ["/shipped"])[0]
    elif action == "resolve-item" and param:
        import session_db
        session_db.resolve_starred_item(int(param))
        redirect = (extra_qs or {}).get("back", ["/shipped"])[0]
    elif action == "unstar-session" and param:
        import session_db
        session_db.unstar_session(param)
        redirect = (extra_qs or {}).get("back", ["/organize"])[0]
    elif action == "auto-categorize":
        import auto_categorize
        auto_categorize.run(apply=True)
        redirect = "/organize"
    elif action == "add-category":
        name = (extra_qs or {}).get("name", [""])[0].strip()
        if name:
            import session_db
            session_db.add_category(name)
        redirect = "/organize"
    elif action == "close-session" and param:
        sid = param
        session = find_session_by_sid(sid)
        if session:
            sid = session["sid_full"]
        # Save to daily log
        jsonl = os.path.join(SESSIONS_DIR, f"{sid}.jsonl")
        if os.path.exists(jsonl):
            _popen_detached(["python3", os.path.join(DATA_DIR, "upsert-session-log.py"),
                             os.path.join(BRAIN_DIR, f"{time.strftime('%Y-%m-%d')}.md"),
                             sid, get_title(jsonl), "misc",
                             str(sum(1 for _ in open(jsonl)))])
        # Remove lock file (marks as closed)
        lock = os.path.join(SESSIONS_DIR, f"{sid}.lock")
        try:
            os.remove(lock)
        except Exception:
            pass
        # Capture to session DB
        try:
            import session_db
            transcript = parse_transcript(jsonl)
            if transcript:
                session_db.capture_session(
                    {"sid_full": sid, "title": get_title(jsonl), "provider": "coortx",
                     "active": False, "age_seconds": 0, "msgs": len(transcript)},
                    transcript, refocus=get_session_refocus(sid[:8])
                )
        except Exception:
            pass
        _sessions_cache.update({"data": None, "ts": 0.0})
        _all_sessions_cache.update({"data": None, "ts": 0.0})
        redirect = "/threads"
    elif action == "cleanup":
        cutoff = time.time() - 86400
        for lock in glob.glob(os.path.join(SESSIONS_DIR, "*.lock")):
            if os.path.getmtime(lock) < cutoff:
                try:
                    os.remove(lock)
                except Exception:
                    pass
        _sessions_cache.update({"data": None, "ts": 0.0})
        _all_sessions_cache.update({"data": None, "ts": 0.0})
        redirect = "/"
    elif action == "saveall-then-logoff":
        _popen_detached(["python3", "-c", _saveall_script()])
        time.sleep(2)
        redirect = "/action/logoff"
    elif action == "task-add":
        task_text = (extra_qs or {}).get("text", [""])[0].strip()
        task_proj = (extra_qs or {}).get("project", ["misc"])[0].strip()
        task_assignee = (extra_qs or {}).get("assignee", [""])[0].strip()
        if task_text:
            cmd = ["python3", os.path.join(DATA_DIR, "tasks.py"), "add", task_text, task_proj]
            if task_assignee:
                cmd.append(task_assignee)
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        redirect = "/board"
    elif action == "task-done" and param:
        subprocess.run(["python3", os.path.join(DATA_DIR, "tasks.py"), "done", param],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        redirect = "/board"
    elif action == "task-snooze" and param:
        subprocess.run(["python3", os.path.join(DATA_DIR, "tasks.py"), "snooze", param],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        redirect = "/board"
    elif action == "task-open" and param:
        subprocess.run(["python3", os.path.join(DATA_DIR, "tasks.py"), "open", param],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        redirect = "/board"
    elif action == "refocus-all":
        sessions = get_all_sessions()
        content = intel.get_insights_content()
        sids_done = set()
        if content:
            for _m in re.finditer(r'Session ID.*?([a-f0-9-]{8,})', content):
                sids_done.add(_m.group(1)[:8])
        pending = [s for s in sessions if s["sid"] not in sids_done and s["msgs"] >= 10]
        count = len(pending)

        def _run_all():
            status_path = os.path.join(BRAIN_DIR, "refocus-all.status")
            for i, s in enumerate(pending, 1):
                jsonl = s.get("jsonl_path") or os.path.join(SESSIONS_DIR, f"{s['sid_full']}.jsonl")
                try:
                    with open(status_path, "w") as _sf:
                        _sf.write(f"{i}/{count}")
                    subprocess.run(
                        ["python3", os.path.join(DATA_DIR, "refocus-log.py"), jsonl, s["sid_full"]],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120
                    )
                except Exception:
                    pass
            try:
                subprocess.run(["python3", os.path.join(DATA_DIR, "tasks.py"), "scan"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            except Exception:
                pass
            try:
                os.remove(status_path)
            except Exception:
                pass

        if pending:
            t = threading.Thread(target=_run_all, daemon=True)
            t.start()
            redirect = f"/refocus-status?count={count}"
        else:
            redirect = "/detail?ran=1"

        if pending:
            return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="3;url={redirect}">
<style>body{{background:var(--surface-solid);color:var(--muted);font-family:monospace;display:flex;align-items:center;justify-content:center;height:100vh;flex-direction:column;gap:10px;font-size:14px;}}</style>
</head><body>
<div style="font-size:20px;">&#128256;</div>
<div style="color:var(--text);">Running refocus on {count} session{"s" if count != 1 else ""} in the background&hellip;</div>
<div style="font-size:11px;opacity:0.5;">Takes ~{count}&ndash;{count*2} min.</div>
</body></html>"""

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="2;url={redirect}">
<style>body{{background:var(--surface-solid);color:var(--muted);font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;font-size:14px;}}</style>
</head><body>Running... redirecting.</body></html>"""


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------

def parse_transcript(jsonl_path, include_tools=False):
    """Parse a JSONL session file into a list of {role, text} dicts. Handles Coortx + Claude Code."""
    messages = []
    if not os.path.exists(jsonl_path):
        return messages
    with open(jsonl_path) as f:
        for line in f:
            try:
                entry = json.loads(line)
                # Coortx format
                kind = entry.get('kind', '')
                if kind in ('Prompt', 'AssistantMessage'):
                    text_parts = []
                    tool_parts = []
                    for c in entry.get('data', {}).get('content', []):
                        if c.get('kind') == 'text':
                            text_parts.append(c.get('data', ''))
                        elif c.get('kind') == 'toolUse' and include_tools:
                            tool_data = c.get('data', {})
                            name = tool_data.get('name', 'tool')
                            purpose = tool_data.get('input', {}).get('__tool_use_purpose', '')
                            cmd = tool_data.get('input', {}).get('command', '')
                            path = tool_data.get('input', {}).get('path', '')
                            desc = purpose or cmd or path or name
                            tool_parts.append(f"🔧 {name}: {desc[:120]}")
                    text = ''.join(text_parts).strip()
                    ts = entry.get('data', {}).get('meta', {}).get('timestamp')
                    if text:
                        messages.append({'role': 'user' if kind == 'Prompt' else 'assistant', 'text': text, 'ts': ts})
                    for tp in tool_parts:
                        messages.append({'role': 'tool', 'text': tp})
                    continue
                if kind == 'ToolResults' and include_tools:
                    for c in entry.get('data', {}).get('content', []):
                        if c.get('kind') == 'toolResult':
                            result_text = c.get('data', {}).get('content', '')
                            if isinstance(result_text, str) and len(result_text.strip()) > 0:
                                messages.append({'role': 'tool-result', 'text': result_text[:500]})
                    continue
                # Claude Code format
                etype = entry.get('type', '')
                if etype == 'user':
                    # Skip meta entries (system injections)
                    if entry.get('isMeta'):
                        continue
                    content = entry.get('message', {}).get('content', '')
                    if isinstance(content, str):
                        text = content.strip()
                        # Filter system noise tags (not real user input)
                        if text.startswith(('<local-command-caveat>', '<command-name>',
                                           '<local-command-stdout>', '<system-reminder>')):
                            continue
                    elif isinstance(content, list):
                        # Check for tool_result blocks (these are tool responses, not user msgs)
                        tool_results = [b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result']
                        text_blocks = [b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text']
                        text = ' '.join(text_blocks).strip()
                        # If only tool_results (no text), handle as tool responses
                        if tool_results and not text:
                            if include_tools:
                                for tr in tool_results:
                                    tr_content = tr.get('content', '')
                                    if isinstance(tr_content, list):
                                        tr_text = ' '.join(x.get('text', '') for x in tr_content if isinstance(x, dict))
                                    elif isinstance(tr_content, str):
                                        tr_text = tr_content
                                    else:
                                        tr_text = ''
                                    if tr_text.strip():
                                        messages.append({'role': 'tool-result', 'text': tr_text.strip()[:500]})
                            continue
                    else:
                        text = ''
                    if text:
                        # Filter noise that leaked through (ANSI codes, command tags)
                        if text.startswith(('<local-command-caveat>', '<command-name>',
                                           '<local-command-stdout>', '<system-reminder>')):
                            continue
                        messages.append({'role': 'user', 'text': text})
                elif etype == 'assistant':
                    content_blocks = entry.get('message', {}).get('content') or []
                    text_parts = []
                    tool_parts = []
                    for block in content_blocks:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get('type')
                        if btype == 'text':
                            t = block.get('text', '').strip()
                            if t:
                                text_parts.append(t)
                        elif btype == 'tool_use' and include_tools:
                            name = block.get('name', 'tool')
                            inp = block.get('input', {})
                            purpose = inp.get('__tool_use_purpose', '') if isinstance(inp, dict) else ''
                            cmd = inp.get('command', '') if isinstance(inp, dict) else ''
                            fpath = inp.get('path', '') if isinstance(inp, dict) else ''
                            desc = purpose or cmd or fpath or name
                            tool_parts.append(f"\U0001f527 {name}: {desc[:120]}")
                    if text_parts:
                        messages.append({'role': 'assistant', 'text': '\n\n'.join(text_parts)})
                    for tp in tool_parts:
                        messages.append({'role': 'tool', 'text': tp})
            except Exception:
                pass
    return messages


def render_message_text(text):
    """Convert plain text with markdown-ish formatting into safe HTML."""
    escaped = escape_html(text)
    escaped = re.sub(r'```([^`]*?)```', lambda m: f'<pre><code>{m.group(1).strip()}</code></pre>', escaped, flags=re.DOTALL)
    escaped = re.sub(r'`([^`]+)`', r'<code>\1</code>', escaped)
    escaped = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', escaped)
    escaped = escaped.replace('\n', '<br>')
    return escaped


# ---------------------------------------------------------------------------
# Task board loading
# ---------------------------------------------------------------------------

_TASK_PATTERN_RE = re.compile(
    r'^- \[(?P<status>[ x~])\] (?P<text>[^|]+?)(?:\s*\|\s*(?P<meta>.+))?$'
)


def load_tasks_for_dashboard():
    tasks_file = os.path.join(BRAIN_DIR, "tasks.md")
    if not os.path.exists(tasks_file):
        return []
    tasks = []
    with open(tasks_file) as f:
        for line in f:
            line = line.rstrip('\n')
            m = _TASK_PATTERN_RE.match(line)
            if not m:
                continue
            status_char = m.group('status')
            status = {'x': 'done', '~': 'snoozed', ' ': 'open'}[status_char]
            text = m.group('text').strip()
            meta_str = m.group('meta') or ''
            meta = {}
            for part in meta_str.split('|'):
                part = part.strip()
                if ':' in part:
                    k, _, v = part.partition(':')
                    meta[k.strip()] = v.strip()
            tasks.append({
                'status': status, 'text': text,
                'project': meta.get('project', 'misc'),
                'added': meta.get('added', ''),
                'done': meta.get('done', ''),
                'sid': meta.get('sid', ''),
                'source': meta.get('source', 'manual'),
                'assignee': meta.get('assignee', ''),
            })
    return tasks


_TASKS_CLI = os.path.join(DATA_DIR, "tasks.py")


def add_task(task):
    """Add a task via the tasks.py CLI — the same tested write path the classic
    dashboard's /action/task-add uses (tasks.md + git commit live in tasks.py).

    Accepts the dict shape the v2 handlers already pass ({"text": …, "project": …});
    only text/project/assignee reach the CLI (added/source are stamped by cmd_add).
    """
    if isinstance(task, dict):
        text = (task.get("text") or "").strip()
        project = (task.get("project") or "misc").strip() or "misc"
        assignee = (task.get("assignee") or "").strip()
    else:
        text, project, assignee = str(task).strip(), "misc", ""
    if not text:
        return
    cmd = ["python3", _TASKS_CLI, "add", text, project]
    if assignee:
        cmd.append(assignee)
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def update_task_status(n, status):
    """Change task N's status via the tasks.py CLI (classic dashboard's write path).

    N is 1-based in tasks.py display order: open tasks then snoozed, file order
    ("open"/reopen additionally counts done tasks after those).
    """
    cli_cmd = {"done": "done", "snoozed": "snooze", "open": "open"}.get(status)
    if not cli_cmd:
        return
    subprocess.run(["python3", _TASKS_CLI, cli_cmd, str(int(n))],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


# ---------------------------------------------------------------------------
# Patterns data
# ---------------------------------------------------------------------------

def get_rabbit_holes():
    content = intel.get_insights_content()
    if not content:
        return []
    holes = re.findall(r'Rabbit Holes.*?\n((?:- .+\n?)+)', content)
    all_holes = []
    for block in holes:
        for line in block.strip().split('\n'):
            if line.startswith('- '):
                all_holes.append(line[2:])
    from collections import Counter
    counts = Counter(all_holes).most_common(8)
    return [{"hole": h, "count": c} for h, c in counts]


def get_daily_session_counts():
    counts = {}
    if not os.path.exists(BRAIN_DIR):
        return counts
    for f in os.listdir(BRAIN_DIR):
        if re.match(r'^\d{4}-\d{2}-\d{2}\.md$', f):
            date = f.replace('.md', '')
            with open(os.path.join(BRAIN_DIR, f)) as fh:
                content = fh.read()
            counts[date] = content.count("## ")
    return counts


def get_all_rabbit_holes_by_date():
    content = intel.get_insights_content()
    if not content:
        return {}
    by_date = {}
    entries = [e.strip() for e in content.split("## ") if e.strip()]
    date_pattern = re.compile(r'\b(\d{4}-\d{2}-\d{2})\b')
    for e in entries:
        dm = date_pattern.search(e)
        date = dm.group(1) if dm else ""
        holes_m = re.search(r'Rabbit Holes.*?\n((?:- .+\n?)+)', e)
        if holes_m:
            holes = [re.sub(r'^- ', '', l).strip() for l in holes_m.group(1).strip().splitlines() if l.strip()]
            by_date.setdefault(date, []).extend(holes)
    return by_date
