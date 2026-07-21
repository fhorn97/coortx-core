#!/usr/bin/env bash
# =============================================================================
# Coortx Core — Demo Mode
# =============================================================================
# Runs the API server with synthetic fixture data in a temp directory.
# No capture daemons — just the API server with pre-loaded data.
# On exit (Ctrl+C), cleans up the temp directory.
# =============================================================================
set -e

# --- Colors ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

info()    { echo -e "${BLUE}ℹ${NC}  $1"; }
success() { echo -e "${GREEN}✓${NC}  $1"; }
warn()    { echo -e "${YELLOW}⚠${NC}  $1"; }
error()   { echo -e "${RED}✗${NC}  $1"; exit 1; }
header()  { echo -e "\n${BOLD}${CYAN}$1${NC}"; }

# --- Resolve paths ---
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$PROJECT_ROOT/.venv"
FIXTURES_DIR="$PROJECT_ROOT/fixtures"
PORT="${COORTX_PORT:-7790}"

# =============================================================================
# Create temp data directory
# =============================================================================

DEMO_DIR=$(mktemp -d "${TMPDIR:-/tmp}/coortx-demo.XXXXXX")

# Cleanup on exit (SIGINT, SIGTERM, EXIT)
cleanup() {
    echo ""
    info "Shutting down demo server..."
    if [ -n "$API_PID" ] && kill -0 "$API_PID" 2>/dev/null; then
        kill -TERM "$API_PID" 2>/dev/null || true
        wait "$API_PID" 2>/dev/null || true
    fi
    info "Cleaning up temp directory: $DEMO_DIR"
    rm -rf "$DEMO_DIR"
    success "Demo cleanup complete"
    echo ""
}
trap cleanup EXIT INT TERM

header "🧪 Coortx Core — Demo Mode"
echo ""

# =============================================================================
# Pre-flight checks
# =============================================================================

if [ ! -d "$VENV_DIR" ]; then
    error "Virtual environment not found. Run ./scripts/install.sh first."
fi

if [ ! -d "$FIXTURES_DIR" ]; then
    error "Fixtures directory not found at $FIXTURES_DIR"
fi

# =============================================================================
# Set up demo data directory
# =============================================================================
header "Setting up demo environment..."

# Create required subdirectories
mkdir -p "$DEMO_DIR/sessions"
mkdir -p "$DEMO_DIR/telemetry/screens"
mkdir -p "$DEMO_DIR/logs"

# Copy fixture files
if [ -f "$FIXTURES_DIR/demo_sessions.jsonl" ]; then
    cp "$FIXTURES_DIR/demo_sessions.jsonl" "$DEMO_DIR/sessions/demo_session.jsonl"
    success "Loaded demo sessions"
fi

if [ -f "$FIXTURES_DIR/demo_captures.json" ]; then
    cp "$FIXTURES_DIR/demo_captures.json" "$DEMO_DIR/telemetry/captures.json"
    success "Loaded demo captures"
fi

if [ -f "$FIXTURES_DIR/demo_memory_packet.json" ]; then
    cp "$FIXTURES_DIR/demo_memory_packet.json" "$DEMO_DIR/memory_packet_demo.json"
    success "Loaded demo memory packet"
fi

# =============================================================================
# Initialize database with fixture data
# =============================================================================
header "Initializing demo database..."

# Activate venv
source "$VENV_DIR/bin/activate"

# Set environment for demo
export COORTX_DATA_DIR="$DEMO_DIR"
export COORTX_PORT="$PORT"
export PYTHONPATH="$PROJECT_ROOT:$PYTHONPATH"

# Initialize DB and load fixture events
python3 -c "
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, '$PROJECT_ROOT')
os.environ['COORTX_DATA_DIR'] = '$DEMO_DIR'

# Create main database
db_path = os.path.join('$DEMO_DIR', 'coortx.db')
conn = sqlite3.connect(db_path)
conn.execute('PRAGMA journal_mode=WAL')

# Create schema
from storage.schema import ensure
ensure(conn)

# Create events table
conn.executescript('''
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  timestamp REAL NOT NULL,
  source TEXT NOT NULL,
  event_type TEXT NOT NULL,
  entity_type TEXT,
  entity_id TEXT,
  project TEXT,
  desktop TEXT,
  title TEXT,
  summary TEXT,
  raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity_type, entity_id);
''')

# Create memory_packets table
conn.executescript('''
CREATE TABLE IF NOT EXISTS memory_packets (
    id              INTEGER PRIMARY KEY,
    created_at      REAL,
    name            TEXT,
    theme           TEXT,
    desktop         INTEGER,
    time_start      REAL,
    time_end        REAL,
    session_sids    TEXT,
    tab_workspace_id INTEGER,
    capture_range   TEXT,
    shell_context   TEXT,
    open_questions  TEXT,
    decision_gate_ids TEXT,
    reentry_summary TEXT,
    safe_to_close   INTEGER DEFAULT 0,
    restored_at     REAL,
    cover_frame     TEXT
);
CREATE INDEX IF NOT EXISTS idx_packets_created ON memory_packets(created_at);
CREATE INDEX IF NOT EXISTS idx_packets_desktop ON memory_packets(desktop);
''')

