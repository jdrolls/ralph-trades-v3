#!/bin/bash
# link-roundtrip-wrapper.sh — cron wrapper for scripts/link_roundtrip_fills.py (issue #508)
#
# Makes the round-trip fill linker ONGOING, not just the one-time #505 backfill. NEW closed
# bench positions keep getting only ONE leg linked by the live 60s reconciler; the P2
# execution-verify scorer (execution_verify.py::_load_live_roundtrips) needs BOTH legs or the
# round-trip is uncomputable -> the seat can never reach execution_verified. This linker links
# the missing opposite leg from unmatched nt_executions fills. The live ralph-live executor is
# NOT modified (the deferred producer-side fix is #508 sub-task 1b).
#
# Scheduled via systemd: ralph-link-roundtrip.timer (Mon..Fri 22:35 UTC) — after the 21:00 UTC
# futures close + settle (so the day's fills are in nt_executions) and 10 min BEFORE
# ralph-execution-verify.timer (22:45 UTC), so each evening's verify pass sees freshly-completed
# round-trips. The two are independent timers (the #497 producer-timer pattern); the 10-min gap
# is the ordering — DO NOT add a parallel crontab entry (the flock guard is the only concurrency
# guard needed).
#
# SAFETY:
#   * link_roundtrip_fills.py runs with --apply --live (#546): the cohort is role='bench'
#     pending/verifying PLUS all role='live' seats. The --live arm is what lets the PMC metals
#     realized-P&L cross-check / #473-class guard verify the funded gold/silver seats it exists
#     for (the bench-only default left them permanently unlinked -> unverifiable). NOT --all:
#     'test' seats stay excluded. The quantity-match assembly rules are role-agnostic and DEFER
#     on any ambiguity, so live seats are exactly as safe as bench.
#   * Every link is a scoped, single-row-guarded UPDATE (... WHERE id=:fid AND
#     matched_position_id IS NULL); never steals an already-linked fill, idempotent on re-run.
#   * verify_linkage() runs post-apply and exits 1 on any residual fixable single-leg position,
#     so a `set -e` wrapper surfaces a real linkage gap as FAILED (money-path discipline).
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture) + STARTING-before-redirect +
# lockfile + timeout + HTML-escaped-tail discipline as scripts/execution-verify-wrapper.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/link_roundtrip.log"
LOCK_FILE="/tmp/ralph-link-roundtrip.lock"
RUN_TIMEOUT="${LINK_ROUNDTRIP_TIMEOUT:-1800}"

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
    local msg="$1" alert_type="${2:-link_roundtrip}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/link-roundtrip-wrapper.sh --message "$msg" --parse-mode HTML \
        --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

send_telegram "🟡 <b>Round-trip Linker (#508): STARTING</b>
Started: ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting round-trip fill linker --apply (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Round-trip Linker (#508): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run link_roundtrip_fills.py.
Fix the venv and re-run: <code>scripts/link-roundtrip-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG" link_roundtrip_aborted CRITICAL
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/link_roundtrip_fills.py" --apply --live > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the result Telegram
# fires — losing the COMPLETED/FAILED signal is the silent-failure mode this wrapper prevents.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Funnel surface — the linker's "SUMMARY examined=.. planned_links=.. applied_links=.." line.
SUMMARY="$(grep -E '^SUMMARY ' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Round-trip linker completed (exit 0)" >> "$LOG_FILE"
    send_telegram "✅ <b>Round-trip Linker (#508): COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
<b>Links:</b> <pre>$(html_escape "$SUMMARY")</pre>"
else
    echo "$END_TS Round-trip linker FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-link-roundtrip FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Round-trip Linker (#508): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
The linker is idempotent (scoped IS NULL UPDATEs) — the next run resumes.
Raise <code>LINK_ROUNDTRIP_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>Round-trip Linker (#508): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}
(exit 1 = verify_linkage found a residual fixable single-leg position)

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
