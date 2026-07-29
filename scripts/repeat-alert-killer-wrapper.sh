#!/bin/bash
# repeat-alert-killer-wrapper.sh — nightly R1 repeat-alert killer (#1311).
#
# Reads the alert_fires log (read-only) and files ONE GitHub issue per chronic
# (alert_type, subject_id). The only writes anywhere in this job are
# `gh issue create` / `gh issue comment`; no trading state is touched.
#
# SAFETY DEFAULT — this wrapper runs in --dry-run unless REPEAT_ALERT_KILLER_LIVE=1.
# Issue #1311 requires a reviewed dry-run before the first live run, and the
# timer ships disabled, so even an accidentally-enabled timer files nothing.
# Arming is a two-step operator decision (see the .timer unit header).
#
# Producer/consumer contract: repeat_alert_killer.py always prints exactly one
# `SUMMARY: ...` line; this wrapper pages off that line plus the exit code.
# Notifications go through the #1310 chokepoint (scripts/notify.sh) so this
# job's own alerts are logged like every other producer. The alert_type
# `repeat-alert-killer` is excluded from the routine's own candidate set by
# default, so a nightly timer cannot file an issue about itself.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="$ENGINE_DIR/repeat_alert_killer.log"
LOCK_FILE="/tmp/ralph-repeat-alert-killer.lock"
# A window scan plus a bounded number of gh calls. Raise
# REPEAT_ALERT_KILLER_TIMEOUT on a diagnosed slow host rather than removing it.
RUN_TIMEOUT="${REPEAT_ALERT_KILLER_TIMEOUT:-600}"
ALERT_TYPE="repeat-alert-killer"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

