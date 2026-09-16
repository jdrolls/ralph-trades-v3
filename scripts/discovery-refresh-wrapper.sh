#!/bin/bash
# #1952 dependency-aware full-universe discovery evidence refresh.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$(dirname "$SCRIPT_DIR")/engine}"
PYTHON="${DISCOVERY_REFRESH_PYTHON:-$ENGINE_DIR/.venv/bin/python3}"
STATE_ROOT="${DISCOVERY_REFRESH_RUN_ROOT:-$ENGINE_DIR/state/discovery_refresh}"
RECEIPT="${DISCOVERY_REFRESH_RECEIPT:-$ENGINE_DIR/data/discovery_receipts/latest.json}"
CACHE_ROOT="${DISCOVERY_REFRESH_CACHE_ROOT:-$ENGINE_DIR/data/nt_exports/cache}"
WORKERS="${DISCOVERY_REFRESH_WORKERS:-11}"
BATCH_SIZE="${DISCOVERY_REFRESH_BATCH_SIZE:-100}"
REFRESH_LOCK="${DISCOVERY_REFRESH_LOCK:-/tmp/ralph-discovery-refresh.lock}"
WEEKEND_LOCK="${WEEKEND_REFRESH_LOCK:-/tmp/ralph-weekend-refresh.lock}"
NIGHTLY_LOCK="${NIGHTLY_BATCH_LOCK:-/tmp/ralph-nightly-batch.lock}"
# This root-user service may pause only the canonical discovery engine.  Do not
# make the systemctl target configurable through an EnvironmentFile that also
# carries operational settings.
ENGINE_UNIT="ralph-engine.service"
LOG_FILE="${DISCOVERY_REFRESH_LOG:-$ENGINE_DIR/discovery_refresh.log}"
FAILURE_MARKER="$STATE_ROOT/.failure-alerted"
ENGINE_OWNERSHIP_MARKER="${DISCOVERY_REFRESH_ENGINE_OWNERSHIP_MARKER:-$STATE_ROOT/.engine-owned-by-discovery-refresh}"

timestamp() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
log() { mkdir -p "$(dirname "$LOG_FILE")"; echo "[$(timestamp)] $*" | tee -a "$LOG_FILE"; }

notify_failure() {
    local message="$1"
    if [[ -e "$FAILURE_MARKER" ]]; then
        return 0
    fi
    mkdir -p "$STATE_ROOT"
    local rc=0
    "$SCRIPT_DIR/notify.sh" --type discovery_refresh_failed --subject discovery_refresh \
        --severity CRITICAL --source scripts/discovery-refresh-wrapper.sh \
        --message "$message" --parse-mode HTML --timeout 30 >/dev/null 2>&1 || rc=$?
    if [[ "$rc" -eq 0 ]]; then
        : > "$FAILURE_MARKER"
    else
        log "ERROR: discovery refresh failure alert delivery failed (notify.sh rc=$rc)"
    fi
}

notify_recovery() {
    [[ -e "$FAILURE_MARKER" ]] || return 0
    local rc=0
    "$SCRIPT_DIR/notify.sh" --type discovery_refresh_recovered --subject discovery_refresh \
        --severity INFO --source scripts/discovery-refresh-wrapper.sh \
        --message "✅ <b>Discovery refresh recovered</b>: a complete run succeeded after the prior failure episode." \
        --parse-mode HTML --timeout 30 >/dev/null 2>&1 || rc=$?
    if [[ "$rc" -eq 0 ]]; then
        rm -f "$FAILURE_MARKER"
    else
        log "WARN: discovery refresh recovery alert delivery failed (notify.sh rc=$rc); preserving marker"
    fi
}

if ! [[ "$WORKERS" =~ ^([1-9]|1[01])$ ]]; then
    log "ERROR: DISCOVERY_REFRESH_WORKERS must be 1..11 (got '$WORKERS')"
    notify_failure "❌ <b>Discovery refresh configuration invalid</b>: worker count must be 1..11."
    exit 64
fi
if ! [[ "$BATCH_SIZE" =~ ^[1-9][0-9]*$ ]] || (( BATCH_SIZE > 500 )); then
    log "ERROR: DISCOVERY_REFRESH_BATCH_SIZE must be 1..500 (got '$BATCH_SIZE')"
    notify_failure "❌ <b>Discovery refresh configuration invalid</b>: batch size must be 1..500."
    exit 64
