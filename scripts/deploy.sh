#!/bin/bash
# Ralph Trades V3 - One-command deployment
# Usage: ./scripts/deploy.sh [api|dashboard|all|status]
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

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Deploy API
deploy_api() {
    log_info "Deploying API..."
    bash "$PROJECT_DIR/scripts/deploy-api.sh"
}

# Deploy Dashboard
deploy_dashboard() {
    log_info "Deploying Dashboard..."
    # One canonical lifecycle: systemd stop -> complete build -> systemd start.
    # Never duplicate process ownership in this aggregate entrypoint.
    bash "$PROJECT_DIR/scripts/deploy-dashboard.sh"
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
    if systemctl --user is-active --quiet ralph-dashboard.service \
       && curl -fsS http://localhost:3000/deploy-health > /dev/null 2>&1; then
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
