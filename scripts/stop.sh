#!/usr/bin/env bash
# =============================================================================
# Coortx Core — Stop Script
# =============================================================================
# Gracefully stops all running Coortx processes using saved PIDs.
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
DATA_DIR="${COORTX_DATA_DIR:-$HOME/.coortx}"
PID_FILE="$DATA_DIR/coortx.pid"

header "🧠 Coortx Core — Stopping Services"
echo ""

# =============================================================================
# Check PID file
# =============================================================================

if [ ! -f "$PID_FILE" ]; then
    warn "No PID file found at $PID_FILE"
    info "Coortx may not be running, or was started without the start script."
    echo ""
    
    # Attempt to find and kill any stray coortx python processes
    info "Searching for stray Coortx processes..."
    STRAY_PIDS=$(pgrep -f "coortx" 2>/dev/null || true)
    if [ -n "$STRAY_PIDS" ]; then
        warn "Found possible Coortx processes: $STRAY_PIDS"
        echo -e "  Run ${CYAN}kill $STRAY_PIDS${NC} to terminate them manually."
    else
        info "No Coortx processes found."
    fi
    exit 0
fi

# =============================================================================
# Stop processes
# =============================================================================

STOPPED=0
FAILED=0

while IFS= read -r entry; do
    [ -z "$entry" ] && continue
    
    name="${entry%%:*}"
    pid="${entry##*:}"
    
    if kill -0 "$pid" 2>/dev/null; then
        # Process exists — send SIGTERM for graceful shutdown
        kill -TERM "$pid" 2>/dev/null
        
        # Wait up to 5 seconds for graceful exit
        for i in {1..10}; do
            if ! kill -0 "$pid" 2>/dev/null; then
                break
            fi
            sleep 0.5
        done
        
        # Check if it actually stopped
        if kill -0 "$pid" 2>/dev/null; then
            warn "$name (PID $pid) didn't stop gracefully — sending SIGKILL"
            kill -9 "$pid" 2>/dev/null || true
            FAILED=$((FAILED + 1))
        else
            success "Stopped $name (PID $pid)"
            STOPPED=$((STOPPED + 1))
        fi
    else
        info "$name (PID $pid) — already stopped"
        STOPPED=$((STOPPED + 1))
    fi
done < "$PID_FILE"

# =============================================================================
# Cleanup
# =============================================================================

rm -f "$PID_FILE"
success "Removed PID file"

# =============================================================================
# Summary
# =============================================================================
echo ""
if [ "$FAILED" -eq 0 ]; then
    header "✅ All Coortx services stopped"
else
    header "⚠️  Stopped with warnings"
    warn "$FAILED process(es) required SIGKILL"
fi
echo ""
