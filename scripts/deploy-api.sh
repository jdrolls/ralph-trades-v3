#!/bin/bash
# Ralph Trades V3 - Deploy API Only
# Usage: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy-api.sh"
#
# Use this script when you've only changed API code (Hono routes, handlers).
# No build step required for Bun/TypeScript.

set -e

echo "=== Deploying API ==="

cd ~/live/ralph-trades-v3/api

# Kill any existing API processes
echo "Stopping existing API..."
fuser -k 4000/tcp 2>/dev/null || true
pkill -f 'bun run src/index.ts' || true

sleep 2

# Start API server
echo "Starting API server..."
DATABASE_URL='postgres://ralph:ralph@localhost:5432/ralph' \
  nohup ~/.bun/bin/bun run src/index.ts > /tmp/ralph-api.log 2>&1 &

sleep 2

# Verify
if lsof -i :4000 > /dev/null 2>&1; then
    echo "✓ API deployed successfully on port 4000"
    echo "  URL: http://localhost:4000 (public via https://ralph.rhds.dev/api)"
    echo ""
    echo "Quick health check:"
    curl -s http://localhost:4000/api/stats | head -1
else
    echo "✗ API failed to start. Check /tmp/ralph-api.log"
    tail -20 /tmp/ralph-api.log
    exit 1
fi
