#!/usr/bin/env bash
# =============================================================================
# Coortx Core — Start Script
# =============================================================================
# Starts the capture daemons and API server.
# Saves PIDs for the stop script.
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
DATA_DIR="${COORTX_DATA_DIR:-$HOME/.coortx}"
PORT="${COORTX_PORT:-7790}"
PID_FILE="$DATA_DIR/coortx.pid"
LOG_DIR="$DATA_DIR/logs"

header "🧠 Coortx Core — Starting Services"
echo ""

# =============================================================================
# Pre-flight checks
# =============================================================================

# Check venv exists
if [ ! -d "$VENV_DIR" ]; then
    error "Virtual environment not found. Run ./scripts/install.sh first."
fi

# Check if already running
if [ -f "$PID_FILE" ]; then
    warn "PID file exists at $PID_FILE"
    warn "Coortx may already be running. Use ./scripts/stop.sh to stop it first."
    echo ""
    read -p "  Continue anyway? [y/N] " -n 1 -r
    echo ""
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
fi

# Activate venv
source "$VENV_DIR/bin/activate"

# Ensure log directory exists
mkdir -p "$LOG_DIR"

# Export data dir for child processes
export COORTX_DATA_DIR="$DATA_DIR"
export COORTX_PORT="$PORT"
export PYTHONPATH="$PROJECT_ROOT:$PYTHONPATH"

# Initialize PID tracking
PIDS=()

# =============================================================================
# Start Segment Watcher
# =============================================================================
header "Starting segment watcher..."

python3 -m capture.segment_watcher >> "$LOG_DIR/segment_watcher.log" 2>&1 &
SW_PID=$!
PIDS+=("segment_watcher:$SW_PID")
success "Segment watcher started (PID: $SW_PID)"

# =============================================================================
# Start Screen Capture
# =============================================================================
header "Starting screen capture daemon..."

if [[ "$OSTYPE" == "darwin"* ]]; then
    info "macOS detected — Screen Recording permission required"
    info "Grant access in: System Settings → Privacy & Security → Screen Recording"
fi

python3 -m capture.screen_capture >> "$LOG_DIR/screen_capture.log" 2>&1 &
SC_PID=$!
PIDS+=("screen_capture:$SC_PID")
success "Screen capture started (PID: $SC_PID)"

# =============================================================================
# Start API Server
# =============================================================================
header "Starting API server on port $PORT..."

python3 -m api.server >> "$LOG_DIR/api_server.log" 2>&1 &
API_PID=$!
PIDS+=("api_server:$API_PID")
success "API server started (PID: $API_PID)"

# Wait a moment to confirm processes are still alive
sleep 1

FAILED=0
for entry in "${PIDS[@]}"; do
    name="${entry%%:*}"
    pid="${entry##*:}"
    if ! kill -0 "$pid" 2>/dev/null; then
        echo -e "  ${RED}✗${NC}  $name (PID $pid) exited immediately — check $LOG_DIR/${name}.log"
        FAILED=1
    fi
done

if [ "$FAILED" -eq 1 ]; then
    warn "Some processes failed to start. Check logs in $LOG_DIR/"
fi

# =============================================================================
# Save PID file
# =============================================================================

# Write PIDs to file for stop script
: > "$PID_FILE"
for entry in "${PIDS[@]}"; do
    echo "$entry" >> "$PID_FILE"
done

success "PIDs saved to $PID_FILE"

# =============================================================================
# Status summary
# =============================================================================
echo ""
header "✅ Coortx Core is running"
echo ""
echo -e "  ${BOLD}Services:${NC}"
for entry in "${PIDS[@]}"; do
    name="${entry%%:*}"
    pid="${entry##*:}"
    echo -e "    ${GREEN}●${NC} $name (PID: $pid)"
done
echo ""
echo -e "  ${BOLD}API:${NC}     http://127.0.0.1:$PORT/api/status"
echo -e "  ${BOLD}Logs:${NC}    $LOG_DIR/"
echo -e "  ${BOLD}Data:${NC}    $DATA_DIR/"
echo ""
echo -e "  ${BOLD}Stop:${NC}    ${CYAN}./scripts/stop.sh${NC}"
echo ""