fi
if [[ ! -x "$PYTHON" ]]; then
    log "ERROR: required engine interpreter is unavailable: $PYTHON"
    notify_failure "❌ <b>Discovery refresh failed</b>: engine interpreter is unavailable."
    exit 69
fi

# Match the established acquisition order in weekend_winner_refresh.sh.
exec 7>"$REFRESH_LOCK"
flock -n 7 || { log "DEFERRED: another discovery refresh owns $REFRESH_LOCK"; exit 75; }
exec 8>"$WEEKEND_LOCK"
flock -n 8 || { log "DEFERRED: winner refresh owns $WEEKEND_LOCK"; exit 75; }
exec 9>"$NIGHTLY_LOCK"
flock -n 9 || { log "DEFERRED: nightly batch owns $NIGHTLY_LOCK"; exit 75; }

# The attended #1942 capture predates the shared-lock protocol.  Do not starve
# or kill operator work; retry after it leaves instead.
if pgrep -f '[/]issue1942_parallel_capture.py|[/]discovery_capture.py' >/dev/null 2>&1; then
    log "DEFERRED: an attended discovery capture is still running"
    exit 75
fi

ENGINE_WAS_ACTIVE=false
if systemctl --user is-active --quiet "$ENGINE_UNIT"; then
    ENGINE_WAS_ACTIVE=true
    # Write ownership before stopping the engine.  ExecStopPost invokes the
    # restore helper even when systemd escalates TERM to KILL, where this shell
    # trap cannot run.  The marker is removed only after a verified restore.
    mkdir -p "$STATE_ROOT"
    OWNERSHIP_TMP="${ENGINE_OWNERSHIP_MARKER}.tmp.$$"
    printf 'unit=%s\nowner_pid=%s\nstarted_at=%s\n' "$ENGINE_UNIT" "$$" "$(timestamp)" > "$OWNERSHIP_TMP"
    mv -f -- "$OWNERSHIP_TMP" "$ENGINE_OWNERSHIP_MARKER"
    if ! systemctl --user stop "$ENGINE_UNIT"; then
        log "ERROR: could not pause $ENGINE_UNIT"
        notify_failure "❌ <b>Discovery refresh failed</b>: could not pause ${ENGINE_UNIT}."
        exit 1
    fi
    if systemctl --user is-active --quiet "$ENGINE_UNIT"; then
        log "ERROR: $ENGINE_UNIT remained active after stop"
        notify_failure "❌ <b>Discovery refresh failed</b>: ${ENGINE_UNIT} remained active after pause."
        exit 1
    fi
fi

restore_engine() {
    local rc=$?
    trap - EXIT TERM INT
    if [[ "$ENGINE_WAS_ACTIVE" == "true" ]]; then
        if systemctl --user start "$ENGINE_UNIT" && systemctl --user is-active --quiet "$ENGINE_UNIT"; then
            rm -f -- "$ENGINE_OWNERSHIP_MARKER"
        else
            log "ERROR: could not restore $ENGINE_UNIT"
            notify_failure "🆘 <b>Discovery refresh could not restore ${ENGINE_UNIT}</b>. Manual intervention required."
            [[ "$rc" -ne 0 ]] || rc=1
        fi
    fi
    exit "$rc"
}
trap restore_engine EXIT
trap 'log "Received termination signal"; exit 143' TERM INT

ARGS=(--receipt "$RECEIPT" --cache-root "$CACHE_ROOT" --run-root "$STATE_ROOT" --workers "$WORKERS" --batch-size "$BATCH_SIZE")
if [[ "${DISCOVERY_REFRESH_PUBLISH:-0}" == "1" ]]; then
    ARGS+=(--publish)
fi
log "START generation receipt=$RECEIPT workers=$WORKERS publish=${DISCOVERY_REFRESH_PUBLISH:-0}"
EXIT_CODE=0
nice -n 10 "$PYTHON" -u "$SCRIPT_DIR/discovery_refresh.py" "${ARGS[@]}" \
    >>"$LOG_FILE" 2>&1 || EXIT_CODE=$?
if [[ "$EXIT_CODE" -ne 0 ]]; then
    log "FAILED exit=$EXIT_CODE"
    LOG_TAIL="$(tail -n 15 "$LOG_FILE" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    notify_failure "❌ <b>Discovery refresh failed</b> (exit ${EXIT_CODE}).<pre>${LOG_TAIL}</pre>"
    exit "$EXIT_CODE"
fi
notify_recovery
log "COMPLETE"