# Shell environment wins; otherwise surface the two .env controls this wrapper
# reads. notify.py loads engine/.env itself, so Telegram creds are NOT parsed here.
if [[ -f "$ENV_FILE" ]]; then
    if [[ -z "${REPEAT_ALERT_KILLER_ENABLED+x}" ]]; then
        ENV_ENABLED=$(grep '^REPEAT_ALERT_KILLER_ENABLED=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_ENABLED" ]] && export REPEAT_ALERT_KILLER_ENABLED="$ENV_ENABLED"
    fi
    if [[ -z "${REPEAT_ALERT_KILLER_LIVE+x}" ]]; then
        ENV_LIVE=$(grep '^REPEAT_ALERT_KILLER_LIVE=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_LIVE" ]] && export REPEAT_ALERT_KILLER_LIVE="$ENV_LIVE"
    fi
    if [[ -z "${REPEAT_ALERT_KILLER_ARGS+x}" ]]; then
        ENV_ARGS=$(grep '^REPEAT_ALERT_KILLER_ARGS=' "$ENV_FILE" | cut -d= -f2- || true)
        [[ -n "$ENV_ARGS" ]] && export REPEAT_ALERT_KILLER_ARGS="$ENV_ARGS"
    fi
fi

notify() {
    # severity, subject, message. `|| true`: an undelivered alert is never a
    # reason to fail this job (notify.sh exits 1 when it could not deliver).
    local severity="$1" subject="$2" message="$3"
    bash "$SCRIPT_DIR/notify.sh" \
        --alert-type "$ALERT_TYPE" \
        --subject-id "$subject" \
        --severity "$severity" \
        --message "$message" \
        --source "repeat-alert-killer-wrapper.sh" \
        >/dev/null 2>&1 || true
}

html_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [[ "${REPEAT_ALERT_KILLER_ENABLED:-1}" == "0" ]]; then
    echo "$START_TS SKIPPED: REPEAT_ALERT_KILLER_ENABLED=0" >> "$LOG_FILE"
    echo "SUMMARY: candidates=0 filed=0 commented=0 existing=0 deferred=0 collisions=0 errors=0 (disabled)"
    exit 0
fi

MODE_ARGS=()
if [[ "${REPEAT_ALERT_KILLER_LIVE:-0}" != "1" ]]; then
    MODE_ARGS+=("--dry-run")
fi
# Deliberate word splitting: REPEAT_ALERT_KILLER_ARGS carries extra flags.
# shellcheck disable=SC2206
EXTRA_ARGS=( ${REPEAT_ALERT_KILLER_ARGS:-} )

echo "$START_TS Starting repeat-alert killer (timeout ${RUN_TIMEOUT}s, live=${REPEAT_ALERT_KILLER_LIVE:-0})..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    notify "WARNING" "wrapper" "❌ <b>Repeat-Alert-Killer (#1311): ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run repeat_alert_killer.py."
    exit 1
fi

RUN_OUT="$(mktemp)"
# RAN flips only after the routine executes. Without this trap a pre-run abort
# (partial venv, failed cd) would be silent on a nightly cadence; a clean exit
# never pages because rc=0.
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then notify "WARNING" "wrapper" "❌ <b>Repeat-Alert-Killer (#1311): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the routine executed — suspect venv activate / cd / mktemp. Host: $(hostname)"; fi' EXIT

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

EXIT_CODE=0
# Gotcha #81: under `set -e`, capture the status in the conditional command; a
# bare `$?` assignment after a failed redirected command never runs.
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/repeat_alert_killer.py" \
    ${MODE_ARGS[@]+"${MODE_ARGS[@]}"} ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} \
    > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true
cat "$RUN_OUT" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" | tail -n 1 || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"
FILED_LINES="$(grep -E '^FILED #' "$RUN_OUT" || true)"
FILED_COUNT="$(printf '%s' "$SUMMARY" | sed -n 's/.*filed=\([0-9]\{1,\}\).*/\1/p')"
ERROR_COUNT="$(printf '%s' "$SUMMARY" | sed -n 's/.*errors=\([0-9]\{1,\}\).*/\1/p')"

# Filing is the only newsworthy success: chronic alerts just became work items.
# This is NOT routine-success noise — the guard below means it fires only on a
# run that actually created GitHub issues, so a quiet night sends nothing.
#
# Severity is WARNING, not INFO, and that is deliberate: notification_policy
# maps INFO/DIGEST to DeliveryAction.BATCH, and there is no batch drain yet, so
# an INFO here would be written to alert_fires and NEVER DELIVERED — the job
# would file issues and silently tell nobody. Do not "downgrade" this to
# INFO/DIGEST until a drain exists, and do not pass --routine-success (policy
# DROPs it, which is the same silence by another route).
if [[ -n "$FILED_LINES" && "${FILED_COUNT:-0}" != "0" ]]; then
    notify "WARNING" "filed" "📌 <b>Repeat-Alert-Killer (#1311): ${FILED_COUNT} issue(s) filed</b>
<b>${SUMMARY}</b>
<pre>$(html_escape "$FILED_LINES")</pre>
Time: ${END_TS} · Host: $(hostname)"
fi

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Repeat-alert-killer completed (exit 0). ${SUMMARY}" >> "$LOG_FILE"
    if [[ -n "${ERROR_COUNT:-}" && "${ERROR_COUNT:-0}" != "0" ]]; then
        notify "WARNING" "errors" "⚠️ <b>Repeat-Alert-Killer (#1311): completed with ${ERROR_COUNT} error(s)</b>
Some candidates were skipped fail-closed (issue lookup or gh call failed).
<b>${SUMMARY}</b>
Time: ${END_TS} · Host: $(hostname)"
    fi
else
    echo "$END_TS Repeat-alert-killer FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-repeat-alert-killer FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        notify "WARNING" "wrapper" "❌ <b>Repeat-Alert-Killer (#1311): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}). Raise <code>REPEAT_ALERT_KILLER_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        notify "WARNING" "wrapper" "❌ <b>Repeat-Alert-Killer (#1311): FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
<pre>${LOG_TAIL}</pre>"
    fi
fi

exit "$EXIT_CODE"
