#!/bin/bash
# Ralph Trades V3 - Restart All Services
# Usage: ssh dora "bash ~/live/ralph-trades-v3/scripts/restart_all.sh"

set -e

echo "Stopping all services..."
pkill -f 'python3 -m src.main' || true
pkill -f 'bun run src/index.ts' || true  
pkill -f 'next dev' || true

sleep 2

echo "Starting API..."
cd ~/live/ralph-trades-v3/api
DATABASE_URL='postgres://ralph:ralph_v3_secret@localhost:5432/ralph' \
  nohup ~/.bun/bin/bun run src/index.ts > /tmp/ralph-api.log 2>&1 &
API_PID=$!
echo "API started (PID: $API_PID)"

sleep 2

echo "Starting Dashboard..."
cd ~/live/ralph-trades-v3/dashboard
NEXT_PUBLIC_API_URL='http://69.30.247.103:4000' \
  nohup ~/.bun/bin/bun run dev > /tmp/ralph-dashboard.log 2>&1 &
DASH_PID=$!
echo "Dashboard started (PID: $DASH_PID)"

sleep 2

echo "Starting Engine..."
cd ~/live/ralph-trades-v3/engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph_v3_secret' \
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
echo "Dashboard: http://69.30.247.103:3000"
echo "API: http://69.30.247.103:4000"
