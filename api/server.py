#!/usr/bin/env python3
"""
api/server.py — Coortx Core Minimal API Server (v0.1)
=====================================================
A lightweight local API server using only Python stdlib.
Binds to localhost (127.0.0.1) only — never exposed to network.

Endpoints:
  GET  /api/status          — Health check / running status
  GET  /api/events          — Event ledger query (?limit=N&source=X)
  GET  /api/search?q=TERM   — FTS5 full-text search
  GET  /api/rewind          — Capture metadata for timeline (?hours_back=N)
  GET  /api/context/:id     — Full context around a capture
  POST /api/packets         — Create a memory packet from time range

Uses ThreadingHTTPServer for concurrent request handling.
Default port: 7790 (override via COORTX_PORT env var).
"""
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))
PORT = int(os.environ.get('COORTX_PORT', '7790'))
HOST = '127.0.0.1'

DB_PATH = os.path.join(DATA_DIR, 'coortx.db')
SEARCH_DB_PATH = os.path.join(DATA_DIR, 'search.db')

# Add project root to path for imports
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_DIR = os.path.join(DATA_DIR, 'logs')
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s [api] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(LOG_DIR, 'api_server.log')),
    ]
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
_start_time = time.time()


def _get_ro_conn(db_path=DB_PATH):
    """Open a read-only connection to the specified database."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _get_rw_conn(db_path=DB_PATH):
    """Open a read-write connection (for packet creation)."""
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _rows_to_dicts(rows):
    """Convert sqlite3.Row objects to plain dicts for JSON serialization."""
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Request Handler
# ---------------------------------------------------------------------------

class CoortxAPIHandler(BaseHTTPRequestHandler):
    """Handles API requests for Coortx Core."""

    # Suppress default request logging (we do our own)
    def log_message(self, format, *args):
        log.info(f"{self.client_address[0]} - {format % args}")

    def _send_json(self, data, status=200):
        """Send a JSON response."""
        body = json.dumps(data, default=str).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status, message):
        """Send a JSON error response."""
        self._send_json({'error': message, 'status': status}, status=status)

    def _read_body(self):
        """Read request body as string."""
        length = int(self.headers.get('Content-Length', 0))
        if length > 0:
            return self.rfile.read(length).decode('utf-8')
        return ''

    # --- Routing ---

    def do_GET(self):
        """Route GET requests."""
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')
        qs = parse_qs(parsed.query)

        try:
            if path == '/api/status':
                self._handle_status(qs)
            elif path == '/api/events':
                self._handle_events(qs)
            elif path == '/api/search':
                self._handle_search(qs)
            elif path == '/api/rewind':
                self._handle_rewind(qs)
            elif re.match(r'^/api/context/(\d+)$', path):
                match = re.match(r'^/api/context/(\d+)$', path)
                self._handle_context(int(match.group(1)), qs)
            else:
                self._send_error(404, f'Not found: {path}')
        except Exception as e:
            log.error(f"GET {path} failed: {e}", exc_info=True)
            self._send_error(500, str(e))

    def do_POST(self):
        """Route POST requests."""
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')

        try:
            if path == '/api/packets':
                body = self._read_body()
                self._handle_create_packet(body)
            else:
                self._send_error(404, f'Not found: {path}')
        except Exception as e:
            log.error(f"POST {path} failed: {e}", exc_info=True)
            self._send_error(500, str(e))

    def do_OPTIONS(self):
        """Handle CORS preflight."""
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    # --- Endpoint handlers ---

    def _handle_status(self, qs):
        """GET /api/status — Health check and running status."""
        uptime = time.time() - _start_time

        # Check database accessibility
        db_ok = False
        event_count = 0
        try:
            conn = _get_ro_conn()
            row = conn.execute("SELECT COUNT(*) as c FROM events").fetchone()
            event_count = row['c'] if row else 0
            db_ok = True
            conn.close()
        except Exception:
            pass

        self._send_json({
            'status': 'ok' if db_ok else 'degraded',
            'version': '0.1.0',
            'uptime_seconds': round(uptime, 1),
            'data_dir': DATA_DIR,
            'port': PORT,
            'database': {
                'path': DB_PATH,
                'accessible': db_ok,
                'event_count': event_count,
            },
            'timestamp': time.time(),
        })

    def _handle_events(self, qs):
        """GET /api/events — Query the event ledger.

        Query params:
          limit  — max results (default 50, max 500)
          source — filter by source (window, browser, terminal, ai_session)
          type   — filter by event_type
          since  — events after this timestamp
          until  — events before this timestamp
        """
        limit = min(int(qs.get('limit', ['50'])[0]), 500)
        source = qs.get('source', [None])[0]
        event_type = qs.get('type', [None])[0]
        since = qs.get('since', [None])[0]
        until = qs.get('until', [None])[0]

        try:
            conn = _get_ro_conn()
        except Exception as e:
            self._send_json({'events': [], 'count': 0, 'error': f'Database unavailable: {e}'})
            return

        sql = "SELECT * FROM events WHERE 1=1"
        args = []

        if source:
            sql += " AND source = ?"
            args.append(source)
        if event_type:
            sql += " AND event_type = ?"
            args.append(event_type)
        if since:
            sql += " AND timestamp >= ?"
            args.append(float(since))
        if until:
            sql += " AND timestamp < ?"
            args.append(float(until))

        sql += " ORDER BY timestamp DESC LIMIT ?"
        args.append(limit)

        rows = conn.execute(sql, args).fetchall()
        conn.close()

        events = _rows_to_dicts(rows)
        self._send_json({
            'events': events,
            'count': len(events),
            'limit': limit,
        })

    def _handle_search(self, qs):
        """GET /api/search?q=TERM — Full-text search via FTS5 index.

        Query params:
          q     — search term (required)
          limit — max results (default 20)
        """
        query = qs.get('q', [''])[0].strip()
        limit = min(int(qs.get('limit', ['20'])[0]), 100)

        if not query:
            self._send_error(400, 'Missing required parameter: q')
            return

        try:
            conn = _get_ro_conn(SEARCH_DB_PATH)
        except Exception as e:
            self._send_json({'results': [], 'query': query, 'error': f'Search DB unavailable: {e}'})
            return

        # Sanitize query for FTS5 (escape special chars)
        safe_query = re.sub(r'[^\w\s]', ' ', query).strip()
        if not safe_query:
            self._send_json({'results': [], 'query': query, 'count': 0})
            conn.close()
            return

        try:
            # Search using FTS5 MATCH
            rows = conn.execute("""
                SELECT 
                    s.sid,
                    s.title,
                    s.source,
                    s.mtime,
                    s.msg_count,
                    snippet(sessions_fts, 2, '<mark>', '</mark>', '...', 40) as snippet
                FROM sessions_fts
                JOIN sessions s ON sessions_fts.sid = s.sid
                WHERE sessions_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """, (safe_query, limit)).fetchall()

            results = _rows_to_dicts(rows)
        except sqlite3.OperationalError:
            # FTS table may not exist yet — fall back to LIKE search
            rows = conn.execute("""
                SELECT sid, title, source, mtime, msg_count
                FROM sessions
                WHERE title LIKE ? OR sid LIKE ?
                LIMIT ?
            """, (f'%{query}%', f'%{query}%', limit)).fetchall()
            results = [dict(r) for r in rows]
            for r in results:
                r['snippet'] = None

        conn.close()

        self._send_json({
            'results': results,
            'query': query,
            'count': len(results),
        })

    def _handle_rewind(self, qs):
        """GET /api/rewind — Screen capture metadata for timeline rendering.

        Query params:
          hours_back — how far back to look (default 24, max 168)
          date       — specific date YYYY-MM-DD
        """
        hours_back = min(int(qs.get('hours_back', ['24'])[0]), 168)
        date_str = qs.get('date', [None])[0]

        try:
            conn = _get_ro_conn()
        except Exception as e:
            self._send_json({'captures': [], 'error': f'Database unavailable: {e}'})
            return

        if date_str:
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d")
                start_ts = dt.timestamp()
                end_ts = start_ts + 86400
            except ValueError:
                self._send_error(400, 'Invalid date format. Use YYYY-MM-DD')
                conn.close()
                return
        else:
            end_ts = time.time()
            start_ts = end_ts - (hours_back * 3600)

        rows = conn.execute("""
            SELECT id, timestamp, filename, app, window_title, ocr_text
            FROM screen_captures
            WHERE timestamp >= ? AND timestamp < ?
            ORDER BY timestamp ASC
        """, (start_ts, end_ts)).fetchall()
        conn.close()

        captures = _rows_to_dicts(rows)

        # Build timeline summary
        apps = {}
        for cap in captures:
            app = cap.get('app', 'Unknown')
            apps[app] = apps.get(app, 0) + 1

        self._send_json({
            'captures': captures,
            'count': len(captures),
            'time_range': {
                'start': start_ts,
                'end': end_ts,
                'hours': hours_back,
            },
            'app_summary': apps,
        })

    def _handle_context(self, capture_id, qs):
        """GET /api/context/:id — Full context around a specific capture.

        Returns the capture itself plus surrounding events within ±5 minutes.
        """
        try:
            conn = _get_ro_conn()
        except Exception as e:
            self._send_error(500, f'Database unavailable: {e}')
            return

        # Get the target capture
        row = conn.execute(
            "SELECT * FROM screen_captures WHERE id = ?", (capture_id,)
        ).fetchone()

        if not row:
            conn.close()
            self._send_error(404, f'Capture {capture_id} not found')
            return

        capture = dict(row)
        ts = capture['timestamp']

        # Get surrounding captures (±5 minutes)
        window = 300  # 5 minutes
        neighbors = conn.execute("""
            SELECT id, timestamp, app, window_title
            FROM screen_captures
            WHERE timestamp >= ? AND timestamp <= ? AND id != ?
            ORDER BY timestamp ASC
        """, (ts - window, ts + window, capture_id)).fetchall()

        # Get events in the same time window
        events = conn.execute("""
            SELECT * FROM events
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """, (ts - window, ts + window)).fetchall()

        conn.close()

        self._send_json({
            'capture': capture,
            'context': {
                'window_seconds': window,
                'neighboring_captures': _rows_to_dicts(neighbors),
                'events': _rows_to_dicts(events),
            },
        })

    def _handle_create_packet(self, body):
        """POST /api/packets — Create a memory packet from a time range.

        Request body (JSON):
          {
            "name": "string",
            "time_start": float (timestamp),
            "time_end": float (timestamp),
            "theme": "optional string",
            "desktop": optional int,
            "notes": "optional string"
          }
        """
        if not body:
            self._send_error(400, 'Request body is required')
            return

        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            self._send_error(400, f'Invalid JSON: {e}')
            return

        # Validate required fields
        name = data.get('name')
        time_start = data.get('time_start')
        time_end = data.get('time_end')

        if not name:
            self._send_error(400, 'Missing required field: name')
            return
        if time_start is None or time_end is None:
            self._send_error(400, 'Missing required fields: time_start, time_end')
            return

        try:
            time_start = float(time_start)
            time_end = float(time_end)
        except (ValueError, TypeError):
            self._send_error(400, 'time_start and time_end must be numeric timestamps')
            return

        if time_end <= time_start:
            self._send_error(400, 'time_end must be after time_start')
            return

        # Gather context for the time range
        try:
            conn = _get_rw_conn()
        except Exception as e:
            self._send_error(500, f'Database unavailable: {e}')
            return

        # Get captures in the range
        captures = conn.execute("""
            SELECT id FROM screen_captures
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """, (time_start, time_end)).fetchall()

        capture_ids = [r['id'] for r in captures]
        capture_range = f"{min(capture_ids)}-{max(capture_ids)}" if capture_ids else None

        # Get events in the range
        events = conn.execute("""
            SELECT * FROM events
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """, (time_start, time_end)).fetchall()

        # Build summary from events
        event_titles = [dict(e).get('title', '') for e in events if dict(e).get('title')]
        summary = data.get('notes', '') or '; '.join(event_titles[:5])

        # Insert the packet
        cur = conn.execute("""
            INSERT INTO memory_packets
            (created_at, name, theme, desktop, time_start, time_end,
             capture_range, reentry_summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            time.time(),
            name,
            data.get('theme'),
            data.get('desktop'),
            time_start,
            time_end,
            capture_range,
            summary,
        ))
        conn.commit()
        packet_id = cur.lastrowid
        conn.close()

        self._send_json({
            'id': packet_id,
            'name': name,
            'time_start': time_start,
            'time_end': time_end,
            'capture_count': len(capture_ids),
            'event_count': len(events),
            'created_at': time.time(),
        }, status=201)


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------

