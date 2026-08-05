#!/usr/bin/env bash
# ship_nt_csv_to_ralph_live.sh — bridge NinjaTrader Grid CSVs Mac → ralph-live (issue #824).
#
# WHY THIS EXISTS
#   The post-market audit's NT CSV cross-reference (post_market_audit.py
#   find_nt_csv_for_date) reads ~/live/ninjatrader/backtests/ ON THE HOST WHERE THE
#   AUDIT RUNS. The dora-split moved that audit to ralph-live, but the NT Grid CSVs
#   are Syncthing-delivered to the MAC only — ralph-live never had the directory.
#   Result: find_nt_csv_for_date returns None every day → AUDIT_CSV_SKIPPED=true →
#   a redundant "[Audit Degraded] NT CSV cross-reference skipped" issue filed daily
#   (#824, #861, #887 …). The DB-side layer is authoritative, but the CSV layer is a
#   real second-layer attestation — on 2026-07-01 it surfaced 7 phantom DB fills + 3
#   race-condition misses the DB side was blind to.
#
#   A prior Mac launchd job (com.ralph.nt-grid-rsync-to-dora) already tried to bridge
#   this, but rsync'd to the STALE pre-split path dora:/home/administrator/... while
#   ralph-live's user is `ubuntu` (/home/ubuntu). Every run failed with
#   `mkdir "/home/administrator/live/ninjatrader/backtests" failed: No such file`,
#   and its broken `|| echo rc=$?` (captures echo's exit, not rsync's) logged rc=0 to
#   /tmp — so it rotted SILENTLY for weeks. This script is its fail-loud replacement.
#
# WHAT IT DOES
#   rsync the Mac's NT Grid CSV directory to ralph-live's ~/live/ninjatrader/backtests/
#   (relative to the remote home, so it survives a future remote-user change),
#   creating the remote dir first (openrsync on macOS has no --mkpath). Idempotent
#   (rsync --update). FAILS LOUD — non-zero exit + a Telegram alert — on any failure,
#   AND verifies the effect (Grid CSVs actually present on the remote) rather than
#   trusting rsync's exit code alone.
#
# USAGE
#   bash ~/live/ralph-trades-v3/scripts/ship_nt_csv_to_ralph_live.sh
#
# Runs ON THE MAC (it is the Syncthing endpoint that holds the CSVs). Scheduled by
# the Mac launchd job scripts/launchd/com.ralph.nt-grid-rsync-to-dora.plist, daily at
# 14:30 MT — after Syncthing delivers the 14:05 CSV, before the ~16:00 MT orchestrator
# recheck (run_nt_csv_recheck.sh) that upgrades the attestation.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${NT_CSV_SRC:-$HOME/live/ninjatrader/backtests/}"
DEST_HOST="${NT_CSV_DEST_HOST:-dora}"
DEST_PATH="${NT_CSV_DEST_PATH:-live/ninjatrader/backtests/}"   # relative to remote $HOME
RSYNC="${RSYNC_BIN:-/usr/bin/rsync}"
SSH="${SSH_BIN:-ssh}"

log() { printf '%s [nt-csv-bridge] %s\n' "$(date -u +%FT%TZ)" "$*"; }

# ── Telegram (Mac convention: ~/live/config/dora/.env) ───────────────────────
# Fail-loud alert so a future topology change can't silently rot the bridge again.
DORA_ENV="${DORA_ENV:-$HOME/live/config/dora/.env}"
# shellcheck disable=SC1090
[ -f "$DORA_ENV" ] && . "$DORA_ENV" 2>/dev/null || true
TG_TOKEN="${DORA_TELEGRAM_BOT_TOKEN:-${TELEGRAM_BOT_TOKEN:-}}"
TG_CHAT="${TELEGRAM_CHAT_ID:-${DORA_TELEGRAM_CHAT_ID:-}}"
CURL="${CURL_BIN:-curl}"

