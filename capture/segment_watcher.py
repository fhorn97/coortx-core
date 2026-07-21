#!/usr/bin/env python3
"""
Log frontmost app/window every N seconds for day timeline and switch metrics.

Coortx Core segment watcher daemon.
"""
import os
import time

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

from capture import telemetry

# Import Quartz once at module load for a cheap in-process display-off check.
# Mirrors screen_capture.py so the 60s browser snapshot+sync heartbeat doesn't
# fire while the display is asleep / screen is locked (battery drain).
try:
    import Quartz
    _HAS_QUARTZ = True
except Exception:
    Quartz = None
    _HAS_QUARTZ = False

STATE_PATH = os.path.join(DATA_DIR, 'segment-watcher-state.json')


def _is_display_off():
    """True if the main display is asleep, the screen is locked, or the user has
    been idle >2 min. Returns False (display on) when Quartz is unavailable."""
    if not _HAS_QUARTZ:
        return False
    try:
        if Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()):
            return True
        session = Quartz.CGSessionCopyCurrentDictionary()
        if session and session.get("CGSSessionScreenIsLocked", 0):
            return True
        idle = Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateHIDSystemState,
            Quartz.kCGAnyInputEventType,
        )
        if idle > 120:
            return True
    except Exception:
        pass
    return False


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            import json
            with open(STATE_PATH) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    import json
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(state, f)


def run():
    telemetry.init_db()
    state = load_state()
    last_key = state.get("last_key")
    prefs = telemetry.load_prefs()
    interval = max(5, int(prefs.get("segment_interval", telemetry.SEGMENT_INTERVAL)))

    while True:
        try:
            # Skip entirely when the display is off / locked / user idle: no app is
            # being actively used, so logging a segment and running the 60s browser
            # snapshot+sync would just burn battery on unchanged data.
            if _is_display_off():
                time.sleep(interval)
                continue
            app, bundle, window = telemetry.get_frontmost()
            if app:
                key = f"{app}|{window}"
                # Log on app/window change, or heartbeat every ~60s for duration accuracy
                heartbeat = (time.time() - state.get("last_ts", 0)) >= 60
                if key != last_key or heartbeat:
                    telemetry.append_segment(app=app, bundle=bundle, window_title=window)
                    last_key = key
                    state["last_key"] = key
                    state["last_ts"] = time.time()
                    save_state(state)
                    # Snapshot browser windows on heartbeat
                    if heartbeat:
                        try:
                            import browser_sessions
                            browser_sessions.snapshot()
                            import browser_knowledge
                            browser_knowledge.sync()
                        except Exception:
                            pass
        except Exception:
            pass
        time.sleep(interval)


if __name__ == "__main__":
    run()