# Load events from fixture JSONL
events_file = os.path.join('$FIXTURES_DIR', 'demo_events.jsonl')
if os.path.exists(events_file):
    count = 0
    with open(events_file) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                conn.execute(
                    '''INSERT INTO events (timestamp, source, event_type, entity_type,
                       entity_id, project, desktop, title, summary, raw_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (ev.get('timestamp', time.time()),
                     ev.get('source', 'demo'),
                     ev.get('event_type', 'unknown'),
                     ev.get('entity_type'),
                     ev.get('entity_id'),
                     ev.get('project'),
                     ev.get('desktop'),
                     ev.get('title'),
                     ev.get('summary'),
                     json.dumps(ev.get('raw')) if ev.get('raw') else None)
                )
                count += 1
            except (json.JSONDecodeError, Exception) as e:
                pass
    conn.commit()
    print(f'  Loaded {count} events from fixtures')

# Load captures from fixture JSON
captures_file = os.path.join('$FIXTURES_DIR', 'demo_captures.json')
if os.path.exists(captures_file):
    with open(captures_file) as f:
        captures = json.loads(f.read())
    count = 0
    # Handle both list format and dict with 'captures' key
    if isinstance(captures, dict):
        captures = captures.get('captures', [])
    for cap in captures:
        try:
            conn.execute(
                '''INSERT OR IGNORE INTO screen_captures
                   (timestamp, filename, app, window_title, ocr_text)
                   VALUES (?, ?, ?, ?, ?)''',
                (cap.get('timestamp', time.time()),
                 cap.get('filename', f'demo_{count}.jpg'),
                 cap.get('app'),
                 cap.get('window_title'),
                 cap.get('ocr_text'))
            )
            count += 1
        except Exception:
            pass
    conn.commit()
    print(f'  Loaded {count} screen captures from fixtures')

# Load demo memory packet
packet_file = os.path.join('$FIXTURES_DIR', 'demo_memory_packet.json')
if os.path.exists(packet_file):
    with open(packet_file) as f:
        pkt = json.loads(f.read())
    tr = pkt.get('time_range', {})
    conn.execute(
        '''INSERT INTO memory_packets
           (created_at, name, time_start, time_end, reentry_summary, session_sids)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (pkt.get('created_at', time.time()),
         pkt.get('title', 'Demo Packet'),
         tr.get('start'),
         tr.get('end'),
         pkt.get('summary'),
         json.dumps(pkt.get('sessions', [])))
    )
    conn.commit()
    print('  Loaded demo memory packet')

conn.close()

# Create search.db with FTS5 for demo
search_db_path = os.path.join('$DEMO_DIR', 'search.db')
sconn = sqlite3.connect(search_db_path)
sconn.execute('PRAGMA journal_mode=WAL')
sconn.execute('''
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
''')
sconn.execute('''
    CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
        sid UNINDEXED, title, content, source,
        content=sessions, content_rowid=rowid,
        tokenize=\"porter unicode61\"
    )
''')

# Index demo sessions into FTS
sessions_file = os.path.join('$FIXTURES_DIR', 'demo_sessions.jsonl')
if os.path.exists(sessions_file):
    messages = []
    with open(sessions_file) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                messages.append(msg)
            except json.JSONDecodeError:
                pass
    
    # Group by session_id
    from collections import defaultdict
    sessions = defaultdict(list)
    for msg in messages:
        sid = msg.get('session_id', 'unknown')
        sessions[sid].append(msg.get('content', ''))
    
    for sid, contents in sessions.items():
        full_text = ' '.join(contents)
        title = contents[0][:80] if contents else 'Untitled'
        sconn.execute(
            'INSERT OR REPLACE INTO sessions (sid, path, title, source, mtime, indexed_at, msg_count) VALUES (?,?,?,?,?,?,?)',
            (sid, f'$DEMO_DIR/sessions/demo_session.jsonl', title, 'demo', time.time(), time.time(), len(contents))
        )
        # Insert into FTS
        sconn.execute(
            'INSERT INTO sessions_fts (sid, title, content, source) VALUES (?,?,?,?)',
            (sid, title, full_text, 'demo')
        )
    sconn.commit()
    print(f'  Indexed {len(sessions)} sessions into FTS5 search')

sconn.close()
print('  Demo database ready')
" 2>&1 | while IFS= read -r line; do echo -e "${GREEN}✓${NC} $line"; done

# =============================================================================
# Start API server (foreground, no daemons)
# =============================================================================
echo ""
header "🚀 Starting demo API server..."
echo ""
echo -e "  ${BOLD}Demo mode is running with synthetic data${NC}"
echo ""
echo -e "  ${BOLD}API:${NC}      http://127.0.0.1:$PORT"
echo -e "  ${BOLD}Events:${NC}   http://127.0.0.1:$PORT/api/events"
echo -e "  ${BOLD}Search:${NC}   http://127.0.0.1:$PORT/api/search?q=auth"
echo -e "  ${BOLD}Rewind:${NC}   http://127.0.0.1:$PORT/api/rewind?hours_back=2"
echo -e "  ${BOLD}Status:${NC}   http://127.0.0.1:$PORT/api/status"
echo ""
echo -e "  ${YELLOW}Press Ctrl+C to stop and clean up${NC}"
echo ""

# Run API server in foreground (cleanup trap handles Ctrl+C)
python3 -m api.server &
API_PID=$!
wait "$API_PID"
