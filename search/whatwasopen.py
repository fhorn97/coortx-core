#!/usr/bin/env python3
"""
Coortx Core — "What was open with this?" co-occurrence query.

Given an anchor object (session sid / capture id / url / unix timestamp),
resolve its timestamp window and sweep the DB for everything co-present in
that window: screen captures, sessions, research sessions, brain dumps,
shell blocks, notes.

Exposes:
  API["/api/whatwasopen"]   (params: kind, id) → JSON neighborhood
  CSS                       WhatWasOpen button + panel component styles
  JS                        WhatWasOpen panel behaviour (vanilla)

Storage access: uses a read-only connection to the main Coortx database.
"""

import json
import os
import sqlite3
import time
import datetime

# ---------------------------------------------------------------------------
# Path configuration — all paths derived from a single env-var-controlled root
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

DB_PATH = os.path.join(DATA_DIR, 'coortx.db')

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
WINDOW_SEC   = 30 * 60   # ±30 min sweep around anchor
CACHE_TTL    = 60        # seconds to cache per-key
MAX_CAPTURES = 40        # max screen_captures returned
MAX_SESSIONS = 20        # max AI sessions returned
MAX_SHELL    = 20        # max shell history rows returned

# ---------------------------------------------------------------------------
# In-memory cache  { cache_key: (payload_dict, cached_at_float) }
# ---------------------------------------------------------------------------
_cache: dict = {}


def _get_conn():
    """Return an open read-only DB connection."""
    path = DB_PATH
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return c


def _fmt_ts(ts):
    """Unix float → human-readable local datetime string."""
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)


# ---------------------------------------------------------------------------
# HTML utility helpers
# ---------------------------------------------------------------------------

