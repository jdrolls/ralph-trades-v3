#!/bin/bash
# critical-alert-promoter-wrapper.sh — nightly R2 routine (#1312).
#
# Files a GitHub issue for every CRITICAL alert in `alert_fires` that is still
# unresolved after 24h and is not already tracked. #1311's repeat-alert issues
# take precedence: an existing one gets a comment, never a second issue.
#
# SAFETY DEFAULT — runs in --dry-run unless CRITICAL_ALERT_PROMOTER_LIVE=1.
# The live-owned timer requires an explicit host-local opt-in for GitHub writes.
# Review real-data dry runs and supervised spot tests before activation; see
# docs/ALERT_TRIAGE_ROLLOUT.md (#1312, owner revised the week gate 2026-09-08).
#
# The routine itself is QUIET by design — filing an issue never pages. Telegram
# here is reserved for wrapper-level failure: a run that could not happen at all
# is the only thing worth waking someone for. Those sends go through the #1310
# chokepoint (scripts/notify.sh) so this job's own alerts land in `alert_fires`
# like every other producer's.
#
# DEPLOY PREREQUISITE: gh installed and a repo-scoped Issues read/write token
# in the service's required ~/.config/ralph/alert-triage.env (mode 0600).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/critical_alert_promoter.log"
LOCK_FILE="/tmp/ralph-critical-alert-promoter.lock"
RUN_TIMEOUT="${CRITICAL_ALERT_PROMOTER_TIMEOUT:-300}"
GH_BIN="${RALPH_GH_BIN:-gh}"
ALERT_TYPE="critical-alert-promoter"

notify() {
    # severity, subject, message. `|| true` is load-bearing: notify.sh exits 1
    # when it could not deliver, and a merely-undelivered alert must never fail
    # this job under `set -e`.
    local severity="$1" subject="$2" message="$3"
    bash "$SCRIPT_DIR/notify.sh" \
        --alert-type "$ALERT_TYPE" \
        --subject-id "$subject" \
        --severity "$severity" \
        --message "$message" \
        --source "critical-alert-promoter-wrapper.sh" \
        > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') $*" >> "$LOG_FILE"; }

mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true

# Serialise runs when flock exists (Linux boxes). macOS has no flock; the
# routine is marker-idempotent, so a missing flock is logged, not fatal.
if command -v flock > /dev/null 2>&1; then
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
        log "SKIPPED: another instance holds $LOCK_FILE"
        exit 0
    fi
else
    log "NOTE: flock unavailable — relying on marker idempotency for overlap safety"
fi

# Shell environment wins; otherwise surface the one .env control this wrapper
# reads. notify.py loads engine/.env itself, so Telegram creds are NOT parsed here.
if [[ -f "$ENV_FILE" ]]; then
    if [[ -z "${CRITICAL_ALERT_PROMOTER_LIVE+x}" ]]; then
        ENV_LIVE=$(grep '^CRITICAL_ALERT_PROMOTER_LIVE=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_LIVE" ]] && export CRITICAL_ALERT_PROMOTER_LIVE="$ENV_LIVE"
    fi
fi

# gh is the ONLY write surface. Missing it means every future run files nothing
# while exiting 0, which is precisely the silent failure this epic exists to end.
if ! command -v "$GH_BIN" > /dev/null 2>&1; then
    log "ERROR: gh CLI ('$GH_BIN') not found — cannot file issues"
    notify "WARNING" "wrapper" "❌ <b>Critical-Alert-Promoter (#1312): ABORTED</b>
gh CLI ('$(html_escape "$GH_BIN")') is not installed on $(hostname).
No CRITICAL alert can be promoted to a tracked issue until it is."
    exit 1
fi

PYTHON_BIN="$ENGINE_DIR/.venv/bin/python3"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
    log "ERROR: no python3 interpreter found"
    notify "WARNING" "wrapper" "❌ <b>Critical-Alert-Promoter (#1312): ABORTED</b>
No python3 interpreter on $(hostname)."
    exit 1
fi

MODE_ARGS=()
if [[ "${CRITICAL_ALERT_PROMOTER_LIVE:-0}" != "1" ]]; then
    MODE_ARGS+=("--dry-run")
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
log "Starting critical alert promoter (timeout ${RUN_TIMEOUT}s, live=${CRITICAL_ALERT_PROMOTER_LIVE:-0}, python=$PYTHON_BIN)"

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

EXIT_CODE=0
# Gotcha #81: under `set -e` a bare `EXIT_CODE=$?` line never runs, so the
# capture MUST ride on the command's own `||`.
timeout "$RUN_TIMEOUT" "$PYTHON_BIN" -u "$SCRIPT_DIR/critical_alert_promoter.py" \
    ${MODE_ARGS[@]+"${MODE_ARGS[@]}"} "$@" \
    > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see $LOG_FILE)"

if [[ "$EXIT_CODE" -eq 0 ]]; then
    # Success is silent on purpose: this routine files quietly and the daily
    # digest is where the filings get summarised (#1312 non-goals).
    log "Completed (exit 0). ${SUMMARY}"
else
    log "FAILED with exit code $EXIT_CODE. ${SUMMARY}"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [[ "$EXIT_CODE" -eq 124 ]]; then
        notify "WARNING" "wrapper" "⏱ <b>Critical-Alert-Promoter (#1312): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
Unresolved CRITICAL alerts were NOT promoted tonight.
<pre>${LOG_TAIL}</pre>"
    else
        notify "WARNING" "wrapper" "❌ <b>Critical-Alert-Promoter (#1312): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
