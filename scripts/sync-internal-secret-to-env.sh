#!/usr/bin/env bash
# Issue #1100 — mirror RALPH_API_INTERNAL_SECRET from the ralph-api systemd unit
# into engine/.env on ralph-live, so FILE-env consumers can reach the campaign API.
#
# Why this exists
# ---------------
# scripts/install-api-internal-secret.sh provisions the secret as an
# `Environment=` line inside the ralph-api and ralph-dashboard *units*. It never
# touches engine/.env. But scripts/daily_digest.py — the #1100 daily digest —
# runs from ralph-daily-digest.service, whose only EnvironmentFile is
# engine/.env, and its collect_campaign() hard-requires RALPH_API_INTERNAL_SECRET
# because GET /api/forward-test/campaign is bearer-protected.
#
# Result before this script existed: every delivered digest rendered the campaign
# block as a single line — "Evidence campaign: unavailable — RALPH_API_INTERNAL_SECRET
# missing for campaign projection" — while the blocking reverse check
# `daily_digest_delivered_within_26h` stayed green, because it proves DELIVERY and
# never CONTENT. A digest can be perfectly alive and completely empty.
#
# The unit remains the single source of truth for the secret; this script only
# mirrors it to the consumer file. No service is restarted: the digest is a
# systemd oneshot that re-reads its EnvironmentFile on every run.
#
# Usage:
#   ./scripts/sync-internal-secret-to-env.sh            # upsert (idempotent)
#   ./scripts/sync-internal-secret-to-env.sh --check    # report drift, write nothing
#
# Overrides (used by scripts/__tests__/sync_internal_secret_to_env.test.sh):
#   RALPH_SECRET_SYNC_SSH   command used in place of `ssh` (default: ssh)
#   RALPH_LIVE_SSH_HOST     target host alias (default: ralph-live)
#   RALPH_LIVE_REPO_DIR     remote repo dir relative to $HOME (default: live/ralph-trades-v3)
#
# The secret is never printed, never passed as an argv, and never leaves the box:
# it is read remotely and written remotely. Only redacted fingerprints are echoed.

set -uo pipefail

MODE="upsert"
case "${1:-}" in
  "") ;;
  --check) MODE="check" ;;
  *) echo "FATAL: unknown argument '${1}' (expected --check or nothing)" >&2; exit 64 ;;
esac

SSH_CMD="${RALPH_SECRET_SYNC_SSH:-ssh}"
SSH_HOST="${RALPH_LIVE_SSH_HOST:-ralph-live}"
REPO_DIR="${RALPH_LIVE_REPO_DIR:-live/ralph-trades-v3}"

REMOTE_RC=0
$SSH_CMD "$SSH_HOST" "MODE='$MODE' REPO_DIR='$REPO_DIR' bash -s" <<'REMOTE' || REMOTE_RC=$?
set -uo pipefail
MODE="${MODE:?mode was not received}"
REPO_DIR="${REPO_DIR:?repo dir was not received}"

UNIT="$HOME/.config/systemd/user/ralph-api.service"
ENV_FILE="$HOME/$REPO_DIR/engine/.env"
KEY="RALPH_API_INTERNAL_SECRET"

if [ ! -f "$UNIT" ]; then
  echo "FATAL: $UNIT not found — nothing to mirror from." >&2
  exit 1
fi
if [ ! -f "$ENV_FILE" ]; then
  echo "FATAL: $ENV_FILE not found — refusing to create a bare env file." >&2
  exit 1
fi

# cut -d= -f3- keeps any '=' inside the value: the line is Environment=KEY=value.
UNIT_SECRET="$(grep -oE "^Environment=${KEY}=.*" "$UNIT" | head -1 | cut -d= -f3-)"
if [ -z "$UNIT_SECRET" ]; then
  echo "FATAL: $UNIT carries no ${KEY}. Run scripts/install-api-internal-secret.sh first." >&2
  exit 1
fi
case "$UNIT_SECRET" in
  # Same floor the API's own startup guard enforces (>= 32 chars).
  ????????????????????????????????*) ;;
  *) echo "FATAL: ${KEY} in $UNIT is shorter than 32 chars; refusing to mirror a weak secret." >&2; exit 1 ;;
esac

ENV_SECRET="$(grep -oE "^${KEY}=.*" "$ENV_FILE" | head -1 | cut -d= -f2-)"

# Redacted fingerprint: length + last 4, enough to compare two values by eye
# without ever putting the secret in a log, a journal, or a PR body.
fingerprint() {
  if [ -z "${1:-}" ]; then printf 'absent'; else printf 'len=%s …%s' "${#1}" "${1: -4}"; fi
}
echo "unit:     $(fingerprint "$UNIT_SECRET")"
echo "env file: $(fingerprint "$ENV_SECRET")"

if [ "$ENV_SECRET" = "$UNIT_SECRET" ]; then
  echo "in-sync: $ENV_FILE already matches $UNIT"
  exit 0
fi

if [ "$MODE" = "check" ]; then
  if [ -z "$ENV_SECRET" ]; then
    echo "DRIFT: $ENV_FILE carries no ${KEY} — file-env consumers cannot reach the campaign API."
  else
    echo "DRIFT: $ENV_FILE carries a stale ${KEY} (rotation not mirrored)."
  fi
  exit 1
fi

cp -p "$ENV_FILE" "$ENV_FILE.bak-1100-$(date -u +%Y%m%dT%H%M%SZ)"

TMP="$(mktemp "${ENV_FILE}.sync.XXXXXX")"
# Rewrite through a temp file rather than sed -i: the value is secret, so it must
# never appear in a sed script argv (visible in `ps`), and an interrupted write
# must not leave a truncated env file behind for the executor to read.
UNIT_SECRET="$UNIT_SECRET" KEY="$KEY" awk '
  BEGIN { key = ENVIRON["KEY"]; value = ENVIRON["UNIT_SECRET"]; written = 0 }
  $0 ~ "^" key "=" { if (!written) { print key "=" value; written = 1 } ; next }
  { print }
  END { if (!written) { print key "=" value } }
' "$ENV_FILE" > "$TMP" || { rm -f "$TMP"; echo "FATAL: rewrite failed" >&2; exit 1; }

chmod 600 "$TMP"
mv -f "$TMP" "$ENV_FILE"

VERIFY="$(grep -oE "^${KEY}=.*" "$ENV_FILE" | head -1 | cut -d= -f2-)"
if [ "$VERIFY" != "$UNIT_SECRET" ]; then
  echo "FATAL: post-write verification failed — $ENV_FILE does not carry the unit's ${KEY}." >&2
  exit 1
fi
COUNT="$(grep -cE "^${KEY}=" "$ENV_FILE")"
if [ "$COUNT" != "1" ]; then
  echo "FATAL: $ENV_FILE carries $COUNT ${KEY} lines; expected exactly 1." >&2
  exit 1
fi
echo "synced: $ENV_FILE now carries the unit's ${KEY} ($(fingerprint "$VERIFY"))"
echo "note: no restart needed — ralph-daily-digest.service is a oneshot and re-reads EnvironmentFile per run."
REMOTE

if [ "$REMOTE_RC" -ne 0 ]; then
  if [ "$MODE" = "check" ] && [ "$REMOTE_RC" -eq 1 ]; then
    echo "✗ drift detected (see above). Re-run without --check to mirror the unit's secret." >&2
  else
    echo "✗ secret sync FAILED (remote exit $REMOTE_RC)" >&2
  fi
  exit "$REMOTE_RC"
fi

echo "✓ RALPH_API_INTERNAL_SECRET is mirrored into engine/.env on $SSH_HOST."
