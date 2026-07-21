#!/usr/bin/env bash
# =============================================================================
# Coortx Core — Install Script
# =============================================================================
# Sets up the development environment and data directories.
# Idempotent: safe to run multiple times.
# Works on macOS and Linux.
# =============================================================================
set -e

# --- Colors ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # No Color

info()    { echo -e "${BLUE}ℹ${NC}  $1"; }
success() { echo -e "${GREEN}✓${NC}  $1"; }
warn()    { echo -e "${YELLOW}⚠${NC}  $1"; }
error()   { echo -e "${RED}✗${NC}  $1"; exit 1; }
header()  { echo -e "\n${BOLD}${CYAN}$1${NC}"; }

# --- Resolve project root (parent of scripts/) ---
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

header "🧠 Coortx Core — Installation"
echo ""

# =============================================================================
# Step 1: Check Python 3.12+
# =============================================================================
header "Checking Python version..."

# Try python3 first, then python
PYTHON=""
for cmd in python3 python; do
    if command -v "$cmd" &>/dev/null; then
        version=$("$cmd" --version 2>&1 | grep -oE '[0-9]+\.[0-9]+')
        major=$(echo "$version" | cut -d. -f1)
        minor=$(echo "$version" | cut -d. -f2)
        if [ "$major" -ge 3 ] && [ "$minor" -ge 12 ]; then
            PYTHON="$cmd"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    error "Python 3.12+ is required but not found. Please install Python 3.12 or later."
fi

success "Found $($PYTHON --version) at $(which "$PYTHON")"

# =============================================================================
# Step 2: Create virtual environment
# =============================================================================
header "Setting up virtual environment..."

VENV_DIR="$PROJECT_ROOT/.venv"

if [ -d "$VENV_DIR" ]; then
    info "Virtual environment already exists at .venv/"
else
    "$PYTHON" -m venv "$VENV_DIR"
    success "Created virtual environment at .venv/"
fi

# Activate for subsequent steps
source "$VENV_DIR/bin/activate"
success "Activated .venv ($(python3 --version))"

# =============================================================================
# Step 3: Create data directory
# =============================================================================
header "Setting up data directory..."

DATA_DIR="${COORTX_DATA_DIR:-$HOME/.coortx}"

# Create main data directory
mkdir -p "$DATA_DIR"
info "Data directory: $DATA_DIR"

# Create required subdirectories
SUBDIRS=("sessions" "telemetry" "telemetry/screens" "logs")

for dir in "${SUBDIRS[@]}"; do
    if [ ! -d "$DATA_DIR/$dir" ]; then
        mkdir -p "$DATA_DIR/$dir"
        success "Created $DATA_DIR/$dir"
    else
        info "Already exists: $DATA_DIR/$dir"
    fi
done

# =============================================================================
# Step 4: Copy .env.example → .env
# =============================================================================
header "Checking environment config..."

ENV_FILE="$PROJECT_ROOT/.env"
ENV_EXAMPLE="$PROJECT_ROOT/.env.example"

if [ -f "$ENV_FILE" ]; then
    info ".env already exists — skipping copy"
else
    if [ -f "$ENV_EXAMPLE" ]; then
        cp "$ENV_EXAMPLE" "$ENV_FILE"
        success "Copied .env.example → .env"
    else
        warn ".env.example not found — skipping"
    fi
fi

# =============================================================================
# Step 5: Initialize SQLite databases
# =============================================================================
header "Initializing databases..."

# Run a quick Python script that imports and runs schema setup
python3 -c "
import sys, os
sys.path.insert(0, '$PROJECT_ROOT')
os.environ.setdefault('COORTX_DATA_DIR', '$DATA_DIR')

# Initialize the main coortx.db with shared tables
import sqlite3

db_path = os.path.join('$DATA_DIR', 'coortx.db')
conn = sqlite3.connect(db_path)
conn.execute('PRAGMA journal_mode=WAL')

# Import and ensure shared schema tables
from storage.schema import ensure
ensure(conn)

# Create the events table (from event_ledger)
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

# Create the memory_packets table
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

conn.commit()
conn.close()

# Initialize the search.db FTS5 index
search_db_path = os.path.join('$DATA_DIR', 'search.db')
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
        tokenize='porter unicode61'
    )
''')
sconn.commit()
sconn.close()

print('  Databases initialized successfully')
" 2>&1 | while IFS= read -r line; do echo -e "${GREEN}✓${NC}  $line"; done

# =============================================================================
# Done!
# =============================================================================
echo ""
header "🎉 Installation complete!"
echo ""
echo -e "  ${BOLD}Next steps:${NC}"
echo ""
echo -e "  ${CYAN}1.${NC} Review and customize ${BOLD}.env${NC} if needed"
echo -e "  ${CYAN}2.${NC} Start Coortx:  ${BOLD}./scripts/start.sh${NC}"
echo -e "  ${CYAN}3.${NC} Try demo mode:  ${BOLD}./scripts/demo.sh${NC}"
echo ""
echo -e "  ${BOLD}Data directory:${NC} $DATA_DIR"
echo -e "  ${BOLD}API server:${NC}     http://127.0.0.1:${COORTX_PORT:-7790}"
echo ""
echo -e "  ${YELLOW}Note:${NC} On macOS, screen capture requires Screen Recording"
echo -e "  permission in System Settings → Privacy & Security."
echo ""
