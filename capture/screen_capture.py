#!/usr/bin/env python3
"""
Screen Capture Daemon — screenshots every 30s with OCR.

Coortx Core screen capture module.

Captures:
- Silent screenshot (screencapture -x)
- Frontmost app + window title (from segment-watcher data)
- OCR text extraction (macOS Vision framework via subprocess)
- Stores metadata in coortx.db

Storage: $COORTX_DATA_DIR/telemetry/screens/YYYY-MM-DD/HH-MM-SS.jpg
Retention: 14 days (auto-cleanup)
"""
import json
import logging
import os
import queue
import sqlite3
import subprocess
import sys
import time
import threading
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path

from storage import schema

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

# Import Quartz ONCE at module load so the display-off / screen-lock check runs
# in-process. Previously _is_display_off() spawned `python3 -c "import Quartz"`
# (plus two ioreg calls) on every 5s poll — ~7 subprocesses/tick of battery drain.
try:
    import Quartz
    _HAS_QUARTZ = True
except Exception:
    Quartz = None
    _HAS_QUARTZ = False

logging.basicConfig(
    filename=os.path.expanduser('~/Library/Logs/coortx/screen-capture.log'),
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
log = logging.getLogger(__name__)

_ocr_queue = queue.Queue(maxsize=50)

def _ocr_worker():
    """Background worker that processes OCR jobs from the queue."""
    while True:
        try:
            filepath, filename = _ocr_queue.get(timeout=10)
            try:
                raw = ocr_screenshot(filepath)
                if raw:
                    if '|||BOXES|||' in raw:
                        text, boxes_json = raw.split('|||BOXES|||', 1)
                    else:
                        text, boxes_json = raw, ''
                    conn = _get_conn()
                    try:
                        conn.execute('ALTER TABLE screen_captures ADD COLUMN ocr_boxes TEXT DEFAULT ""')
                    except: pass
                    conn.execute('UPDATE screen_captures SET ocr_text=?, ocr_boxes=? WHERE filename=?', (text, boxes_json, filename))
                    conn.commit()
                    conn.close()
            except Exception as e:
                pass
            finally:
                _ocr_queue.task_done()
        except queue.Empty:
            continue
        except Exception:
            continue

threading.Thread(target=_ocr_worker, daemon=True, name='ocr-worker').start()

DB_PATH = os.path.join(DATA_DIR, 'coortx.db')
SCREENS_DIR = os.path.join(DATA_DIR, 'telemetry', 'screens')
CAPTURE_INTERVAL = 30  # base interval (overridden by adaptive logic)
CAPTURE_FAST = 5      # seconds — when actively switching apps
CAPTURE_SLOW = 60    # seconds — when same screen for a while
RETENTION_DAYS = 14  # two weeks of scrubback for Rewind; was 365 (grew ~0.9 GB/day → 2.9 GB in 3 days)
JPEG_QUALITY = 70  # sharp, text clearly readable
SIMILARITY_THRESHOLD = 0.95  # skip if >95% similar to last frame
CAPTURE_SCALE = 100  # percent — full resolution
# Apps to never capture (privacy)
BLOCKLIST = {"1Password", "Keychain Access", "System Preferences", "System Settings"}

_DEDUP_FILE = os.path.join(DATA_DIR, 'telemetry', '.last_capture_hash')
_last_capture_hash = None

def _image_hash(filepath):
    """Compute a perceptual hash: downscale to 32x32 grayscale, return bytes."""
    try:
        from Quartz import (CGImageSourceCreateWithURL, CGImageSourceCreateImageAtIndex,
                           CGBitmapContextCreate, CGContextDrawImage, CGRectMake,
                           CGColorSpaceCreateDeviceGray, kCGImageAlphaNone)
        from Foundation import NSURL

        url = NSURL.fileURLWithPath_(filepath)
        source = CGImageSourceCreateWithURL(url, None)
        if not source:
            return None
        image = CGImageSourceCreateImageAtIndex(source, 0, None)
        if not image:
            return None

        # Draw into 32x32 grayscale context
        w, h = 32, 32
        cs = CGColorSpaceCreateDeviceGray()
        ctx = CGBitmapContextCreate(None, w, h, 8, w, cs, kCGImageAlphaNone)
        if not ctx:
            return None
        CGContextDrawImage(ctx, CGRectMake(0, 0, w, h), image)

        # Extract pixel data as bytes
        from Quartz import CGBitmapContextGetData
        data_ptr = CGBitmapContextGetData(ctx)
        if data_ptr:
            return b''.join(data_ptr[:w * h])
    except Exception:
        pass
    # Fallback: use file size as rough hash
    try:
        return str(os.path.getsize(filepath)).encode()
    except Exception:
        return None

def _get_last_hash():
    global _last_capture_hash
    if _last_capture_hash:
        return _last_capture_hash
    try:
        with open(_DEDUP_FILE, "rb") as f:
            _last_capture_hash = f.read()
        return _last_capture_hash
    except Exception:
        return None

def _save_last_hash(h):
    global _last_capture_hash
    _last_capture_hash = h
    try:
        with open(_DEDUP_FILE, "wb") as f:
            f.write(h)
    except Exception:
        pass


def _get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ensure_schema():
    conn = _get_conn()
    schema.ensure(conn, "screen_captures")
    conn.close()


def get_frontmost_app():
    """Get frontmost app name and window title via osascript."""
    try:
        script = '''
        tell application "System Events"
            set frontApp to name of first application process whose frontmost is true
            set frontTitle to ""
            try
                set frontTitle to name of front window of (first application process whose frontmost is true)
            end try
            return frontApp & "|||" & frontTitle
        end tell
        '''
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            parts = result.stdout.strip().split("|||")
            return parts[0], parts[1] if len(parts) > 1 else ""
    except Exception:
        pass
    return "", ""


def capture_screenshot():
    """Take a silent screenshot, deduplicate, compress. Returns (filepath, rel_filename) or (None, None)."""
    global _last_capture_hash
    now = datetime.now()
    date_dir = os.path.join(SCREENS_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(date_dir, exist_ok=True)
    filename = now.strftime("%H-%M-%S") + ".jpg"
    filepath = os.path.join(date_dir, filename)
    tmp_path = filepath + ".tmp.png"

    # Capture using screencapture (reliable, fast)
    result = subprocess.run(
        ["screencapture", "-x", "-t", "png", tmp_path],
        capture_output=True, timeout=10
    )
    if result.returncode != 0 or not os.path.exists(tmp_path):
        return None, None

    # Dedup: perceptual hash comparison — skip if screen unchanged
    try:
        new_size = os.path.getsize(tmp_path)
        if new_size < 5000:
            os.remove(tmp_path)
            return None, None
        new_hash = _image_hash(tmp_path)
        if new_hash:
            last_hash = _get_last_hash()
            if last_hash and new_hash == last_hash:
                os.remove(tmp_path)
                return None, None
            _save_last_hash(new_hash)
    except Exception:
        pass

    # Resize and convert to low-quality JPEG (full res, just compressed)
    subprocess.run(
        ["sips", "-s", "format", "jpeg",
         "-s", "formatOptions", str(JPEG_QUALITY), tmp_path, "--out", filepath],
        capture_output=True, timeout=10
    )
    try:
        os.remove(tmp_path)
    except Exception:
        pass

    if os.path.exists(filepath):
        return filepath, now.strftime("%Y-%m-%d") + "/" + filename
    return None, None


def ocr_screenshot(filepath):
    """Extract text + bounding boxes from screenshot using macOS Vision framework via Swift."""
    try:
        swift_code = f'''
import Foundation
import Vision
let url = URL(fileURLWithPath: "{filepath}")
let handler = VNImageRequestHandler(url: url)
let request = VNRecognizeTextRequest()
request.recognitionLevel = .fast
try handler.perform([request])
for obs in (request.results ?? []) {{
    if let c = obs.topCandidates(1).first {{
        let b = obs.boundingBox
        print("\\(c.string)|||\\(b.origin.x),\\(b.origin.y),\\(b.width),\\(b.height)")
    }}
}}
'''
        result = subprocess.run(
            ["swift", "-e", swift_code],
            capture_output=True, text=True, timeout=15,
            env={**os.environ, "SWIFT_DETERMINISTIC_HASHING": "1"}
        )
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.strip().split("\n")
            text_parts = []
            boxes = []
            for line in lines:
                if "|||" in line:
                    text, coords = line.rsplit("|||", 1)
                    text_parts.append(text)
                    try:
                        parts = coords.split(",")
                        boxes.append({"text": text, "x": float(parts[0]), "y": float(parts[1]), "w": float(parts[2]), "h": float(parts[3])})
                    except Exception:
                        pass
                else:
                    text_parts.append(line)
            full_text = "\n".join(text_parts)[:5000]
            # Store boxes as JSON in the text field (appended after |||BOXES|||)
            if boxes:
                import json as _json
                return full_text + "|||BOXES|||" + _json.dumps(boxes)
            return full_text
    except Exception:
        pass
    return ""


def _get_current_desktop():
    """Get current macOS desktop/space index and UUID via yabai (preferred) or AppleScript fallback.
    Returns a tuple: (index: int, uuid: str)
    """
    # Try yabai first (reliable)
    try:
        import subprocess, json as _json
        result = subprocess.run(
            ['/opt/homebrew/bin/yabai', '-m', 'query', '--spaces', '--space'],
            capture_output=True, text=True, timeout=2
        )
        if result.returncode == 0:
            data = _json.loads(result.stdout)
            idx = data.get("index")
            uuid = data.get("uuid", "")
            if idx and isinstance(idx, int):
                return (idx, uuid)
    except Exception:
        pass
    # Fallback: AppleScript (often returns wrong value, no UUID available)
    try:
        import subprocess
        result = subprocess.run(
            ['osascript', '-e', 'tell application "System Events" to get index of current desktop'],
            capture_output=True, text=True, timeout=2
        )
        if result.returncode == 0 and result.stdout.strip().isdigit():
            return (int(result.stdout.strip()), '')
    except Exception:
        pass
    return (0, '')  # unknown


def store_capture(timestamp, filename, app, window_title, ocr_text, url="", domain="", desktop=0, space_uuid=""):
    """Store capture metadata in SQLite."""
    conn = _get_conn()
    # Ensure url/domain columns exist
    try:
        conn.execute("ALTER TABLE screen_captures ADD COLUMN url TEXT DEFAULT ''")
        conn.execute("ALTER TABLE screen_captures ADD COLUMN domain TEXT DEFAULT ''")
    except: pass
    # Ensure space_uuid column exists
    try:
        conn.execute("ALTER TABLE screen_captures ADD COLUMN space_uuid TEXT DEFAULT ''")
    except: pass
    # Detect active session (most recently modified lock file)
    active_sid = ""
    try:
        import glob as _g
        sessions_dir = os.path.join(DATA_DIR, 'sessions', 'cli')
        locks = _g.glob(os.path.join(sessions_dir, "*.lock"))
        if locks:
            newest = max(locks, key=os.path.getmtime)
            active_sid = os.path.basename(newest).replace(".lock", "")
    except Exception:
        pass

    try:
        conn.execute(
            "INSERT OR IGNORE INTO screen_captures (timestamp, filename, app, window_title, ocr_text, session_sid, url, domain, desktop, space_uuid) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (timestamp, filename, app, window_title, ocr_text, active_sid, url, domain, desktop, space_uuid)
        )
        conn.commit()
    except sqlite3.OperationalError:
        try:
            conn.execute("ALTER TABLE screen_captures ADD COLUMN session_sid TEXT DEFAULT ''")
            conn.execute("ALTER TABLE screen_captures ADD COLUMN space_uuid TEXT DEFAULT ''")
            conn.execute(
                "INSERT OR IGNORE INTO screen_captures (timestamp, filename, app, window_title, ocr_text, session_sid, url, domain, desktop, space_uuid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (timestamp, filename, app, window_title, ocr_text, active_sid, url, domain, desktop, space_uuid)
            )
            conn.commit()
        except Exception:
            pass
    conn.close()


def cleanup_old():
    """Delete screenshots older than RETENTION_DAYS."""
    cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
    try:
        for day_dir in Path(SCREENS_DIR).iterdir():
            if not day_dir.is_dir():
                continue
            try:
                dir_date = datetime.strptime(day_dir.name, "%Y-%m-%d")
                if dir_date < cutoff:
                    import shutil
                    shutil.rmtree(day_dir)
            except ValueError:
                pass
    except Exception:
        pass

    # Also clean DB
    conn = _get_conn()
    conn.execute("DELETE FROM screen_captures WHERE timestamp < ?", (cutoff.timestamp(),))
    conn.commit()
    conn.close()


class CaptureState(Enum):
    BURST = "burst"
    STEADY = "steady"
    IDLE = "idle"


def _is_display_off():
    """True if the main display is asleep, the screen is locked, or the user has
    been idle >2 min. Uses in-process Quartz calls — no subprocess spawn per poll.
    Falls back to "display on" if PyObjC/Quartz is unavailable so captures still run."""
    if not _HAS_QUARTZ:
        return False
    try:
        # Display asleep (monitor off / clamshell closed)
        if Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()):
            return True
        # Screen locked
        session = Quartz.CGSessionCopyCurrentDictionary()
        if session and session.get("CGSSessionScreenIsLocked", 0):
            return True
        # Idle time: seconds since last user input of any type
        idle = Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateHIDSystemState,
            Quartz.kCGAnyInputEventType,
        )
        if idle > 120:  # 2 min idle = likely away
            return True
    except Exception:
        pass
    return False


