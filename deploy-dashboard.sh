#!/bin/bash
# Ralph Trades V3 - Deploy Dashboard Only
# Usage: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh"
#
# Use this script when you've only changed dashboard code (React components, 
# pages, styles). It rebuilds and restarts the Next.js production server.

set -euo pipefail

echo "=== Deploying Dashboard ==="

cd ~/live/ralph-trades-v3/dashboard

# systemd is the sole dashboard process owner. Stop it before replacing .next
# so Restart=always cannot race the build or create a second server.
echo "Stopping ralph-dashboard.service..."
systemctl --user stop ralph-dashboard.service

# Build production bundle. The dashboard middleware server-injects both API
# credentials, so the build-time guard needs the scoped read secret too.
API_INTERNAL_SECRET="$(grep -oE '^Environment=RALPH_API_INTERNAL_SECRET=.*' "$HOME/.config/systemd/user/ralph-dashboard.service" | head -1 | cut -d= -f3-)"
FINDSTRATEGY_READ_SECRET="$(grep -oE '^Environment=RALPH_FINDSTRATEGY_READ_SECRET=.*' "$HOME/.config/systemd/user/ralph-dashboard.service" | head -1 | cut -d= -f3-)"
if [[ ${#API_INTERNAL_SECRET} -lt 32 || ${#FINDSTRATEGY_READ_SECRET} -lt 32 ]]; then
  echo "✗ dashboard API credentials are missing or weak in ralph-dashboard.service"
  exit 1
fi
export RALPH_API_INTERNAL_SECRET="$API_INTERNAL_SECRET"
export RALPH_FINDSTRATEGY_READ_SECRET="$FINDSTRATEGY_READ_SECRET"
echo "Building production bundle..."
ARTIFACT_SHA="$(git -C ~/live/ralph-trades-v3 rev-parse HEAD)"
~/.bun/bin/bun run build

# Bind the runtime health response to the exact git artifact that produced the
# completed build. Refuse a concurrent checkout move rather than mislabeling
# output built from one tree with a later HEAD.
if [ "$(git -C ~/live/ralph-trades-v3 rev-parse HEAD)" != "$ARTIFACT_SHA" ]; then
  echo "✗ Repository HEAD changed during dashboard build; refusing to activate mislabeled artifact"
  exit 1
fi
printf '%s\n' "$ARTIFACT_SHA" > .next/ralph-artifact-sha

# Start only through the user unit (which owns bind address, logs, and restart
# policy). Never launch an unmanaged dashboard process from this script.
echo "Starting ralph-dashboard.service..."
systemctl --user start ralph-dashboard.service

sleep 3

# Verify both ownership/running state and the dashboard-local unauthenticated
# endpoint. Root is auth-protected and is not a valid deploy health probe.
if systemctl --user is-active --quiet ralph-dashboard.service \
  && curl -fsS http://localhost:3000/deploy-health > /dev/null; then
    echo "✓ Dashboard deployed successfully on port 3000"
    echo "  URL: https://ralph.rhds.dev"
else
    echo "✗ Dashboard failed systemd/health verification"
    systemctl --user status ralph-dashboard.service --no-pager || true
    exit 1
fi
