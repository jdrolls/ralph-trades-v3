#!/bin/bash
# Ralph Trades V3 - Restart All Services
# Usage: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/restart_all.sh"

set -e

echo "Stopping all services..."
# Legacy engine restart remains outside systemd; API and dashboard must always
# use their canonical systemd-owned deploy scripts.
# Kill coordinator processes before starting — prevents zombie accumulation on repeated runs.
pkill -f 'src.coordinator' || true
pkill -f 'python3 -m src.main' || true

sleep 2

echo "Starting API..."
bash ~/live/ralph-trades-v3/scripts/deploy-api.sh

sleep 2

echo "Starting Dashboard..."
bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh

sleep 2

echo "Starting Engine..."
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' \
  nohup python3 -m src.main > /tmp/ralph-engine.log 2>&1 &
ENGINE_PID=$!
echo "Engine started (PID: $ENGINE_PID)"

sleep 3

echo ""
echo "=== STATUS ==="
ps aux | grep -E '(python3 -m src.main|bun run)' | grep -v grep
echo ""
echo "=== STATS ==="
curl -s http://localhost:4000/api/stats | python3 -m json.tool
echo ""
echo "All services started successfully!"
echo "Dashboard: https://ralph.rhds.dev"
echo "API: http://localhost:4000 (public via https://ralph.rhds.dev/api)"
