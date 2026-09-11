#!/bin/bash
# copy-path-canary-wrapper.sh — daily rotating copy-path canary (#1268).
#
# Ships inert: the canary places real orders only when COPY_PATH_CANARY_ENABLED=1
# is present in engine/.env. Without it every run reports SKIP and trades nothing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/copy_path_canary.log"
LOCK_FILE="/tmp/ralph-copy-path-canary.lock"
# Budget must exceed hold (150s) + mirror wait (60s) + flatten/verify round trips.
RUN_TIMEOUT="${COPY_PATH_CANARY_TIMEOUT:-420}"
# Transient-failure retries (#1875): verdict ERROR / LAYER1_NO_LEADER_FILL gets a
# bounded second (and third) shot while fits_completion_deadline still holds.
# FAIL_NO_MIRROR (real copier miss), FAIL_MIRROR_PARITY, SYSTEM-CRITICAL and
# timeout (position may be open) are NEVER retried.
MAX_ATTEMPTS="${COPY_PATH_CANARY_MAX_ATTEMPTS:-3}"
RETRY_DELAY="${COPY_PATH_CANARY_RETRY_DELAY_SECONDS:-300}"
[[ "$MAX_ATTEMPTS" =~ ^[0-9]+$ ]] || MAX_ATTEMPTS=3
[[ "$MAX_ATTEMPTS" -ge 1 ]] || MAX_ATTEMPTS=1
# Hard cap at 3 (#1875 security review): the unit's TimeoutStartSec=2100 is
# sized for exactly 3x420s runs + 2x300s delays = 1860s. The env knob may only
# LOWER it — a higher value would get this oneshot SIGTERM/KILLed by systemd
# mid-order, stranding a live position. RETRY_DELAY needs no cap: it only
# shortens waits, and the 13:30 deadline probe still gates legality.
if [[ "$MAX_ATTEMPTS" -gt 3 ]]; then
    MAX_ATTEMPTS=3
fi
[[ "$RETRY_DELAY" =~ ^[0-9]+$ ]] || RETRY_DELAY=300

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    for setting in COPY_PATH_CANARY_ENABLED COPY_PATH_CANARY_INSTRUMENT COPY_PATH_CANARY_HOLD_SECONDS \
                   COPY_PATH_CANARY_MIRROR_WAIT_SECONDS COPY_PATH_CANARY_LEADER_WAIT_SECONDS \
                   COPY_PATH_CANARY_MARGIN_SECONDS; do
        if [[ -z "${!setting+x}" ]]; then
            value=$(grep "^${setting}=" "$ENV_FILE" | cut -d= -f2- || true)
            [[ -n "$value" ]] && export "$setting=$value"
        fi
    done
fi

# Deadline-probe budget for the next retry (defaults mirror the canary's own).
# Assigned AFTER the .env block so a HOLD/MARGIN tuned only in engine/.env is
# honoured by the probe, not shadowed by the defaults (#1875 review).
PROBE_HOLD="${COPY_PATH_CANARY_HOLD_SECONDS:-150}"
PROBE_MARGIN="${COPY_PATH_CANARY_MARGIN_SECONDS:-120}"