def _get_active_url(app):
    """Get the active tab URL from a browser via AppleScript."""
    try:
        if app == "Safari":
            script = 'tell application "Safari" to return URL of current tab of front window'
        elif app == "Google Chrome":
            script = 'tell application "Google Chrome" to return URL of active tab of front window'
        elif app == "Arc":
            script = 'tell application "Arc" to return URL of active tab of front window'
        else:
            return "", ""
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=3)
        if result.returncode == 0 and result.stdout.strip():
            url = result.stdout.strip()
            from urllib.parse import urlparse
            domain = urlparse(url).netloc.replace("www.", "")
            return url, domain
    except Exception:
        pass
    return "", ""


_doc_capture_times = {}  # filepath -> last capture timestamp

def _capture_document_content(app):
    """Extract and store text from the frontmost document in a document viewer app."""
    try:
        scripts = {
            'Preview': 'tell application "Preview" to return path of document 1',
            'Marked 2': 'tell application "Marked 2" to return path of document 1',
            'Skim': 'tell application "Skim" to return path of document 1',
        }
        script = scripts.get(app)
        if not script:
            return
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=5)
        if result.returncode != 0 or not result.stdout.strip():
            return
        filepath = result.stdout.strip()
        # Dedup: skip if captured within 10 minutes
        now = time.time()
        if filepath in _doc_capture_times and now - _doc_capture_times[filepath] < 600:
            return
        # Extract text via textutil
        result = subprocess.run(['textutil', '-convert', 'txt', '-stdout', filepath],
                                capture_output=True, text=True, timeout=10)
        if result.returncode != 0 or not result.stdout.strip():
            return
        text = result.stdout[:50000]
        # Store in knowledge.db
        kb_path = os.path.join(DATA_DIR, 'knowledge.db')
        conn = sqlite3.connect(kb_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("""CREATE TABLE IF NOT EXISTS page_content (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT, domain TEXT, title TEXT, content TEXT, timestamp REAL,
            UNIQUE(url))""")
        url = "file://" + filepath
        title = os.path.basename(filepath)
        conn.execute("INSERT OR REPLACE INTO page_content (url, domain, title, content, timestamp) VALUES (?,?,?,?,?)",
                     (url, 'local', title, text, now))
        conn.commit()
        conn.close()
        _doc_capture_times[filepath] = now
    except Exception:
        pass


def _do_capture_and_store():
    """Perform a single capture cycle: screenshot + store + OCR in background. Returns True if captured."""
    try:
        # Skip if display is off or screen is locked
        if _is_display_off():
            return False
        app, title = get_frontmost_app()
        if app in BLOCKLIST:
            return False
        # Look up active URL if app is a browser
        url, domain = "", ""
        if app in ("Safari", "Google Chrome", "Firefox", "Arc"):
            url, domain = _get_active_url(app)
        # Fallback: extract domain from window title if URL lookup failed
        if not domain and app in ("Safari", "Google Chrome", "Firefox", "Arc") and title:
            try:
                from session_db import extract_domain_from_title
                domain = extract_domain_from_title(title) or ""
            except Exception:
                pass
        filepath, rel_filename = capture_screenshot()
        if not filepath:
            return False
        desktop, space_uuid = _get_current_desktop()
        store_capture(time.time(), rel_filename, app, title, "", url, domain, desktop, space_uuid)
        # Capture document content for document viewers
        if app in ('Preview', 'Marked 2', 'Skim'):
            _capture_document_content(app)
        if os.path.getsize(filepath) > 10000:
            try:
                _ocr_queue.put_nowait((filepath, rel_filename))
            except queue.Full:
                pass  # Drop if queue is backed up
        return True
    except Exception as e:
        print(f"[screen-capture] Capture error: {e}")
        return False


class EventDrivenCapture:
    """State machine: BURST → STEADY → IDLE, driven by app switch notifications."""

    BURST_DELAYS = [0, 2, 5]  # seconds after app switch
    STEADY_INTERVAL = 5
    IDLE_INTERVAL = 30
    IDLE_THRESHOLD = 120  # seconds without app switch to enter idle

    def __init__(self):
        self.state = CaptureState.STEADY
        self.last_switch_time = time.time()
        self.last_capture_size = 0
        self.cleanup_counter = 0
        self._burst_timer = None
        self._steady_timer = None
        self._lock = threading.Lock()

    def on_app_switch(self, notification):
        """Called by NSWorkspace when active app changes."""
        with self._lock:
            self.last_switch_time = time.time()
            _save_last_size(0)  # Reset dedup to force capture
            self._cancel_timers()
            self.state = CaptureState.BURST
            self._run_burst()

    def _cancel_timers(self):
        if self._burst_timer:
            self._burst_timer.cancel()
            self._burst_timer = None
        if self._steady_timer:
            self._steady_timer.cancel()
            self._steady_timer = None

    def _run_burst(self):
        """Fire burst captures at 0s, 2s, 5s then transition to STEADY."""
        for i, delay in enumerate(self.BURST_DELAYS):
            if delay == 0:
                self._capture_tick()
            else:
                t = threading.Timer(delay, self._capture_tick)
                t.daemon = True
                t.start()
                if i == len(self.BURST_DELAYS) - 1:
                    self._burst_timer = t
        # After last burst, schedule steady
        t = threading.Timer(self.BURST_DELAYS[-1] + 1, self._enter_steady)
        t.daemon = True
        t.start()

    def _enter_steady(self):
        with self._lock:
            if self.state == CaptureState.BURST:
                self.state = CaptureState.STEADY
        self._schedule_steady()

    def _schedule_steady(self):
        with self._lock:
            if self.state not in (CaptureState.STEADY, CaptureState.IDLE):
                return
            # Check idle transition
            elapsed = time.time() - self.last_switch_time
            if elapsed >= self.IDLE_THRESHOLD:
                self.state = CaptureState.IDLE
                interval = self.IDLE_INTERVAL
            else:
                interval = self.STEADY_INTERVAL

        self._capture_tick()
        self._steady_timer = threading.Timer(interval, self._schedule_steady)
        self._steady_timer.daemon = True
        self._steady_timer.start()

    def _capture_tick(self):
        _do_capture_and_store()
        self.cleanup_counter += 1
        if self.cleanup_counter >= 100:
            cleanup_old()
            self.cleanup_counter = 0

    def start(self):
        """Start with an initial steady schedule (burst triggers on first app switch)."""
        self._schedule_steady()


def _run_daemon_polling():
    """Fallback polling mode if PyObjC is unavailable."""
    log.info('Started (polling fallback)')
    print("[screen-capture] Running in polling fallback mode (5s interval).", flush=True)
    while True:
        try:
            _do_capture_and_store()
        except Exception as e:
            log.error(f'Error: {e}')
        time.sleep(5)


def run_daemon():
    """Capture daemon: reliable 5s polling with dedup.

    (An earlier NSWorkspace event-driven path was removed — it was unreachable
    dead code after the polling call and referenced undefined names: NSObject,
    objc, NSWorkspace, NSRunLoop, NSDate.)
    """
    ensure_schema()
    log.info('Started')
    _run_daemon_polling()


# ---------------------------------------------------------------------------
# Query functions (used by dashboard)
# ---------------------------------------------------------------------------

def get_captures(hours_back=6, limit=200):
    """Get recent screen captures."""
    ensure_schema()
    conn = _get_conn()
    cutoff = time.time() - (hours_back * 3600)
    rows = conn.execute(
        "SELECT * FROM screen_captures WHERE timestamp > ? ORDER BY timestamp DESC LIMIT ?",
        (cutoff, limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def search_captures(query, limit=20):
    """Search screen captures by OCR text."""
    ensure_schema()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM screen_captures WHERE ocr_text LIKE ? ORDER BY timestamp DESC LIMIT ?",
        (f"%{query}%", limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "once":
        # Single capture (for testing)
        ensure_schema()
        app, title = get_frontmost_app()
        filepath, rel = capture_screenshot()
        if filepath:
            ocr = ocr_screenshot(filepath)
            store_capture(time.time(), rel, app, title, ocr)
            print(f"Captured: {rel} | {app} | {title[:40]}")
            if ocr:
                print(f"OCR: {ocr[:200]}")
        else:
            print("Capture failed")
    elif len(sys.argv) > 1 and sys.argv[1] == "search":
        query = " ".join(sys.argv[2:])
        results = search_captures(query)
        for r in results:
            t = time.strftime("%H:%M:%S", time.localtime(r["timestamp"]))
            print(f"  {t} [{r['app']}] {r['window_title'][:40]}")
    else:
        run_daemon()
