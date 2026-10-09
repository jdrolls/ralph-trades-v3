#!/bin/bash
# nt-heartbeat-coverage-wrapper.sh — NT tick-heartbeat coverage-parity guard (#2156 item 9).
#
# Runs on ralph-live, where the money-path DB lives. READ-ONLY against the DB.
# The checker itself pages findings (one WARNING per root+class per UTC day,
# through notify() in scripts/notify.py). This wrapper pages only when the
# checker could not run or could not evaluate (exit 2, timeout, crash): a guard
# that did not look must never read as a clean pass.
#
# Alerts go through scripts/notify.sh, never a fresh api.telegram.org curl
# (gotchas #104-105). Severity is WARNING: INFO/DIGEST batch and never send.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${NT_HEARTBEAT_COVERAGE_LOG:-$HOME/logs/ralph-nt-heartbeat-coverage.log}"
LOCK_FILE="${NT_HEARTBEAT_COVERAGE_LOCK:-/tmp/ralph-nt-heartbeat-coverage.lock}"
RUN_TIMEOUT="${NT_HEARTBEAT_COVERAGE_TIMEOUT:-120}"
# Gotcha #104: psycopg2 exists only in the engine venv, never the system python3.
PYTHON_BIN="${NT_HEARTBEAT_COVERAGE_PYTHON:-$ENGINE_DIR/.venv/bin/python3}"

mkdir -p "$(dirname "$LOG_FILE")"
exec 9>"$LOCK_FILE"

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

# Gotcha #105: defaults live on the helper so no call site can abort under set -u.
send_telegram() {
    local msg="$1" alert_type="${2:-nt_heartbeat_coverage_failed}" severity="${3:-WARNING}"
    local notify_rc=0
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject nt_heartbeat_coverage --severity "$severity" \
        --source "scripts/nt-heartbeat-coverage-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || notify_rc=$?
    if [[ "$notify_rc" -ne 0 ]]; then
        local line
        line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: notify.sh exited ${notify_rc} for ${alert_type} (${severity}) — alert NOT delivered"
        echo "$line" >> "$LOG_FILE"
        echo "$line" >&2
    fi
    return 0
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

if ! flock -n 9; then
    LOCK_MSG="$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance holds ${LOCK_FILE} — coverage NOT evaluated"
    echo "$LOCK_MSG" >> "$LOG_FILE"
    echo "$LOCK_MSG" >&2
    send_telegram "⚠️ <b>NT Heartbeat Coverage (#2156): DID NOT RUN</b>
Another instance still holds <code>${LOCK_FILE}</code> on $(hostname). Heartbeat coverage is UNKNOWN, not proven clean." \
        nt_heartbeat_coverage_lock_contention WARNING
    exit 2
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting NT heartbeat coverage check (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "$START_TS ERROR: $PYTHON_BIN not executable — aborting" >> "$LOG_FILE"
    send_telegram "⚠️ <b>NT Heartbeat Coverage (#2156): ABORTED</b>
${PYTHON_BIN} not found on $(hostname) — the coverage check did not run." nt_heartbeat_coverage_aborted WARNING
    exit 2
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "⚠️ <b>NT Heartbeat Coverage (#2156): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the checker executed. Host: $(hostname)" nt_heartbeat_coverage_aborted WARNING; fi' EXIT

EXIT_CODE=0
# Gotcha #81: under `set -e` a bare `cmd; rc=$?` never reaches the capture line.
timeout "$RUN_TIMEOUT" "$PYTHON_BIN" -u "$SCRIPT_DIR/nt_heartbeat_coverage.py" "$@" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true
cat "$RUN_OUT"

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see $LOG_FILE)"

# Exit 0/1 are trusted only with the matching SUMMARY line. A bare exit 1 is also
# what Python returns for an uncaught exception, and treating that as
# "findings already paged" would make a crashed check silent.
CHECKER_EXIT="$EXIT_CODE"
if [[ "$EXIT_CODE" -eq 1 ]] && ! grep -qE '^SUMMARY: status=findings ' "$RUN_OUT"; then
    EXIT_CODE=2
elif [[ "$EXIT_CODE" -eq 0 ]] && ! grep -qE '^SUMMARY: status=ok ' "$RUN_OUT"; then
    EXIT_CODE=2
fi

case "$EXIT_CODE" in
    0) echo "$END_TS NT heartbeat coverage OK. ${SUMMARY}" >> "$LOG_FILE" ;;
    1) echo "$END_TS NT heartbeat coverage FINDINGS (paged by checker, deduped per root+class/day). ${SUMMARY}" >> "$LOG_FILE" ;;
    *)
        LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
        if [[ "$EXIT_CODE" -eq 124 ]]; then
            HEADLINE="TIMED OUT after ${RUN_TIMEOUT}s"
        else
            HEADLINE="FAILED (exit ${EXIT_CODE})"
        fi
        if [[ "$CHECKER_EXIT" -ne "$EXIT_CODE" ]]; then
            HEADLINE="FAILED (checker exit ${CHECKER_EXIT} without a valid SUMMARY line)"
        fi
        send_telegram "⚠️ <b>NT Heartbeat Coverage (#2156): ${HEADLINE}</b>
The coverage check could not evaluate — NT heartbeat coverage is UNKNOWN, not proven clean.
Started: ${START_TS} · Finished: ${END_TS} · Host: $(hostname)
<pre>${LOG_TAIL}</pre>" nt_heartbeat_coverage_failed WARNING
        echo "$END_TS NT heartbeat coverage FAILED with exit code $EXIT_CODE (checker exit $CHECKER_EXIT)" >> "$LOG_FILE"
        ;;
esac

exit "$EXIT_CODE"