send_telegram() {
    local msg="$1" alert_type="${2:-copy_path_canary}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject copy_path_canary --severity "$severity" \
        --source "scripts/copy-path-canary-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# --recovery-after-open is a supervised, hand-run flag (#1875): it trades AFTER
# the 13:30 UTC open once an operator has eyeballed the guard set. The timer
# must never carry it — the scheduled canary stays inside the deadline, and a
# testing flag must not become an automated escape hatch (same shape as the
# canary's own refusal of --skip-route-check on real orders). Refuse before
# anything else runs, so not a single order path is even reachable.
for arg in "$@"; do
    if [[ "$arg" == "--recovery-after-open" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: --recovery-after-open is a supervised, hand-run flag — the timer wrapper refuses it (issue #1875)" >> "$LOG_FILE"
        send_telegram "❌ <b>Copy-Path-Canary (#1875): REFUSED</b>
The timer wrapper was invoked with --recovery-after-open. This flag is for
supervised hand-runs only; the scheduled canary must stay inside the 13:30 UTC
deadline. Zero orders were placed."
        exit 1
    fi
done

# A canary that silently skips is worse than no canary, so a MISSING flock is a
# broken deploy that pages — not a quiet exit 0. Only a genuinely held lock
# (a still-running sibling) is a legitimate skip.
if ! command -v flock > /dev/null 2>&1; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: flock not found — cannot serialise runs" >> "$LOG_FILE"
    send_telegram "❌ <b>Copy-Path-Canary (#1268): ABORTED</b>
flock is not installed on $(hostname) — the canary cannot guarantee a single
run and refuses to place orders. The copy path is UNMONITORED until fixed."
    exit 1
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting copy-path canary (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"
if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>Copy-Path-Canary (#1268): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run copy_path_canary.py."
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "❌ <b>Copy-Path-Canary (#1268): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the canary executed. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

# COPY_PATH_CANARY_DEADLINE_PROBE (#1875): can the NEXT retry still finish —
# entry + hold + margin — before the 13:30 UTC open? Runs the canary's own
# fits_completion_deadline with `now` moved past the pending retry delay.
# Prints exactly FITS or NOFITS; any failure means NO retry (fail-closed).
deadline_fits_for_retry() {
    local probe_rc=0 probe_out=""
    probe_out="$(python3 -c '
# COPY_PATH_CANARY_DEADLINE_PROBE (issue #1875)
import sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, sys.argv[1])
from copy_path_canary import fits_completion_deadline
now = datetime.now(timezone.utc) + timedelta(seconds=int(sys.argv[2]))
hold = int(sys.argv[3])
margin = int(sys.argv[4])
print("FITS" if fits_completion_deadline(now, hold, margin) else "NOFITS")
' "$SCRIPT_DIR" "$RETRY_DELAY" "$PROBE_HOLD" "$PROBE_MARGIN" 2>/dev/null)" || probe_rc=$?
    if [[ "$probe_rc" -ne 0 || -z "$probe_out" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') deadline probe failed — not retrying (fail-closed)" >> "$LOG_FILE"
        return 1
    fi
    # Exact match: NOFITS contains FITS as a substring, so substring matching
    # would retry into a deadline that already passed.
    [[ "$probe_out" == "FITS" ]]
}

ATTEMPT=0
EXIT_CODE=0
VERDICT=""
while :; do
    ATTEMPT=$((ATTEMPT + 1))
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Attempt ${ATTEMPT}/${MAX_ATTEMPTS} (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"
    EXIT_CODE=0
    # Gotcha #81: `set -e` aborts before a bare `EXIT_CODE=$?` line can capture a
    # non-zero exit, so the capture MUST ride on the `||` of the command itself.
    timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/copy_path_canary.py" "$@" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
    if [[ "$ATTEMPT" -eq 1 ]]; then
        RAN=1
    fi
    cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

    RETRY=0
    # Retry eligibility (issue #1875): EVERY condition must hold. A non-zero
    # exit is only retryable when the verdict says the failure was transient
    # (ERROR / LAYER1_NO_LEADER_FILL), no SYSTEM-CRITICAL line fired (position
    # may be open — flatten first, never re-enter), attempts remain, and the
    # 13:30 UTC deadline still fits the next attempt. Exit 124 (timeout) and
    # FAIL_NO_MIRROR / FAIL_MIRROR_PARITY never retry.
    if [[ "$ATTEMPT" -lt "$MAX_ATTEMPTS" ]] \
       && [[ "$EXIT_CODE" -ne 0 ]] && [[ "$EXIT_CODE" -ne 124 ]]; then
        VERDICT="$(sed -n -E 's/^SUMMARY:.*verdict=([A-Z_0-9]+).*/\1/p' "$RUN_OUT" | tail -n 1)"
        if [[ "$VERDICT" == "ERROR" || "$VERDICT" == "LAYER1_NO_LEADER_FILL" ]] \
           && ! grep -qE '^🚨 SYSTEM-CRITICAL: copy-path-canary' "$RUN_OUT" \
           && deadline_fits_for_retry; then
            RETRY=1
        fi
    fi
    if [[ "$RETRY" -eq 1 ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') Retrying in ${RETRY_DELAY}s (verdict=${VERDICT}, attempt ${ATTEMPT}/${MAX_ATTEMPTS})" >> "$LOG_FILE"
        sleep "$RETRY_DELAY"
    else
        break
    fi
done
ATTEMPT_NOTE=""
if [[ "$ATTEMPT" -gt 1 ]]; then
    ATTEMPT_NOTE=" (attempt ${ATTEMPT}/${MAX_ATTEMPTS})"
fi

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

# An un-flattenable real position outranks every other signal here.
CRITICAL="$(grep -E '^🚨 SYSTEM-CRITICAL: copy-path-canary' "$RUN_OUT" || true)"
ALARMS="$(grep -E '^🚨 ALARM: copy-path-canary' "$RUN_OUT" || true)"
WARNINGS="$(grep -E '^⚠️ WARNING: copy-path-canary' "$RUN_OUT" || true)"
# #1428: an unroutable / unverifiable copier route exits 0 and prints no 🚨 line,
# so without this it would be perfectly silent — and this wrapper's whole premise
# is that a canary which silently skips is worse than no canary. The copy path is
# UNMONITORED on these runs, which is the condition worth a page.
ROUTE_SKIPS="$(grep -E '^SUMMARY:.*verdict=SKIP_(NO_COPIER_ROUTE|ROUTE_UNVERIFIABLE)' "$RUN_OUT" || true)"
# The body must never be an empty <pre>: WARNINGS is blank on a pure route skip.
WARN_BODY="$(printf '%s\n%s' "$WARNINGS" "$ROUTE_SKIPS" | grep -v '^$' || true)"

if [[ -n "$CRITICAL" ]]; then
    send_telegram "🆘 <b>Copy-Path-Canary (#1268): SYSTEM-CRITICAL</b>
A canary position could NOT be verified flat. Check the account NOW.
<b>${SUMMARY}</b>
<pre>$(html_escape "$CRITICAL")</pre>
Time: ${END_TS} · Host: $(hostname)" copy_path_canary_system_critical CRITICAL
elif [[ -n "$ALARMS" ]]; then
    send_telegram "🚨 <b>Copy-Path-Canary (#1268): ALARM</b>
<b>${SUMMARY}</b>
<pre>$(html_escape "$ALARMS")</pre>
Time: ${END_TS} · Host: $(hostname)"
elif [[ -n "$WARN_BODY" ]]; then
    send_telegram "⚠️ <b>Copy-Path-Canary (#1268): WARNING</b>
<b>${SUMMARY}</b>
<pre>$(html_escape "$WARN_BODY")</pre>
Time: ${END_TS} · Host: $(hostname)" copy_path_canary WARNING
fi

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Copy-path canary completed${ATTEMPT_NOTE} (exit 0). ${SUMMARY}" >> "$LOG_FILE"
else
    echo "$END_TS Copy-path canary FAILED${ATTEMPT_NOTE} with exit code $EXIT_CODE" >> "$LOG_FILE"
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        # A timeout can strand an open position: the canary never reached its
        # flatten-and-verify block, so this is always operator-actionable.
        send_telegram "🆘 <b>Copy-Path-Canary (#1268): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
Attempt: ${ATTEMPT}/${MAX_ATTEMPTS}
A canary position may still be OPEN — verify both legs are flat.
<pre>${LOG_TAIL}</pre>"
    elif [[ -z "$ALARMS" && -z "$CRITICAL" && -z "$WARNINGS" ]]; then
        send_telegram "❌ <b>Copy-Path-Canary (#1268): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Attempt: ${ATTEMPT}/${MAX_ATTEMPTS}
<pre>${LOG_TAIL}</pre>"
    fi
fi
exit "$EXIT_CODE"
