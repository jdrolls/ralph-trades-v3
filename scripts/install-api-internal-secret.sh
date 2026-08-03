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
#
# AFTER ANY ROTATION, also run scripts/sync-internal-secret-to-env.sh (#1100).
# This script provisions the secret into the api + dashboard UNITS only. FILE-env
# consumers — notably scripts/daily_digest.py, which runs from
# ralph-daily-digest.service whose only EnvironmentFile is engine/.env — read it
# from engine/.env instead, and a rotation that skips them silently degrades the
# digest's campaign block to "unavailable" while every liveness check stays green.
# `scripts/sync-internal-secret-to-env.sh --check` reports that drift.

set -euo pipefail

if [[ -z "${RALPH_API_INTERNAL_SECRET:-}" ]]; then
  echo "FATAL: RALPH_API_INTERNAL_SECRET env var is not set." >&2
  echo "       Generate one with: openssl rand -hex 32" >&2
  exit 1
fi

if [[ ! "$RALPH_API_INTERNAL_SECRET" =~ ^[[:xdigit:]]{32,}$ ]]; then
  echo "FATAL: RALPH_API_INTERNAL_SECRET must be 32+ hexadecimal characters." >&2
  exit 1
fi

SECRET="$RALPH_API_INTERNAL_SECRET"

{
printf '%s\n' "$SECRET"
cat <<'REMOTE'
set -euo pipefail
SECRET="${SECRET:?secret was not received over protected stdin}"
API_UNIT="$HOME/.config/systemd/user/ralph-api.service"
DASH_UNIT="$HOME/.config/systemd/user/ralph-dashboard.service"

for unit in "$API_UNIT" "$DASH_UNIT"; do
  if [[ ! -f "$unit" ]]; then
    echo "FATAL: $unit not found on dora." >&2
    exit 1
  fi

  # Remove legacy sed backups from older revisions; they contain bearer values.
  rm -f -- "$unit.bak" "$unit.bak2"

  if grep -q '^Environment=RALPH_API_INTERNAL_SECRET=' "$unit"; then
    # Replace existing line (rotation case)
    sed -i "s|^Environment=RALPH_API_INTERNAL_SECRET=.*|Environment=RALPH_API_INTERNAL_SECRET=$SECRET|" "$unit"
    echo "[$unit] rotated existing RALPH_API_INTERNAL_SECRET"
  else
    # Insert under [Service] block
    sed -i "/^\[Service\]/a Environment=RALPH_API_INTERNAL_SECRET=$SECRET" "$unit"
    echo "[$unit] inserted RALPH_API_INTERNAL_SECRET"
  fi
done

# API also needs NODE_ENV=production for the runtime guard to enforce
if ! grep -q '^Environment=NODE_ENV=production' "$API_UNIT"; then
  sed -i "/^\[Service\]/a Environment=NODE_ENV=production" "$API_UNIT"
  echo "[$API_UNIT] set NODE_ENV=production"
fi

systemctl --user daemon-reload

# Restart API first — ensures any window where one service has the new secret
# and the other doesn't, mutations 401 instead of going through unauthenticated.
echo "Restarting ralph-api..."
bash ~/live/ralph-trades-v3/scripts/deploy-api.sh

echo "Rebuilding + restarting ralph-dashboard..."
# Dashboard middleware reads the secret at request time, but the prebuild guard
# checks it at build time, so any future rebuild needs the env exported.
export PATH=$HOME/.bun/bin:$PATH
export RALPH_API_INTERNAL_SECRET="$SECRET"
bash ~/live/ralph-trades-v3/scripts/deploy-dashboard.sh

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
} | ssh ralph-live "bash -c 'IFS= read -r SECRET; export SECRET; exec bash -s'"

echo "✓ Deploy complete. Visit https://ralph.rhds.dev to confirm dashboard works end-to-end."
