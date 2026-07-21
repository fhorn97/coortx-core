"""rewind_clips.py — Segment screen captures into desktop-based clips.

A 'clip' is a consecutive run of captures on the same desktop.
Used by the desktop-lane rewind UI.
"""
import os, time, sqlite3, json
from collections import defaultdict, Counter
from datetime import datetime, timedelta

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

_DB_PATH = os.path.join(DATA_DIR, 'coortx.db')


def _open_ro():
    conn = sqlite3.connect(f"file:{_DB_PATH}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    return conn


def get_clips(date_str=None, hours_back=None, min_gap=120):
    """Get clips grouped by desktop for a time range.

    A new clip starts when:
    - Desktop changes, OR
    - Gap between captures > min_gap seconds (context switch)

    Returns: {
        desktop_num: [
            {
                'desktop': int,
                'start_ts': float,
                'end_ts': float,
                'duration_min': float,
                'frame_count': int,
                'dominant_app': str,
                'apps': [str, ...],
                'thumbnail': str,
            }, ...
        ], ...
    }
    """
    conn = _open_ro()

    # Determine time range
    if date_str:
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            start_ts = dt.timestamp()
            end_ts = start_ts + 86400
        except ValueError:
            start_ts = time.time() - 86400
            end_ts = time.time()
    elif hours_back:
        end_ts = time.time()
        start_ts = end_ts - (hours_back * 3600)
    else:
        end_ts = time.time()
        start_ts = end_ts - 86400

    rows = conn.execute(
        "SELECT id, timestamp, filename, app, window_title, desktop "
        "FROM screen_captures WHERE timestamp >= ? AND timestamp < ? "
        "ORDER BY timestamp ASC LIMIT 10000",
        (start_ts, end_ts)
    ).fetchall()
    conn.close()

    if not rows:
        return {}

    # Segment into clips
    clips_by_desktop = defaultdict(list)
    current_clip = None

    for row in rows:
        r = dict(row)
        desktop = r.get("desktop") or 0
        ts = r["timestamp"]
        app = r.get("app") or ""

        # Start new clip if: first row, desktop changed, or gap too large
        if (current_clip is None
                or desktop != current_clip["desktop"]
                or (ts - current_clip["_last_ts"]) > min_gap):
            # Finalize previous clip
            if current_clip is not None:
                _finalize_clip(current_clip)
                clips_by_desktop[current_clip["desktop"]].append(current_clip)
            # Start new clip
            current_clip = {
                "desktop": desktop,
                "start_ts": ts,
                "end_ts": ts,
                "_last_ts": ts,
                "frame_count": 0,
                "thumbnail": r.get("filename", ""),
                "_apps": [],
            }

        # Extend current clip
        current_clip["end_ts"] = ts
        current_clip["_last_ts"] = ts
        current_clip["frame_count"] += 1
        current_clip["_apps"].append(app)

    # Finalize last clip
    if current_clip is not None:
        _finalize_clip(current_clip)
        clips_by_desktop[current_clip["desktop"]].append(current_clip)

    return dict(clips_by_desktop)


def _finalize_clip(clip):
    """Compute derived fields for a clip."""
    apps = clip.pop("_apps", [])
    clip.pop("_last_ts", None)
    clip["duration_min"] = round((clip["end_ts"] - clip["start_ts"]) / 60, 1)
    # Dominant app = most frequent
    if apps:
        counter = Counter(apps)
        clip["dominant_app"] = counter.most_common(1)[0][0]
        clip["apps"] = list(dict.fromkeys(apps))  # unique, preserving order
    else:
        clip["dominant_app"] = ""
        clip["apps"] = []


def get_desktop_labels():
    """Get human labels for desktops, trying desktop_labels module first."""
    try:
        import desktop_labels
        if hasattr(desktop_labels, "get_all_labels"):
            return desktop_labels.get_all_labels()
        # Fallback: try to get labels for desktops 1-10
        labels = {}
        for i in range(1, 11):
            label = desktop_labels.get_label(i)
            if label:
                labels[i] = label
        return labels
    except Exception:
        return {}


def get_clip_frames(start_ts, end_ts, desktop=None):
    """Get all captures within a specific clip for frame-by-frame view."""
    conn = _open_ro()
    if desktop and desktop > 0:
        rows = conn.execute(
            "SELECT * FROM screen_captures "
            "WHERE timestamp >= ? AND timestamp <= ? AND desktop = ? "
            "ORDER BY timestamp ASC",
            (start_ts, end_ts, desktop)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM screen_captures "
            "WHERE timestamp >= ? AND timestamp <= ? "
            "ORDER BY timestamp ASC",
            (start_ts, end_ts)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_timeline_summary(date_str=None, hours_back=24):
    """Get a compact timeline summary for the time axis.
    Returns (start_ts, end_ts, total_frames, desktop_count)."""
    clips = get_clips(date_str=date_str, hours_back=hours_back)
    if not clips:
        return (time.time() - 86400, time.time(), 0, 0)
    all_clips = [c for desktop_clips in clips.values() for c in desktop_clips]
    if not all_clips:
        return (time.time() - 86400, time.time(), 0, 0)
    start = min(c["start_ts"] for c in all_clips)
    end = max(c["end_ts"] for c in all_clips)
    total_frames = sum(c["frame_count"] for c in all_clips)
    return (start, end, total_frames, len(clips))


def backfill_desktop_from_segments():
    """Best-effort backfill: use window grouping heuristics to infer desktop
    for captures that have desktop=0. This is approximate — real desktop
    tracking starts from the screen-capture.py change forward.

    Heuristic: if the same app+window_title always appears on the same desktop
    in newer captures (where desktop > 0), assign that desktop to older captures
    with the same app+window.
    """
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row

    # Learn app+window → desktop from captures that have desktop > 0
    known = conn.execute(
        "SELECT app, window_title, desktop, COUNT(*) as cnt "
        "FROM screen_captures WHERE desktop > 0 "
        "GROUP BY app, window_title, desktop ORDER BY cnt DESC"
    ).fetchall()

    if not known:
        conn.close()
        return 0

    # Build mapping: (app, window_prefix) → most common desktop
    mapping = {}
    for row in known:
        key = (row["app"], (row["window_title"] or "")[:50])
        if key not in mapping:
            mapping[key] = row["desktop"]

    # Apply to captures with desktop = 0
    updated = 0
    zeros = conn.execute(
        "SELECT id, app, window_title FROM screen_captures WHERE desktop = 0"
    ).fetchall()

    for row in zeros:
        key = (row["app"], (row["window_title"] or "")[:50])
        if key in mapping:
            conn.execute(
                "UPDATE screen_captures SET desktop = ? WHERE id = ?",
                (mapping[key], row["id"])
            )
            updated += 1

    conn.commit()
    conn.close()
    return updated
