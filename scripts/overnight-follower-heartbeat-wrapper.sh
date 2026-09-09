#!/bin/bash
# overnight-follower-heartbeat-wrapper.sh — periodic wrapper for
# scripts/overnight_follower_heartbeat.py (EPIC #595 P3-E, issue #645, E1).
#
# Runs the overnight follower-propagation heartbeat on a tight cadence so a
# sim-master vs funded-follower fill divergence (or a frozen NT Copier / Windows
# reboot, which shows up as an unmirrored master fill) PAGES within N minutes —
# the non-RTH extension of #327's event-driven, RTH-only check.
#
# Scheduled via systemd: ralph-overnight-follower-heartbeat.timer (every 10 min,
# all week — the script no-ops cheaply when no funded seat traded in the window,
# and CME futures trade Sun-eve through Fri-afternoon).
#
# SAFETY: overnight_follower_heartbeat.py is READ-ONLY (SELECTs + a canonical
# alert-dedup row), pages only, and NEVER flattens / writes a live seat. This
# wrapper runs it with DEFAULT args (all funded seats). Zero trading-path effect.
#
# PRODUCER->CONSUMER CONTRACT (issue #206 / #645 gate-signal discipline): the
# script ALWAYS prints `SUMMARY: seats_checked=.. findings=.. ok=.. errors=..`
# and one `🚨 ALARM: follower-propagation <TYPE> ...` line per surfaced finding.
# This wrapper greps `^🚨 ALARM` and pages CRITICAL even when the script exits 0
# (a findings run is exit 0; the ALARM grep is the page trigger — mirrors
# execution-verify-wrapper.sh). A non-zero exit (hard fail-closed ERROR) also
# fires the FAILED path.
#
# HARDENING: identical gotcha #81 (EXIT_CODE capture under `set -e`) +
# STARTING-before-redirect + alarm-escalation + lockfile + HTML-escaped-tail
# discipline as scripts/execution-verify-wrapper.sh / daily-ibkr-backfill.sh.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/overnight_follower_heartbeat.log"
LOCK_FILE="/tmp/ralph-overnight-follower-heartbeat.lock"
RUN_TIMEOUT="${FOLLOWER_HEARTBEAT_TIMEOUT:-120}"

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
    # Issue #1781: RESOLVED pages classify themselves as lifecycle_resolved so
    # R1/R2 stop counting them as unresolved failures. Default 'actionable' on
    # the helper (gotcha #105): DIVERGENCE/TIMED OUT/FAILED/ABORTED keep paging.
    local outcome="${2:-actionable}"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
            "$SCRIPT_DIR/notify.sh" \
            --type overnight_follower_heartbeat_alert --subject funded_followers --severity CRITICAL \
            --source scripts/overnight-follower-heartbeat-wrapper.sh --message "$msg" \
            --outcome "$outcome" \
            --parse-mode HTML --timeout 15 --silent-on-missing-creds \
            > /dev/null 2>&1 || true
    fi
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting overnight follower-propagation heartbeat (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Follower-Heartbeat (P3-E): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run overnight_follower_heartbeat.py.
Fix the venv and re-run: <code>scripts/overnight-follower-heartbeat-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
# RAN flips to 1 only after the heartbeat actually executes. If `set -e` aborts
# between here and there — a partial venv (`source .venv/bin/activate` fails), a
# bad `cd`, etc. — the EXIT trap pages ABORTED. Without this, because the wrapper
# is deliberately quiet on the start (no STARTING page every 10 min), such an
# abort would be INVISIBLE — losing exactly the heartbeat this exists to provide
# (silent-failure-hunter). The trap re-checks $? so a clean exit never pages.
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Follower-Heartbeat (P3-E): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the heartbeat executed — suspect venv activate / cd / mktemp. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

# E3 (#652): the direct CrossTrade current-position probe runs by default so the
# feature is LIVE (not a dormant flag). Kill-switch: FOLLOWER_HEARTBEAT_CT_PROBE=0
# -> --no-ct-probe (bounded-fill E1 reconcile only) if the live CT REST call must
# be disabled fast without a code change.
if [[ "${FOLLOWER_HEARTBEAT_CT_PROBE:-1}" == "0" ]]; then
    CT_PROBE_FLAG="--no-ct-probe"
else
    CT_PROBE_FLAG="--ct-probe"
fi

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/overnight_follower_heartbeat.py" \
    --lookback-minutes "${FOLLOWER_HEARTBEAT_LOOKBACK:-2880}" \
    --max-lag-minutes "${FOLLOWER_HEARTBEAT_MAX_LAG:-10}" \
    "$CT_PROBE_FLAG" \
    > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1  # heartbeat executed (whatever its exit) — the result branches below own paging
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the
# result Telegram fires — losing the page is the exact failure this exists to prevent.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# SUMMARY funnel line + the per-finding ALARM lines (the page trigger).
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
ALARMS="$(grep -E '^🚨 ALARM: follower-propagation' "$RUN_OUT" || true)"
RESOLVED="$(grep -E '^✅ RESOLVED: follower-propagation' "$RUN_OUT" || true)"

if [[ -n "$ALARMS" ]]; then
    # Findings (or a fail-closed ERROR) — page CRITICAL regardless of exit code.
    send_telegram "🚨 <b>Follower-Heartbeat (P3-E): DIVERGENCE</b>
Sim-master vs funded-follower propagation divergence (or frozen NT Copier).
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi

if [[ -n "$RESOLVED" ]]; then
    send_telegram "✅ <b>Follower-Heartbeat (P3-E): RESOLVED</b>
Follower-propagation incident(s) cleared.
<pre>$(html_escape "$RESOLVED")</pre>
Time: ${END_TS} · Host: $(hostname)" 'lifecycle_resolved'
fi

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Follower-heartbeat completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
    # Quiet on a clean run (every 10 min — no COMPLETED spam); only ALARM pages.
else
    echo "$END_TS Follower-heartbeat FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    # Mirror execution-verify-wrapper.sh: dump to stderr/journal too so journalctl
    # is self-sufficient even if Telegram is down.
    {
        echo "ralph-overnight-follower-heartbeat FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        send_telegram "❌ <b>Follower-Heartbeat (P3-E): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}). Raise <code>FOLLOWER_HEARTBEAT_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" ]]; then
        # Non-zero exit with no ALARM line emitted — an unexpected crash; page it.
        send_telegram "❌ <b>Follower-Heartbeat (P3-E): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
