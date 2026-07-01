#!/bin/bash
# Ralph Trades V3 - Deploy Dashboard Only
# Usage: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh"
#
# Use this script when you've only changed dashboard code (React components, 
# pages, styles). It rebuilds and restarts the Next.js production server.

set -e

echo "=== Deploying Dashboard ==="

cd ~/live/ralph-trades-v3/dashboard

# Kill any existing dashboard processes
echo "Stopping existing dashboard..."
fuser -k 3000/tcp 2>/dev/null || true
pkill -f 'next-server' || true
pkill -f 'next dev' || true

sleep 2

# Build production bundle
echo "Building production bundle..."
~/.bun/bin/bun run build

# Start production server (bind to localhost — cloudflared tunnels via http://localhost:3000)
echo "Starting production server..."
# NEXT_PUBLIC_API_URL intentionally unset: the client bundle uses a relative
# base and the same-origin /api rewrite (next.config.js) proxies to the
# co-located API on localhost:4000 — host-agnostic, works behind the tunnel.
HOSTNAME='127.0.0.1' \
  nohup ~/.bun/bin/bun run start > /tmp/ralph-dashboard.log 2>&1 &

sleep 3

# Verify
if lsof -i :3000 > /dev/null 2>&1; then
    echo "✓ Dashboard deployed successfully on port 3000"
    echo "  URL: https://ralph.rhds.dev"
else
    echo "✗ Dashboard failed to start. Check /tmp/ralph-dashboard.log"
    tail -20 /tmp/ralph-dashboard.log
    exit 1
fi
