#!/bin/bash
# reconcile-realized-pnl-wrapper.sh — cron wrapper for scripts/reconcile_realized_pnl.py (issue #818)
#
# Wires the post-market realized-P&L reconciler (#814, tool merged in #817) as a nightly
# ralph-live job. reconcile_realized_pnl.py recomputes each closed position's realized_pnl
# from its matched broker fills (nt_executions.matched_position_id) and corrects divergent
# records. It runs --apply (writes) over the default --since-today cohort.
#
# ORDERING (why a later slot than the linker): the reconciliation is only valid AFTER the
# nightly round-trip linker (link_roundtrip_fills.py / ralph-link-roundtrip.timer, Mon..Fri
# 22:35 UTC, up to a 1800s run) backfills matched_position_id on BOTH legs. The real-time
# reconciler links entry fills to matched_order_id and exits to matched_position_id; the
# entry-leg matched_position_id is backfilled by the nightly linker. So this timer fires at
# 23:15 UTC — after the linker's worst-case finish (~23:05) and after ralph-execution-verify
# (22:45). The time gap IS the ordering (independent timers, the #497 producer pattern) — DO
# NOT add a parallel crontab entry (the flock guard is the only concurrency guard needed).
#
# TELEGRAM POSTURE (money-path, but noise-gated per #800): success is SILENT — the SUMMARY
# line goes to the log only. Telegram fires ONLY on a non-zero exit (FAILED / TIMED OUT /
# ABORTED). verify_reconciliation() (reconcile_realized_pnl.py) returns 1 when any position
# is still divergent beyond threshold after --apply, so a `set -e` wrapper surfaces a real
# reconciliation gap as FAILED.
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture) + lockfile + timeout + HTML-escaped-tail
# discipline as scripts/link-roundtrip-wrapper.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/reconcile_realized_pnl.log"
LOCK_FILE="/tmp/ralph-reconcile-realized-pnl.lock"
RUN_TIMEOUT="${RECONCILE_REALIZED_PNL_TIMEOUT:-900}"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
            "$SCRIPT_DIR/notify.sh" \
            --type reconcile_realized_pnl_failed --subject realized_pnl --severity CRITICAL \
            --source scripts/reconcile-realized-pnl-wrapper.sh --message "$msg" \
            --parse-mode HTML --timeout 15 --silent-on-missing-creds \
            > /dev/null 2>&1 || true
    fi
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting realized-P&L reconciliation --apply (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Realized-P&amp;L Reconciler (#818): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run reconcile_realized_pnl.py.
Fix the venv and re-run: <code>scripts/reconcile-realized-pnl-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

# Gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts before the capture. Use the
# `|| EXIT_CODE=$?` fallback so a non-zero exit is captured, not silently fatal.
EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/reconcile_realized_pnl.py" --apply > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the failure Telegram
# fires — losing the FAILED signal is the silent-failure mode this wrapper prevents.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Funnel surface — reconcile_realized_pnl.py's "SUMMARY examined=.. corrected=.." line.
SUMMARY="$(grep -E '^SUMMARY ' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

if [ "$EXIT_CODE" -eq 0 ]; then
    # Success is SILENT (log-only) per #800 noise-gating — the SUMMARY is the record.
    echo "$END_TS Realized-P&L reconciliation completed (exit 0): $SUMMARY" >> "$LOG_FILE"
else
    echo "$END_TS Realized-P&L reconciliation FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-reconcile-realized-pnl FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Realized-P&amp;L Reconciler (#818): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
reconcile_realized_pnl.py is idempotent (recompute-from-fills) — the next run resumes.
Raise <code>RECONCILE_REALIZED_PNL_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>Realized-P&amp;L Reconciler (#818): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}
(exit 1 = verify_reconciliation found a position still divergent beyond threshold)

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
