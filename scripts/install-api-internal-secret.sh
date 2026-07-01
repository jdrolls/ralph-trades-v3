#!/usr/bin/env bash
# Issue #21 — install RALPH_API_INTERNAL_SECRET into ralph-api + ralph-dashboard
# user-systemd units on dora, reload, and restart both services in the correct
# order. Run from local machine; the script ssh's to dora.
#
# Usage:
#   RALPH_API_INTERNAL_SECRET=<32+ hex chars> ./scripts/install-api-internal-secret.sh
#
# Idempotent: if the same Environment= line already exists, the sed swap leaves
# the unit unchanged. Safe to re-run for rotations.

set -euo pipefail

if [[ -z "${RALPH_API_INTERNAL_SECRET:-}" ]]; then
  echo "FATAL: RALPH_API_INTERNAL_SECRET env var is not set." >&2
  echo "       Generate one with: openssl rand -hex 32" >&2
  exit 1
fi

if [[ ${#RALPH_API_INTERNAL_SECRET} -lt 32 ]]; then
  echo "FATAL: RALPH_API_INTERNAL_SECRET is ${#RALPH_API_INTERNAL_SECRET} chars; must be >= 32." >&2
  exit 1
fi

SECRET="$RALPH_API_INTERNAL_SECRET"

ssh ralph-live bash -s -- "$SECRET" <<'REMOTE'
set -euo pipefail
SECRET="$1"
API_UNIT="$HOME/.config/systemd/user/ralph-api.service"
DASH_UNIT="$HOME/.config/systemd/user/ralph-dashboard.service"

for unit in "$API_UNIT" "$DASH_UNIT"; do
  if [[ ! -f "$unit" ]]; then
    echo "FATAL: $unit not found on dora." >&2
    exit 1
  fi

  if grep -q '^Environment=RALPH_API_INTERNAL_SECRET=' "$unit"; then
    # Replace existing line (rotation case)
    sed -i.bak "s|^Environment=RALPH_API_INTERNAL_SECRET=.*|Environment=RALPH_API_INTERNAL_SECRET=$SECRET|" "$unit"
    echo "[$unit] rotated existing RALPH_API_INTERNAL_SECRET"
  else
    # Insert under [Service] block
    sed -i.bak "/^\[Service\]/a Environment=RALPH_API_INTERNAL_SECRET=$SECRET" "$unit"
    echo "[$unit] inserted RALPH_API_INTERNAL_SECRET"
  fi
done

# API also needs NODE_ENV=production for the runtime guard to enforce
if ! grep -q '^Environment=NODE_ENV=production' "$API_UNIT"; then
  sed -i.bak2 "/^\[Service\]/a Environment=NODE_ENV=production" "$API_UNIT"
  echo "[$API_UNIT] set NODE_ENV=production"
fi

systemctl --user daemon-reload

# Restart API first — ensures any window where one service has the new secret
# and the other doesn't, mutations 401 instead of going through unauthenticated.
echo "Restarting ralph-api..."
systemctl --user restart ralph-api
sleep 2
systemctl --user is-active ralph-api || { echo "ralph-api did not come back active"; journalctl --user -u ralph-api -n 30 --no-pager; exit 1; }

echo "Rebuilding + restarting ralph-dashboard..."
# Dashboard middleware reads the secret at request time, but the prebuild guard
# checks it at build time, so any future rebuild needs the env exported.
export PATH=$HOME/.bun/bin:$PATH
export RALPH_API_INTERNAL_SECRET="$SECRET"
cd ~/live/ralph-trades-v3/dashboard
bun run build >/tmp/ralph-dashboard-build.log 2>&1 || { echo "dashboard build failed"; tail -50 /tmp/ralph-dashboard-build.log; exit 1; }
systemctl --user restart ralph-dashboard
sleep 2
systemctl --user is-active ralph-dashboard || { echo "ralph-dashboard did not come back active"; journalctl --user -u ralph-dashboard -n 30 --no-pager; exit 1; }

# Verification probes (run from inside dora — port 4000 is UFW-blocked from outside)
echo
echo "── Verification ──────────────────────────────────────────────"
echo -n "GET  /api/health (expect 200):  "
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:4000/api/health

echo -n "POST /api/engine/mode no auth (expect 401):  "
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:4000/api/engine/mode -H 'content-type: application/json' -d '{}'

echo -n "POST /api/engine/mode bogus bearer (expect 401):  "
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:4000/api/engine/mode -H 'authorization: Bearer wrong' -H 'content-type: application/json' -d '{}'

echo
echo "Dashboard should reach API normally — check ralph.rhds.dev"
REMOTE

echo "✓ Deploy complete. Visit https://ralph.rhds.dev to confirm dashboard works end-to-end."