def main():
    """Start the Coortx API server."""
    # Ensure data directory exists
    os.makedirs(DATA_DIR, exist_ok=True)

    # Ensure the database exists (create if needed)
    if not os.path.exists(DB_PATH):
        log.warning(f"Database not found at {DB_PATH} — creating empty database")
        conn = sqlite3.connect(DB_PATH)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                timestamp REAL NOT NULL,
                source TEXT NOT NULL,
                event_type TEXT NOT NULL,
                entity_type TEXT, entity_id TEXT,
                project TEXT, desktop TEXT,
                title TEXT, summary TEXT, raw_json TEXT
            );
            CREATE TABLE IF NOT EXISTS screen_captures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                filename TEXT NOT NULL,
                app TEXT, window_title TEXT, ocr_text TEXT,
                UNIQUE(filename)
            );
            CREATE TABLE IF NOT EXISTS memory_packets (
                id INTEGER PRIMARY KEY,
                created_at REAL, name TEXT, theme TEXT,
                desktop INTEGER, time_start REAL, time_end REAL,
                session_sids TEXT, tab_workspace_id INTEGER,
                capture_range TEXT, shell_context TEXT,
                open_questions TEXT, decision_gate_ids TEXT,
                reentry_summary TEXT, safe_to_close INTEGER DEFAULT 0,
                restored_at REAL, cover_frame TEXT
            );
        """)
        conn.commit()
        conn.close()

    server = ThreadingHTTPServer((HOST, PORT), CoortxAPIHandler)
    log.info(f"Coortx API server starting on http://{HOST}:{PORT}")
    log.info(f"Data directory: {DATA_DIR}")
    log.info(f"Database: {DB_PATH}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down...")
        server.shutdown()


if __name__ == '__main__':
    main()