def _esc(text):
    """HTML-escape a string."""
    return (str(text or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


# ---------------------------------------------------------------------------
# Anchor resolution — turn (kind, id) into a timestamp + label
# ---------------------------------------------------------------------------

def _resolve_anchor(kind: str, obj_id: str):
    """
    Resolve an anchor to {'ts': float, 'label': str, 'kind': str, 'id': str}.
    Returns None if unresolvable.

    Supported kinds:
      session   — sessions.sid
      capture   — screen_captures.id (int)
      url       — screen_captures.url (first match)
      timestamp — raw unix float/int
    """
    try:
        conn = _get_conn()
        if kind == "session":
            row = conn.execute(
                "SELECT sid, title, first_seen, last_active FROM sessions WHERE sid = ?",
                (obj_id,)
            ).fetchone()
            if not row:
                return None
            # Use midpoint of session as anchor; fall back to first_seen
            first = float(row["first_seen"] or 0)
            last  = float(row["last_active"] or first)
            ts    = (first + last) / 2.0 if last > first else first
            label = row["title"] or row["sid"]
            return {"ts": ts, "label": label, "kind": kind, "id": obj_id,
                    "first_seen": first, "last_active": last}

        if kind == "capture":
            try:
                cap_id = int(obj_id)
            except (ValueError, TypeError):
                return None
            row = conn.execute(
                "SELECT id, timestamp, app, window_title FROM screen_captures WHERE id = ?",
                (cap_id,)
            ).fetchone()
            if not row:
                return None
            label = row["app"] or "Screen capture"
            if row["window_title"]:
                label = f"{row['app']} — {row['window_title']}"
            return {"ts": float(row["timestamp"]), "label": label,
                    "kind": kind, "id": obj_id}

        if kind == "url":
            row = conn.execute(
                "SELECT id, timestamp, app, url FROM screen_captures "
                "WHERE url = ? ORDER BY timestamp DESC LIMIT 1",
                (obj_id,)
            ).fetchone()
            if not row:
                # Try domain prefix match
                row = conn.execute(
                    "SELECT id, timestamp, app, url FROM screen_captures "
                    "WHERE url LIKE ? ORDER BY timestamp DESC LIMIT 1",
                    (f"%{obj_id}%",)
                ).fetchone()
            if not row:
                return None
            return {"ts": float(row["timestamp"]), "label": row["url"] or obj_id,
                    "kind": kind, "id": obj_id}

        if kind == "timestamp":
            try:
                ts = float(obj_id)
            except (ValueError, TypeError):
                return None
            return {"ts": ts, "label": _fmt_ts(ts), "kind": kind, "id": obj_id}

    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Co-occurrence sweep
# ---------------------------------------------------------------------------

def _sweep(ts: float, window_sec: int = WINDOW_SEC):
    """
    Sweep all tables for records within [ts - window_sec, ts + window_sec].
    Returns a dict of typed lists (all plain dicts).
    """
    t0 = ts - window_sec
    t1 = ts + window_sec
    conn = _get_conn()
    result = {
        "captures":          [],
        "sessions":          [],
        "research_sessions": [],
        "brain_dumps":       [],
        "shell_blocks":      [],
        "notes":             [],
    }

    # --- screen_captures ---
    try:
        rows = conn.execute(
            """SELECT id, timestamp, app, window_title, domain, url
               FROM screen_captures
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC
               LIMIT ?""",
            (t0, t1, MAX_CAPTURES)
        ).fetchall()
        for r in rows:
            result["captures"].append({
                "id":           r["id"],
                "ts":           float(r["timestamp"]),
                "ts_fmt":       _fmt_ts(r["timestamp"]),
                "app":          r["app"] or "",
                "window_title": r["window_title"] or "",
                "domain":       r["domain"] or "",
                "url":          r["url"] or "",
            })
    except Exception:
        pass

    # --- AI sessions overlapping the window ---
    try:
        rows = conn.execute(
            """SELECT sid, title, topic, provider, first_seen, last_active, status
               FROM sessions
               WHERE first_seen <= ? AND last_active >= ?
               ORDER BY last_active DESC
               LIMIT ?""",
            (t1, t0, MAX_SESSIONS)
        ).fetchall()
        for r in rows:
            result["sessions"].append({
                "sid":        r["sid"],
                "title":      r["title"] or r["sid"],
                "topic":      r["topic"] or "",
                "provider":   r["provider"] or "coortx",
                "first_seen": float(r["first_seen"] or 0),
                "last_active":float(r["last_active"] or 0),
                "first_fmt":  _fmt_ts(r["first_seen"]),
                "last_fmt":   _fmt_ts(r["last_active"]),
                "status":     r["status"] or "",
            })
    except Exception:
        pass

    # --- research sessions overlapping the window ---
    try:
        rows = conn.execute(
            """SELECT id, title, started_at, ended_at, keywords, summary
               FROM research_sessions
               WHERE started_at <= ? AND ended_at >= ?
               ORDER BY started_at ASC
               LIMIT 10""",
            (t1, t0)
        ).fetchall()
        for r in rows:
            result["research_sessions"].append({
                "id":         r["id"],
                "title":      r["title"] or "",
                "started_at": float(r["started_at"] or 0),
                "ended_at":   float(r["ended_at"] or 0),
                "start_fmt":  _fmt_ts(r["started_at"]),
                "end_fmt":    _fmt_ts(r["ended_at"]),
                "keywords":   r["keywords"] or "",
                "summary":    (r["summary"] or "")[:200],
            })
    except Exception:
        pass

    # --- brain dumps in window ---
    try:
        rows = conn.execute(
            """SELECT id, timestamp, raw_text
               FROM brain_dumps
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC
               LIMIT 10""",
            (t0, t1)
        ).fetchall()
        for r in rows:
            first_line = next(
                (l.strip() for l in (r["raw_text"] or "").splitlines() if l.strip()),
                "(empty)"
            )
            result["brain_dumps"].append({
                "id":         r["id"],
                "ts":         float(r["timestamp"]),
                "ts_fmt":     _fmt_ts(r["timestamp"]),
                "first_line": first_line[:120],
            })
    except Exception:
        pass

    # --- shell history in window (collapse into blocks) ---
    try:
        rows = conn.execute(
            """SELECT timestamp, command, cwd
               FROM shell_history
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC
               LIMIT ?""",
            (t0, t1, MAX_SHELL)
        ).fetchall()
        blocks = []
        GAP = 5 * 60
        for r in rows:
            cmd = (r["command"] or "").strip()
            if blocks and float(r["timestamp"]) - blocks[-1]["end_ts"] <= GAP:
                b = blocks[-1]
                b["end_ts"] = float(r["timestamp"])
                b["count"] += 1
                if cmd and len(b["cmds"]) < 4:
                    b["cmds"].append(cmd)
            else:
                blocks.append({
                    "ts":     float(r["timestamp"]),
                    "end_ts": float(r["timestamp"]),
                    "count":  1,
                    "cmds":   [cmd] if cmd else [],
                    "cwd":    r["cwd"] or "",
                })
        for b in blocks:
            b["ts_fmt"]     = _fmt_ts(b["ts"])
            b["end_ts_fmt"] = _fmt_ts(b["end_ts"])
        result["shell_blocks"] = blocks
    except Exception:
        pass

    # --- field_notes / speech_captures as "notes" ---
    try:
        rows = conn.execute(
            """SELECT id, timestamp, content
               FROM field_notes
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC
               LIMIT 10""",
            (t0, t1)
        ).fetchall()
        for r in rows:
            snippet = (r["content"] or "")[:120].strip()
            result["notes"].append({
                "id":      r["id"],
                "ts":      float(r["timestamp"]),
                "ts_fmt":  _fmt_ts(r["timestamp"]),
                "snippet": snippet,
                "source":  "field_note",
            })
    except Exception:
        pass

    try:
        rows = conn.execute(
            """SELECT id, timestamp, transcript
               FROM speech_captures
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC
               LIMIT 10""",
            (t0, t1)
        ).fetchall()
        for r in rows:
            snippet = (r["transcript"] or "")[:120].strip()
            if snippet:
                result["notes"].append({
                    "id":      r["id"],
                    "ts":      float(r["timestamp"]),
                    "ts_fmt":  _fmt_ts(r["timestamp"]),
                    "snippet": snippet,
                    "source":  "speech",
                })
    except Exception:
        pass

    return result


# ---------------------------------------------------------------------------
# Neighborhood assembly
# ---------------------------------------------------------------------------

def build_neighborhood(kind: str, obj_id: str):
    """
    Full neighborhood for an anchor.  Returns a dict ready for JSON serialisation.
    Cached for CACHE_TTL seconds per (kind, id) pair.
    """
    cache_key = f"{kind}:{obj_id}"
    now = time.time()
    hit = _cache.get(cache_key)
    if hit and now - hit[1] < CACHE_TTL:
        return hit[0]

    anchor = _resolve_anchor(kind, obj_id)
    if anchor is None:
        payload = {
            "ok": False,
            "error": f"Cannot resolve anchor: kind={kind!r}, id={obj_id!r}",
            "kind": kind, "id": obj_id,
        }
        _cache[cache_key] = (payload, now)
        return payload

    sweep = _sweep(anchor["ts"], WINDOW_SEC)

    # Summary counts
    n_captures  = len(sweep["captures"])
    n_sessions  = len(sweep["sessions"])
    n_research  = len(sweep["research_sessions"])
    n_dumps     = len(sweep["brain_dumps"])
    n_shell     = sum(b["count"] for b in sweep["shell_blocks"])
    n_notes     = len(sweep["notes"])
    total       = n_captures + n_sessions + n_research + n_dumps + n_notes

    # Dominant apps from captures
    app_counts: dict = {}
    for c in sweep["captures"]:
        a = c["app"]
        if a:
            app_counts[a] = app_counts.get(a, 0) + 1
    top_apps = sorted(app_counts, key=lambda a: -app_counts[a])[:5]

    window_start = anchor["ts"] - WINDOW_SEC
    window_end   = anchor["ts"] + WINDOW_SEC

    payload = {
        "ok":           True,
        "kind":         kind,
        "id":           obj_id,
        "anchor": {
            "ts":         anchor["ts"],
            "ts_fmt":     _fmt_ts(anchor["ts"]),
            "label":      anchor.get("label", ""),
            "window_sec": WINDOW_SEC,
            "window_start_fmt": _fmt_ts(window_start),
            "window_end_fmt":   _fmt_ts(window_end),
        },
        "summary": {
            "total":       total,
            "captures":    n_captures,
            "sessions":    n_sessions,
            "research":    n_research,
            "brain_dumps": n_dumps,
            "shell_cmds":  n_shell,
            "notes":       n_notes,
            "top_apps":    top_apps,
        },
        "neighborhood": sweep,
    }

    # Trim cache if too large
    if len(_cache) > 500:
        _cache.clear()
    _cache[cache_key] = (payload, now)
    return payload


# ---------------------------------------------------------------------------
# API handler  (registered as FEATURE_API["/api/whatwasopen"])
# ---------------------------------------------------------------------------

def api_whatwasopen(handler, qs: dict) -> str:
    """
    GET /api/whatwasopen?kind=<kind>&id=<id>
    kind: session | capture | url | timestamp
    id:   the object identifier
    Returns JSON neighborhood.
    """
    kind   = (qs.get("kind", ["session"])[0] or "session").strip().lower()
    obj_id = (qs.get("id",   [""])[0] or "").strip()

    if not obj_id:
        return json.dumps({"ok": False, "error": "Missing required param: id"})

    valid_kinds = {"session", "capture", "url", "timestamp"}
    if kind not in valid_kinds:
        return json.dumps({"ok": False,
                           "error": f"Unknown kind {kind!r}. Use: {sorted(valid_kinds)}"})

    try:
        payload = build_neighborhood(kind, obj_id)
    except Exception as exc:
        payload = {"ok": False, "error": str(exc), "kind": kind, "id": obj_id}

    return json.dumps(payload, default=str)


API = {"/api/whatwasopen": api_whatwasopen}


# ---------------------------------------------------------------------------
# CSS — WhatWasOpen button + NearbyMemories panel
# ---------------------------------------------------------------------------
CSS = r"""
/* ---- WhatWasOpen button ------------------------------------------------ */
.wwo-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 10px;
  font-size: var(--text-xs);
  font-weight: 600;
  font-family: var(--font-ui, inherit);
  color: var(--memory);
  background: rgba(20, 184, 166, 0.10);
  border: 1px solid rgba(20, 184, 166, 0.28);
  border-radius: var(--radius-pill, 999px);
  cursor: pointer;
  transition: background var(--motion-fast, 120ms), border-color var(--motion-fast, 120ms);
  white-space: nowrap;
  user-select: none;
}
.wwo-btn:hover,
.wwo-btn:focus-visible {
  background: rgba(20, 184, 166, 0.18);
  border-color: rgba(20, 184, 166, 0.52);
  outline: none;
}
.wwo-btn svg { flex-shrink: 0; }

/* ---- NearbyMemories panel ----------------------------------------------- */
.wwo-overlay {
  position: fixed;
  inset: 0;
  background: rgba(3, 5, 10, 0.72);
  backdrop-filter: blur(4px);
  z-index: 900;
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 0 var(--gap, 16px) var(--gap, 16px);
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--motion-med, 220ms);
}
.wwo-overlay.wwo-open {
  opacity: 1;
  pointer-events: all;
}

.wwo-panel {
  width: 100%;
  max-width: 680px;
  max-height: 78vh;
  overflow-y: auto;
  background: var(--surface-raised, var(--surface-raised));
  border: 1px solid var(--border-strong, var(--border-strong));
  border-radius: var(--radius-xl, 28px) var(--radius-xl, 28px) var(--radius-lg, 20px) var(--radius-lg, 20px);
  box-shadow: var(--shadow-soft, 0 18px 60px rgba(0,0,0,.38)),
              0 0 80px rgba(20, 184, 166, 0.12);
  transform: translateY(32px);
  transition: transform var(--motion-med, 220ms) cubic-bezier(.22,1,.36,1);
  padding: 0 0 var(--space-5, 24px);
}
.wwo-overlay.wwo-open .wwo-panel {
  transform: translateY(0);
}

.wwo-panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--space-4, 16px) var(--space-5, 24px) var(--space-3, 12px);
  border-bottom: 1px solid var(--border, var(--border));
  position: sticky;
  top: 0;
  background: var(--surface-raised, var(--surface-raised));
  border-radius: var(--radius-xl, 28px) var(--radius-xl, 28px) 0 0;
  z-index: 1;
}
.wwo-panel-title {
  font-size: var(--text-lg, 16px);
  font-weight: 700;
  color: var(--text, var(--text));
  display: flex;
  align-items: center;
  gap: var(--space-2, 8px);
}
.wwo-panel-title .wwo-teal-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--memory, var(--memory));
  box-shadow: 0 0 8px var(--memory, var(--memory));
  flex-shrink: 0;
}
.wwo-close-btn {
  background: none;
  border: none;
  color: var(--muted, var(--muted));
  cursor: pointer;
  font-size: var(--text-xl, 20px);
  line-height: 1;
  padding: 4px;
  border-radius: var(--radius-sm, 10px);
  transition: color var(--motion-fast, 120ms);
}
.wwo-close-btn:hover { color: var(--text, var(--text)); }

.wwo-anchor-line {
  font-size: var(--text-sm, 12px);
  color: var(--muted, var(--muted));
  padding: 0 var(--space-5, 24px);
  margin-top: var(--space-2, 8px);
  margin-bottom: var(--space-3, 12px);
}
.wwo-anchor-line strong {
  color: var(--memory, var(--memory));
  font-weight: 600;
}

.wwo-actions {
  display: flex;
  gap: var(--space-2, 8px);
  padding: 0 var(--space-5, 24px) var(--space-3, 12px);
  flex-wrap: wrap;
}

.wwo-summary-chips {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1, 4px);
  padding: 0 var(--space-5, 24px) var(--space-3, 12px);
}

.wwo-section {
  padding: var(--space-2, 8px) var(--space-5, 24px) 0;
}
.wwo-section-label {
  font-size: var(--text-xs, 11px);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--faint, var(--faint));
  margin-bottom: var(--space-2, 8px);
}
.wwo-item {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2, 8px);
  padding: var(--space-2, 8px) var(--space-3, 12px);
  border-radius: var(--radius-md, 14px);
  transition: background var(--motion-fast, 120ms);
  cursor: default;
}
.wwo-item:hover {
  background: rgba(255,255,255,0.04);
}
.wwo-item-ts {
  font-size: var(--text-xs, 11px);
  font-family: var(--font-mono, monospace);
  color: var(--faint, var(--faint));
  flex-shrink: 0;
  padding-top: 2px;
  min-width: 50px;
}
.wwo-item-body {
  flex: 1;
  min-width: 0;
}
.wwo-item-title {
  font-size: var(--text-sm, 12px);
  font-weight: 600;
  color: var(--text-soft, var(--text-soft));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wwo-item-sub {
  font-size: var(--text-xs, 11px);
  color: var(--muted, var(--muted));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.wwo-empty {
  text-align: center;
  color: var(--faint, var(--faint));
  font-size: var(--text-sm, 12px);
  padding: var(--space-6, 32px) var(--space-5, 24px);
}
.wwo-loading {
  text-align: center;
  color: var(--muted, var(--muted));
  font-size: var(--text-sm, 12px);
  padding: var(--space-5, 24px);
  animation: wwo-fade-pulse 1.4s ease-in-out infinite;
}
@keyframes wwo-fade-pulse {
  0%, 100% { opacity: 1; }
  50%       { opacity: 0.45; }
}
.wwo-error {
  color: var(--danger, var(--danger));
  font-size: var(--text-sm, 12px);
  padding: var(--space-4, 16px) var(--space-5, 24px);
  background: var(--danger-soft, var(--danger-soft));
  border-radius: var(--radius-md, 14px);
  margin: var(--space-3, 12px) var(--space-5, 24px);
}
"""


# ---------------------------------------------------------------------------
# JS — WhatWasOpen panel behaviour (vanilla, no deps)
# ---------------------------------------------------------------------------
JS = r"""
<script>
(function () {
  'use strict';

  // ---- DOM scaffold (injected once) --------------------------------------
  function ensureScaffold() {
    if (document.getElementById('wwo-overlay')) return;
    const overlay = document.createElement('div');
    overlay.id = 'wwo-overlay';
    overlay.className = 'wwo-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Same cognitive neighborhood');
    overlay.innerHTML = `
      <div class="wwo-panel" id="wwo-panel">
        <div class="wwo-panel-header">
          <div class="wwo-panel-title">
            <span class="wwo-teal-dot"></span>
            Same cognitive neighborhood
          </div>
          <button class="wwo-close-btn" id="wwo-close" aria-label="Close">&times;</button>
        </div>
        <div id="wwo-body"></div>
      </div>
    `;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closePanel();
    });
    document.getElementById('wwo-close').addEventListener('click', closePanel);
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') closePanel();
    });
  }

  // ---- Open / close -------------------------------------------------------
  function openPanel() {
    ensureScaffold();
    var ol = document.getElementById('wwo-overlay');
    ol.classList.add('wwo-open');
    ol.focus();
  }
  function closePanel() {
    var ol = document.getElementById('wwo-overlay');
    if (ol) ol.classList.remove('wwo-open');
  }

  // ---- HTML helpers -------------------------------------------------------
  function esc(s) {
    return String(s || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }
  function chip(label, count, color) {
    if (!count) return '';
    return '<span class="pill" style="color:' + color + ';background:rgba(0,0,0,.2);border-color:' + color + '44;">'
      + esc(label) + ' ' + count + '</span>';
  }
  function timeLabel(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    return d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  }

  function renderSection(label, items, renderer) {
    if (!items || !items.length) return '';
    return '<div class="wwo-section">'
      + '<div class="wwo-section-label">' + esc(label) + ' &nbsp;<span class="pill" style="font-size:10px;padding:1px 6px;">' + items.length + '</span></div>'
      + items.map(renderer).join('')
      + '</div>';
  }
  function item(ts, title, sub) {
    return '<div class="wwo-item">'
      + '<div class="wwo-item-ts">' + esc(ts) + '</div>'
      + '<div class="wwo-item-body">'
      + '<div class="wwo-item-title">' + esc(title) + '</div>'
      + (sub ? '<div class="wwo-item-sub">' + esc(sub) + '</div>' : '')
      + '</div></div>';
  }

  // ---- Render payload into panel ------------------------------------------
  function renderPayload(data) {
    var body = document.getElementById('wwo-body');
    if (!body) return;

    if (!data.ok) {
      body.innerHTML = '<div class="wwo-error">Could not load neighborhood: ' + esc(data.error) + '</div>';
      return;
    }

    var a = data.anchor || {};
    var s = data.summary || {};
    var n = data.neighborhood || {};

    var html = '';

    // anchor line
    html += '<div class="wwo-anchor-line">±30 min around <strong>'
      + esc(a.label || a.ts_fmt || '') + '</strong>'
      + (a.ts_fmt ? ' &nbsp;·&nbsp; ' + esc(a.ts_fmt) : '')
      + (a.window_start_fmt ? ' &nbsp;·&nbsp; ' + esc(a.window_start_fmt) + ' → ' + esc(a.window_end_fmt) : '')
      + '</div>';

    // action buttons
    html += '<div class="wwo-actions">'
      + '<button class="btn-primary" style="font-size:12px;padding:7px 14px;" onclick="window.wwoOpenNeighborhood && window.wwoOpenNeighborhood(' + JSON.stringify(data) + ')">Open neighborhood</button>'
      + '<a class="btn-secondary" style="font-size:12px;padding:7px 14px;text-decoration:none;" href="/rewind?ts=' + esc(String(a.ts || '')) + '">Rewind around this</a>'
      + '<button class="btn-ghost" style="font-size:12px;padding:7px 14px;" onclick="window.wwoMakePacket && window.wwoMakePacket(' + JSON.stringify(data) + ')">Make packet</button>'
      + '</div>';

    // summary chips
    var chips = ''
      + chip('captures', s.captures, 'var(--memory)')
      + chip('sessions', s.sessions, 'var(--accent)')
      + chip('research', s.research, 'var(--accent-2)')
      + chip('dumps', s.brain_dumps, 'var(--warning)')
      + chip('shell', s.shell_cmds, 'var(--faint)')
      + chip('notes', s.notes, 'var(--ghost)');
    if (chips) html += '<div class="wwo-summary-chips">' + chips + '</div>';

    if (!s.total) {
      html += '<div class="wwo-empty">Nothing else found in this window.<br>The moment may have been isolated — or the capture pipeline was quiet.</div>';
      body.innerHTML = html;
      return;
    }

    // sections
    html += renderSection('Screen captures', n.captures, function(c) {
      var title = c.app + (c.window_title ? ' — ' + c.window_title : '');
      var sub = c.domain || c.url || '';
      return item(timeLabel(c.ts), title, sub);
    });

    html += renderSection('AI sessions', n.sessions, function(s) {
      var sub = (s.provider || '') + (s.topic ? ' · ' + s.topic : '') + (s.status ? ' · ' + s.status : '');
      return '<div class="wwo-item">'
        + '<div class="wwo-item-ts">' + esc(timeLabel(s.first_seen)) + '</div>'
        + '<div class="wwo-item-body">'
        + '<div class="wwo-item-title"><a href="/session/' + esc(s.sid) + '" style="color:inherit;text-decoration:none;" onclick="closePanel()">' + esc(s.title) + '</a></div>'
        + (sub ? '<div class="wwo-item-sub">' + esc(sub) + '</div>' : '')
        + '</div></div>';
    });

    html += renderSection('Research sessions', n.research_sessions, function(r) {
      return item(timeLabel(r.started_at), r.title, r.keywords || r.summary);
    });

    html += renderSection('Brain dumps', n.brain_dumps, function(d) {
      return item(timeLabel(d.ts), d.first_line, '');
    });

    html += renderSection('Terminal activity', n.shell_blocks, function(b) {
      var title = b.cmds.slice(0,2).join('  ·  ') || '(shell)';
      var sub = b.cwd ? 'in ' + b.cwd : '';
      return item(timeLabel(b.ts), title, sub);
    });

    html += renderSection('Notes & speech', n.notes, function(n) {
      return item(timeLabel(n.ts), n.snippet, n.source);
    });

    body.innerHTML = html;
  }

  // ---- Main: wire all .wwo-btn clicks -------------------------------------
  function wireButtons() {
    document.querySelectorAll('.wwo-btn[data-wwo-kind]').forEach(function(btn) {
      if (btn._wwoWired) return;
      btn._wwoWired = true;
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        var kind = btn.dataset.wwoKind;
        var id   = btn.dataset.wwoId;
        ensureScaffold();
        var body = document.getElementById('wwo-body');
        if (body) body.innerHTML = '<div class="wwo-loading">Loading neighborhood…</div>';
        openPanel();
        fetch('/api/whatwasopen?kind=' + encodeURIComponent(kind) + '&id=' + encodeURIComponent(id))
          .then(function(r) { return r.json(); })
          .then(renderPayload)
          .catch(function(err) {
            var b2 = document.getElementById('wwo-body');
            if (b2) b2.innerHTML = '<div class="wwo-error">Network error: ' + esc(String(err)) + '</div>';
          });
      });
    });
  }

  // Wire on load + after dynamic content via MutationObserver
  document.addEventListener('DOMContentLoaded', wireButtons);
  if (document.readyState !== 'loading') wireButtons();

  var _observer = new MutationObserver(function() { wireButtons(); });
  _observer.observe(document.body || document.documentElement, {childList: true, subtree: true});

  // Public helpers other modules can call
  window.wwoOpenPanel   = openPanel;
  window.wwoClosePanel  = closePanel;
  window.wwoOpenNeighborhood = function(data) {
    // Open the source: visual rewind at the anchor moment, else the primary
    // session's thread, else the rooms view.
    var ts = data && (data.anchor && data.anchor.ts) || (data && (data.center_ts || data.ts));
    if (ts) { location.href = '/rewind?ts=' + encodeURIComponent(ts); return; }
    var sid = data && (data.primary_sid || data.sid);
    if (sid) { location.href = '/trail?sid=' + encodeURIComponent(sid); return; }
    location.href = '/rescue';
  };
  window.wwoMakePacket = function(data) {
    // Placeholder: packets module can override with the seal flow
    console.log('[wwo] make packet from:', data);
  };
  // Expose a helper so other JS can open the panel programmatically:
  // wwoFetch('session', 'some-sid')
  window.wwoFetch = function(kind, id) {
    ensureScaffold();
    var body = document.getElementById('wwo-body');
    if (body) body.innerHTML = '<div class="wwo-loading">Loading neighborhood\u2026</div>';
    openPanel();
    fetch('/api/whatwasopen?kind=' + encodeURIComponent(kind) + '&id=' + encodeURIComponent(id))
      .then(function(r) { return r.json(); })
      .then(renderPayload)
      .catch(function(err) {
        var b2 = document.getElementById('wwo-body');
        if (b2) b2.innerHTML = '<div class="wwo-error">Network error: ' + esc(String(err)) + '</div>';
      });
  };
})();
</script>
"""


# ---------------------------------------------------------------------------
# Reusable button HTML helper
# Any page can call:  wwo_button_html("session", sid)
# ---------------------------------------------------------------------------

def wwo_button_html(kind: str, obj_id: str, label: str = "What was open?") -> str:
    """
    Render the WhatWasOpen trigger button for embedding next to any object.
    kind: "session" | "capture" | "url" | "timestamp"
    """
    _label = label or "What was open?"
    _e = _esc
    return (
        f'<button class="wwo-btn" data-wwo-kind="{_e(kind)}" data-wwo-id="{_e(obj_id)}" '
        f'type="button" title="Same cognitive neighborhood">'
        f'<svg width="11" height="11" viewBox="0 0 16 16" fill="none" aria-hidden="true">'
        f'<circle cx="8" cy="8" r="6.5" stroke="currentColor" stroke-width="1.6"/>'
        f'<circle cx="8" cy="8" r="2.5" fill="currentColor"/>'
        f'<line x1="8" y1="1" x2="8" y2="4.5" stroke="currentColor" stroke-width="1.4"/>'
        f'<line x1="8" y1="11.5" x2="8" y2="15" stroke="currentColor" stroke-width="1.4"/>'
        f'<line x1="1" y1="8" x2="4.5" y2="8" stroke="currentColor" stroke-width="1.4"/>'
        f'<line x1="11.5" y1="8" x2="15" y2="8" stroke="currentColor" stroke-width="1.4"/>'
        f'</svg>'
        f'{_e(_label)}</button>'
    )


# ---------------------------------------------------------------------------
# /neighborhood  page — standalone full view for a neighborhood
# ---------------------------------------------------------------------------

def build_neighborhood_page(handler, path: str, qs: dict) -> str:
    """
    GET /neighborhood?kind=<kind>&id=<id>
    Full-page NearbyMemories view for a given anchor.
    """
    kind   = (qs.get("kind", ["session"])[0] or "session").strip().lower()
    obj_id = (qs.get("id",   [""])[0] or "").strip()

    _e = _esc

    if not obj_id:
        body = "<div class='card'><p style='color:var(--muted)'>No anchor specified. Pass <code>?kind=session&amp;id=&lt;sid&gt;</code>.</p></div>"
        return body

    try:
        data = build_neighborhood(kind, obj_id)
    except Exception as exc:
        data = {"ok": False, "error": str(exc)}

    if not data.get("ok"):
        err = _e(data.get("error", "Unknown error"))
        body = f"<div class='card wwo-error' style='margin:var(--space-5);'>Could not load neighborhood: {err}</div>"
        return body

    anchor  = data.get("anchor", {})
    summary = data.get("summary", {})
    n       = data.get("neighborhood", {})

    def section(label, items, row_fn):
        if not items:
            return ""
        rows = "".join(row_fn(it) for it in items)
        return (
            f"<div style='margin-bottom:var(--space-5);'>"
            f"<div class='wwo-section-label' style='margin-bottom:var(--space-2);'>{_e(label)} "
            f"<span class='pill' style='font-size:10px;padding:1px 6px;'>{len(items)}</span></div>"
            f"{rows}</div>"
        )

    def cap_row(c):
        title = _e((c.get("app") or "") + (" — " + c["window_title"] if c.get("window_title") else ""))
        sub   = _e(c.get("domain") or c.get("url") or "")
        ts    = _e(c.get("ts_fmt") or "")
        return f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div><div class='wwo-item-body'><div class='wwo-item-title'>{title}</div>{'<div class=\"wwo-item-sub\">' + sub + '</div>' if sub else ''}</div></div>"

    def sess_row(s):
        title   = _e(s.get("title") or s.get("sid") or "")
        sub     = _e((s.get("provider") or "") + (" · " + s["topic"] if s.get("topic") else ""))
        ts      = _e(s.get("first_fmt") or "")
        sid_esc = _e(s.get("sid") or "")
        return (f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div>"
                f"<div class='wwo-item-body'><div class='wwo-item-title'><a href='/session/{sid_esc}' style='color:inherit;'>{title}</a></div>"
                f"{'<div class=\"wwo-item-sub\">' + sub + '</div>' if sub else ''}</div></div>")

    def rs_row(r):
        title = _e(r.get("title") or "")
        sub   = _e(r.get("keywords") or r.get("summary") or "")
        ts    = _e(r.get("start_fmt") or "")
        return f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div><div class='wwo-item-body'><div class='wwo-item-title'>{title}</div>{'<div class=\"wwo-item-sub\">' + sub + '</div>' if sub else ''}</div></div>"

    def dump_row(d):
        title = _e(d.get("first_line") or "(empty)")
        ts    = _e(d.get("ts_fmt") or "")
        return f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div><div class='wwo-item-body'><div class='wwo-item-title'>{title}</div></div></div>"

    def shell_row(b):
        title = _e("  ·  ".join(b.get("cmds", [])[:2]) or "(shell)")
        sub   = _e("in " + b["cwd"] if b.get("cwd") else "")
        ts    = _e(b.get("ts_fmt") or "")
        return f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div><div class='wwo-item-body'><div class='wwo-item-title'>{title}</div>{'<div class=\"wwo-item-sub\">' + sub + '</div>' if sub else ''}</div></div>"

    def note_row(note):
        title = _e(note.get("snippet") or "")
        sub   = _e(note.get("source") or "")
        ts    = _e(note.get("ts_fmt") or "")
        return f"<div class='wwo-item'><div class='wwo-item-ts'>{ts}</div><div class='wwo-item-body'><div class='wwo-item-title'>{title}</div>{'<div class=\"wwo-item-sub\">' + sub + '</div>' if sub else ''}</div></div>"

    total = summary.get("total", 0)
    anchor_label = _e(anchor.get("label") or anchor.get("ts_fmt") or "")
    window_range = _e(f"{anchor.get('window_start_fmt','')} → {anchor.get('window_end_fmt','')}")
    anchor_ts    = _e(str(anchor.get("ts", "")))

    body = f"""
<div style="max-width:720px;margin:0 auto;padding:var(--space-5) var(--gap);">
  <div class="card card-raised" style="margin-bottom:var(--space-4);">
    <div style="display:flex;align-items:center;gap:var(--space-3);margin-bottom:var(--space-3);">
      <span class="wwo-teal-dot" style="width:10px;height:10px;border-radius:50%;background:var(--memory);box-shadow:0 0 8px var(--memory);flex-shrink:0;"></span>
      <h2 style="font-size:var(--text-xl);font-weight:700;color:var(--text);margin:0;">Same cognitive neighborhood</h2>
    </div>
    <p class="wwo-anchor-line" style="margin:0 0 var(--space-3);">
      ±30 min around <strong style="color:var(--memory);">{anchor_label}</strong>
      &nbsp;·&nbsp; {window_range}
    </p>
    <div style="display:flex;gap:var(--space-2);flex-wrap:wrap;">
      <a class="btn-secondary" href="/rewind?ts={anchor_ts}" style="font-size:12px;padding:7px 14px;text-decoration:none;">Rewind around this</a>
    </div>
  </div>

  {'<div class="wwo-empty card">Nothing found in this 60-minute window.</div>' if not total else ''}

  {section('Screen captures', n.get('captures', []), cap_row)}
  {section('AI sessions', n.get('sessions', []), sess_row)}
  {section('Research sessions', n.get('research_sessions', []), rs_row)}
  {section('Brain dumps', n.get('brain_dumps', []), dump_row)}
  {section('Terminal activity', n.get('shell_blocks', []), shell_row)}
  {section('Notes & speech', n.get('notes', []), note_row)}
</div>
"""
    return body


ROUTES = {"/neighborhood": build_neighborhood_page}
