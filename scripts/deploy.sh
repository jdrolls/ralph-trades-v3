#!/bin/bash
# Ralph Trades V3 - One-command deployment
# Usage: ./scripts/deploy.sh [api|dashboard|all|status] [-f|--force]
#
# Options:
#   -f, --force   Force rebuild dashboard even if no src changes detected
#
# This script handles:
# - PATH setup for bun (avoids "command not found")
# - Graceful process termination
# - Build step for dashboard
# - Health checks after startup
#
# Run from VPS: bash ~/live/ralph-trades-v3/scripts/deploy.sh all

set -e

# Ensure bun is in PATH (critical for SSH sessions)
# The administrator user has bun in /home/administrator/.bun/bin
export PATH="/home/administrator/.bun/bin:$HOME/.bun/bin:$PATH"

# Project root
PROJECT_DIR="$HOME/live/ralph-trades-v3"
cd "$PROJECT_DIR"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Check for force flag
FORCE_BUILD=0
for arg in "$@"; do
    if [ "$arg" = "-f" ] || [ "$arg" = "--force" ]; then
        FORCE_BUILD=1
    fi
done

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Deploy API
deploy_api() {
    log_info "Deploying API..."
    
    # Kill existing API process
    pkill -f 'bun.*api/src/index.ts' 2>/dev/null || true
    sleep 2
    
    # Check if port is still in use
    if lsof -i :4000 | grep -q LISTEN; then
        log_warn "Port 4000 still in use, force killing..."
        lsof -i :4000 | grep LISTEN | awk '{print $2}' | xargs kill -9 2>/dev/null || true
        sleep 2
    fi
    
    # Start API
    cd "$PROJECT_DIR/api"
    nohup bun run src/index.ts > /tmp/api.log 2>&1 &
    
    # Wait for startup
    sleep 3
    
    # Health check
    if curl -sf http://localhost:4000/api/engine/status > /dev/null 2>&1; then
        log_info "API: ✓ Running on port 4000"
    else
        log_error "API: ✗ Failed to start"
        log_error "Check logs: tail -50 /tmp/api.log"
        return 1
    fi
}

# Deploy Dashboard
deploy_dashboard() {
    log_info "Deploying Dashboard..."
    
    # Kill existing dashboard process
    pkill -f 'next-server' 2>/dev/null || true
    sleep 2
    
    cd "$PROJECT_DIR/dashboard"
    
    # Check if build is needed (src files newer than .next) or force flag
    if [ "$FORCE_BUILD" = "1" ]; then
        log_info "Force rebuild requested..."
        rm -rf .next
        bun run build
    elif [ ! -d ".next" ] || [ -n "$(find src -newer .next -type f 2>/dev/null | head -1)" ]; then
        log_info "Building dashboard (this takes ~2 min)..."
        bun run build
    else
        log_info "Using existing build (no src changes detected)"
    fi
    
    # Start dashboard
    nohup bun run start > /tmp/dashboard.log 2>&1 &
    
    # Wait for startup
    sleep 4
    
    # Health check
    if curl -sf http://localhost:3000 > /dev/null 2>&1; then
        log_info "Dashboard: ✓ Running on port 3000"
    else
        log_error "Dashboard: ✗ Failed to start"
        log_error "Check logs: tail -50 /tmp/dashboard.log"
        return 1
    fi
}

# Show status
show_status() {
    echo ""
    log_info "=== Service Status ==="
    
    # API
    if curl -sf http://localhost:4000/api/engine/status > /dev/null 2>&1; then
        API_MODE=$(curl -s http://localhost:4000/api/engine/status | grep -o '"mode":"[^"]*"' | cut -d'"' -f4)
        echo -e "  API:       ${GREEN}✓ Running${NC} (mode: $API_MODE)"
    else
        echo -e "  API:       ${RED}✗ Not running${NC}"
    fi
    
    # Dashboard
    if curl -sf http://localhost:3000 > /dev/null 2>&1; then
        echo -e "  Dashboard: ${GREEN}✓ Running${NC}"
    else
        echo -e "  Dashboard: ${RED}✗ Not running${NC}"
    fi
    
    # Engine
    if pgrep -f 'coordinator' > /dev/null 2>&1; then
        WORKERS=$(pgrep -f 'src.main' | wc -l)
        echo -e "  Engine:    ${GREEN}✓ Running${NC} ($WORKERS workers)"
    else
        echo -e "  Engine:    ${YELLOW}○ Not running${NC}"
    fi
    
    echo ""
}

# Main
case "${1:-status}" in
    api)
        deploy_api
        ;;
    dashboard)
        deploy_dashboard
        ;;
    all)
        deploy_api
        deploy_dashboard
        show_status
        ;;
    status)
        show_status
        ;;
    *)
        echo "Usage: $0 [api|dashboard|all|status]"
        echo ""
        echo "  api       - Deploy API only"
        echo "  dashboard - Deploy Dashboard only (includes build)"
        echo "  all       - Deploy both API and Dashboard"
        echo "  status    - Show current service status"
        exit 1
        ;;
esac
