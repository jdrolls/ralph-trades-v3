#!/bin/bash
# Ralph Trades V3 - Deploy API Only
# Usage: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy-api.sh"
#
# Use this script when you've only changed API code (Hono routes, handlers).
# No build step required for Bun/TypeScript.

set -euo pipefail

echo "=== Deploying API ==="

cd ~/live/ralph-trades-v3/api

# systemd is the sole API process owner. This is required for multi-service
# rollback honesty: a deploy must not race Restart=always or create a second Bun.
echo "Stopping ralph-api.service..."
systemctl --user stop ralph-api.service
ARTIFACT_SHA="$(git -C ~/live/ralph-trades-v3 rev-parse HEAD)"
echo "Starting ralph-api.service..."
systemctl --user start ralph-api.service

sleep 2

# Verify
if systemctl --user is-active --quiet ralph-api.service \
  && curl -fsS http://localhost:4000/api/health > /dev/null; then
    if [ "$(git -C ~/live/ralph-trades-v3 rev-parse HEAD)" != "$ARTIFACT_SHA" ]; then
        echo "✗ Repository HEAD changed during API activation; refusing false artifact identity"
        exit 1
    fi
    MAIN_PID="$(systemctl --user show ralph-api.service -p MainPID --value)"
    printf 'artifact_sha=%s\nmain_pid=%s\n' "$ARTIFACT_SHA" "$MAIN_PID" > /tmp/ralph-api-artifact-state
    echo "✓ API deployed successfully on port 4000"
    echo "  URL: http://localhost:4000 (public via https://ralph.rhds.dev/api)"
    echo ""
    echo "Quick health check:"
    curl -s http://localhost:4000/api/stats | head -1
else
    echo "✗ API failed systemd/health verification"
    systemctl --user status ralph-api.service --no-pager || true
    exit 1
fi