send_telegram() {
  local text="$1"
  if [ -z "$TG_TOKEN" ] || [ -z "$TG_CHAT" ]; then
    log "TELEGRAM_CREDS_MISSING — cannot send alert (text: $text)"
    return 0
  fi
  # RALPH_NOTIFY_CURL threads this script's existing ${CURL_BIN} seam through the
  # chokepoint. Without it the stub harness's curl is bypassed and notify.sh
  # reaches for the real one — the test then sees no send and the seam is dead.
  if ! TELEGRAM_BOT_TOKEN="$TG_TOKEN" TELEGRAM_CHAT_ID="$TG_CHAT" \
    RALPH_NOTIFY_CURL="$CURL" \
    "$SCRIPT_DIR/notify.sh" \
    --type nt_csv_ship_failed --subject nt_csv_bridge --severity CRITICAL \
    --source scripts/ship_nt_csv_to_ralph_live.sh --message "$text" \
    --parse-mode none --timeout 10 --silent-on-missing-creds; then
    log "TELEGRAM_POST_FAILED"
  fi
}

fail() {
  log "ERROR: $*"
  send_telegram "🚨 [nt-csv-bridge] Mac→ralph-live NT Grid CSV bridge FAILED: $* — the post-market audit NT CSV cross-reference will stay degraded (issue #824)."
  exit 1
}

# 0. Source dir must exist and hold at least one Grid CSV (else the bridge is a no-op
#    masking a broken Syncthing delivery — that must be loud, not silent).
[ -d "$SRC" ] || fail "source dir missing on Mac: $SRC"
csv_count="$(find "$SRC" -maxdepth 1 -name 'NinjaTrader Grid *.csv' 2>/dev/null | wc -l | tr -d ' ')"
[ "${csv_count:-0}" -gt 0 ] || fail "no 'NinjaTrader Grid *.csv' files in source $SRC (Syncthing delivery broken?)"

# 1. Ensure the remote dir exists (openrsync has no --mkpath).
"$SSH" "$DEST_HOST" "mkdir -p ~/${DEST_PATH}" || fail "cannot create remote dir ~/${DEST_PATH} on ${DEST_HOST}"

# 2. Rsync to the CORRECTED destination (was dora:/home/administrator/…; ralph-live
#    user is ubuntu → relative path resolves to /home/ubuntu/…).
"$RSYNC" -az --update "$SRC" "${DEST_HOST}:${DEST_PATH}"
rc=$?
[ "$rc" -eq 0 ] || fail "rsync exit $rc → ${DEST_HOST}:${DEST_PATH}"

# 3. Verify the EFFECT on the remote — not just rsync's exit code.  Historical
#    remote CSVs make a count-only check meaningless; every local basename must
#    now be present remotely.  The bridge's filenames contain spaces, so retain
#    each name as one quoted record throughout the comparison.
if ! remote_basenames="$("$SSH" "$DEST_HOST" "find ~/${DEST_PATH} -maxdepth 1 -type f -name 'NinjaTrader Grid *.csv' -exec basename {} \\;" 2>/dev/null)"; then
  fail "post-rsync: cannot list Grid CSVs at ${DEST_HOST}:~/${DEST_PATH}"
fi
remote_count="$(printf '%s\n' "$remote_basenames" | awk 'NF { count++ } END { print count + 0 }')"
missing_count=0
missing_examples=""
while IFS= read -r -d '' local_path; do
  local_basename="${local_path##*/}"
  if ! printf '%s\n' "$remote_basenames" | grep -F -x -- "$local_basename" >/dev/null; then
    missing_count=$((missing_count + 1))
    if [ "$missing_count" -le 5 ]; then
      if [ -n "$missing_examples" ]; then
        missing_examples="${missing_examples}, ${local_basename}"
      else
        missing_examples="$local_basename"
      fi
    fi
  fi
done < <(find "$SRC" -maxdepth 1 -type f -name 'NinjaTrader Grid *.csv' -print0)

[ "$missing_count" -eq 0 ] || fail "post-rsync: ${missing_count} local Grid CSV basename(s) missing from ${DEST_HOST}:~/${DEST_PATH}; examples: ${missing_examples}"

log "OK: bridged NT Grid CSVs → ${DEST_HOST}:~/${DEST_PATH} (local=${csv_count} remote=${remote_count})"
exit 0
