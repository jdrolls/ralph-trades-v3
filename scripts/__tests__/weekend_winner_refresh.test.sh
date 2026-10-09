#!/usr/bin/env bash
# Hermetic regression coverage for weekend winner refresh issues #1199, #1276, #1277.
set -uo pipefail

# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT/scripts/weekend_winner_refresh.sh"
BASH_RUNNER=(bash)
if shopt -s patsub_replacement 2>/dev/null; then BASH_RUNNER=(bash -O patsub_replacement); fi
PASS=0; FAIL=0
ok() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

make_fixture() {
    FIXTURE="$(mktemp -d "$ROOT/.weekend-winner-refresh.XXXXXX")"
    mkdir -p "$FIXTURE/engine/data/nt_exports/cache" "$FIXTURE/engine/state" "$FIXTURE/bin"
    printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$FIXTURE/engine/.env"
    touch "$FIXTURE/engine/data/nt_exports/cache/ES_stitched.parquet"
    cat > "$FIXTURE/bin/psql" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$PSQL_LOG"
if [[ "$*" == *winner_score_history* ]]; then
    # The progress watchdog asks for two columns (count + EXTRACT); the AC5 coverage
    # report asks for the bare refreshed count. Distinct consumers, distinct stubs.
    if [[ "$*" == *EXTRACT* ]]; then
        [[ "${WATCHDOG_QUERY_FAIL:-0}" == 1 ]] && exit 7
        echo "${WATCHDOG_PROGRESS:-0|0}"
        exit 0
    fi
    [[ "${REFRESHED_COUNT_FAIL:-0}" == 1 ]] && exit 7
    echo "${REFRESHED_COUNT:-1100}"
    exit 0
fi
if [[ "$*" == *"count(*) FROM winners"* ]]; then
    [[ "${COHORT_SIZE_FAIL:-0}" == 1 ]] && exit 7
    # The surviving-cohort query is the one carrying the split_part instrument filter; the
    # unfiltered one sizes the whole stale population. The ceiling compares the two.
    if [[ "$*" == *split_part* ]]; then echo "${COHORT_SIZE:-1200}"; else echo "${COHORT_SIZE_TOTAL:-1200}"; fi
    exit 0
fi
[[ "${CASE_MODE:-}" == query-fail ]] && exit 7
case "${CASE_MODE:-}" in
    partial) printf 'ES\nNQ\nCL\nYM\n' ;;
    ceiling) printf 'ES\nNQ\nCL\n' ;;
    all-excluded) printf 'ES\nNQ\n' ;;
    *) echo ES ;;
esac
EOF
    cat > "$FIXTURE/bin/python" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$PYTHON_LOG"
if [[ "$1" == "-" ]]; then
    case "${CASE_MODE:-}" in
        thin) echo 'EXCLUDE|ES|span 59.0d<60.0d'; echo 'SURVIVING|'; echo 'COHORT|1|1'; exit 0 ;;
        unreadable) echo 'EXCLUDE|ES|parquet unreadable'; echo 'SURVIVING|'; echo 'COHORT|1|1'; exit 0 ;;
        stale-mtime) echo 'OK|ES|span=301.0d'; echo 'ERROR|newest cohort parquet is 49.0h old'; echo 'SURVIVING|ES'; echo 'COHORT|1|0'; exit 1 ;;
        abort-after-pass) echo 'OK|ES|span=301.0d'; echo 'OK|newest-cache|age=0.0h'; echo 'SURVIVING|ES'; echo 'COHORT|1|0'; kill -ABRT $$ ;;
        abort-silent) kill -ABRT $$ ;;
        escape) echo 'ERROR|A<B&C>D'; echo 'SURVIVING|ES'; echo 'COHORT|1|0'; exit 1 ;;
        warning) echo 'WARNING|ES: span 123.0d is below target 300.0d'; echo 'SURVIVING|ES'; echo 'COHORT|1|0'; exit 0 ;;
        partial) echo 'OK|ES|span=301.0d'; echo 'EXCLUDE|NQ|span 28.0d is below hard floor 60.0d'; echo 'OK|CL|span=301.0d'; echo 'OK|YM|span=301.0d'; echo 'SURVIVING|ES,CL,YM'; echo 'COHORT|4|1'; exit 0 ;;
        all-excluded) echo 'EXCLUDE|ES|missing ES_stitched.parquet'; echo 'EXCLUDE|NQ|missing NQ_stitched.parquet'; echo 'SURVIVING|'; echo 'COHORT|2|2'; exit 0 ;;
        malformed-cohort) echo "OK|ES|span=301.0d"; echo "SURVIVING|ES'); DROP TABLE winners; --"; echo 'COHORT|1|0'; exit 0 ;;
        ceiling) echo 'OK|ES|span=301.0d'; echo 'EXCLUDE|NQ|missing NQ_stitched.parquet'; echo 'OK|CL|span=301.0d'; echo 'SURVIVING|ES,CL'; echo 'COHORT|3|1'; exit 0 ;;
        *) echo 'OK|ES|span=301.0d'; echo 'OK|newest-cache|age=0.0h'; echo 'SURVIVING|ES'; echo 'COHORT|1|0'; exit 0 ;;
    esac
fi
[[ "$*" == *"bulk_refresh_winners.py --all"* ]] || exit 9
sleep "${BULK_SLEEP:-0}"
[[ "${CASE_MODE:-}" == bulk-fail ]] && exit 6
exit 0
EOF
    cat > "$FIXTURE/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$SYSTEMCTL_LOG"
case "$2" in
    show)
        if [[ "${NEVER_ACTIVE:-0}" == 1 && -f "${SYSTEMCTL_STATE}.started" ]]; then echo inactive
        elif [[ "${ENGINE_ACTIVE:-1}" == 1 && ! -f "${SYSTEMCTL_STATE}.stopped" ]]; then echo active
        else echo inactive; fi
        exit 0 ;;
    stop) [[ "${CASE_MODE:-}" == stop-fail ]] && exit 5; touch "${SYSTEMCTL_STATE}.stopped"; exit 0 ;;
    start) rm -f "${SYSTEMCTL_STATE}.stopped"; touch "${SYSTEMCTL_STATE}.started"; exit 0 ;;
esac
exit 0
EOF
    cat > "$FIXTURE/bin/curl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$CURL_LOG"
for arg in "$@"; do [[ "$arg" == text=* ]] && printf '%s\n' "${arg#text=}" >> "$CURL_TEXT_LOG"; done
printf '%s\n' "${CURL_HTTP_CODE:-200}"
exit "${CURL_EXIT_CODE:-0}"
EOF
    cat > "$FIXTURE/bin/timeout" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$TIMEOUT_LOG"
shift
exec "$@"
EOF
    cat > "$FIXTURE/bin/flock" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "${FLOCK_LOG:-/dev/null}"
[[ "${FLOCK_FAIL_FD:-}" == "${!#}" ]] && exit 1
# Simulates a sweep that completed while this run waited on the lock.
[[ -n "${FLOCK_TOUCH_ON_ACQUIRE:-}" ]] && touch "$FLOCK_TOUCH_ON_ACQUIRE"
exit 0
EOF
    # Issue #1781: notify.sh resolves its audit-writer interpreter via
    # RALPH_NOTIFY_PYTHON, so this stub transcripts the exact argv/stdin each
    # notify.py --log-only invocation receives (and keeps the envelope-builder
    # call silent). Hermetic: no real writer, no real DB, no real network.
    cat > "$FIXTURE/bin/notify-py" <<'EOF'
#!/usr/bin/env bash
if [[ "$*" == *alert_envelope.py* || "$1" == "-c" ]]; then exit 0; fi
{ printf 'ARGV: %s\n' "$*"; printf 'STDIN: '; cat; printf '\n'; } >> "$NOTIFY_PY_LOG"
exit 0
EOF
    chmod +x "$FIXTURE/bin/"*
}

run_wrapper() {
    local mode="$1"; shift
    CASE_MODE="$mode" ENGINE_ACTIVE="${ENGINE_ACTIVE:-1}" NEVER_ACTIVE="${NEVER_ACTIVE:-0}" FLOCK_FAIL_FD="${FLOCK_FAIL_FD:-}" FLOCK_LOG="$FIXTURE/flock.log" FLOCK_TOUCH_ON_ACQUIRE="${FLOCK_TOUCH_ON_ACQUIRE:-}" WEEKEND_REFRESH_LOCK_WAIT_SECONDS="${WEEKEND_REFRESH_LOCK_WAIT_SECONDS:-64800}" CURL_EXIT_CODE="${CURL_EXIT_CODE:-0}" CURL_HTTP_CODE="${CURL_HTTP_CODE:-200}" \
    TELEGRAM_BOT_TOKEN=stub-token TELEGRAM_CHAT_ID=stub-chat \
    WATCHDOG_QUERY_FAIL="${WATCHDOG_QUERY_FAIL:-0}" WATCHDOG_PROGRESS="${WATCHDOG_PROGRESS:-0|0}" REFRESHED_COUNT="${REFRESHED_COUNT:-1100}" REFRESHED_COUNT_FAIL="${REFRESHED_COUNT_FAIL:-0}" BULK_SLEEP="${BULK_SLEEP:-0}" COHORT_SIZE="${COHORT_SIZE:-1200}" COHORT_SIZE_TOTAL="${COHORT_SIZE_TOTAL:-1200}" COHORT_SIZE_FAIL="${COHORT_SIZE_FAIL:-0}" \
    SYSTEMCTL_LOG="$FIXTURE/systemctl.log" SYSTEMCTL_STATE="$FIXTURE/systemctl-state" PSQL_LOG="$FIXTURE/psql.log" PYTHON_LOG="$FIXTURE/python.log" TIMEOUT_LOG="$FIXTURE/timeout.log" CURL_LOG="$FIXTURE/curl.log" CURL_TEXT_LOG="$FIXTURE/curl-text.log" \
    RALPH_NOTIFY_PYTHON="$FIXTURE/bin/notify-py" NOTIFY_PY_LOG="$FIXTURE/notify-py.log" \
    WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS="${WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS:-}" WEEKEND_REFRESH_MAX_EXCLUDED_PCT="${WEEKEND_REFRESH_MAX_EXCLUDED_PCT:-25}" WEEKEND_REFRESH_TIMEOUT="${WEEKEND_REFRESH_TIMEOUT:-0}" \
    WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS="${WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS:-0}" WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS="${WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS:-3600}" WEEKEND_REFRESH_STALL_MINUTES="${WEEKEND_REFRESH_STALL_MINUTES:-45}" WEEKEND_REFRESH_QUIESCE_ATTEMPTS="${WEEKEND_REFRESH_QUIESCE_ATTEMPTS:-2}" WEEKEND_REFRESH_QUIESCE_SLEEP="${WEEKEND_REFRESH_QUIESCE_SLEEP:-0}" \
    PATH="$FIXTURE/bin:$PATH" RALPH_ENGINE_DIR="$FIXTURE/engine" WEEKEND_REFRESH_PSQL="$FIXTURE/bin/psql" WEEKEND_REFRESH_PYTHON="$FIXTURE/bin/python" WEEKEND_REFRESH_SYSTEMCTL="$FIXTURE/bin/systemctl" WEEKEND_REFRESH_LOG="$FIXTURE/log" \
    WEEKEND_REFRESH_CACHE_DIR="$FIXTURE/engine/data/nt_exports/cache" WEEKEND_REFRESH_STATE_DIR="$FIXTURE/engine/state" WEEKEND_REFRESH_LOCK="$FIXTURE/weekend.lock" NIGHTLY_BATCH_LOCK="$FIXTURE/nightly.lock" WEEKEND_REFRESH_COMPLETION_MARKER="$FIXTURE/engine/state/complete" \
    "${BASH_RUNNER[@]}" "$SCRIPT" "$@" >"$FIXTURE/wrapper.out" 2>&1
}

assert_preflight_failure() {
    local name="$1" mode="$2" rc=0
    make_fixture; run_wrapper "$mode" || rc=$?
    if [[ "$rc" -ne 0 ]] && ! grep -q -- ' stop ' "$FIXTURE/systemctl.log" 2>/dev/null && ! grep -q -- ' show ' "$FIXTURE/systemctl.log" 2>/dev/null && [[ -s "$FIXTURE/curl.log" ]]; then ok "$name"; else bad "$name (rc=$rc; output=$(cat "$FIXTURE/wrapper.out" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}

zero_column_inspector_uses_index_rows() {
    if grep -Fq 'frame = pd.read_parquet(path, columns=[])' "$SCRIPT" && ! grep -Fq 'if frame.empty:' "$SCRIPT" && grep -Fq 'if len(frame.index) == 0:' "$SCRIPT"; then ok 'preflight inspector uses index row count for zero-column parquet reads'; else bad 'preflight inspector regression'; fi
}
preflight_notification_failure_still_aborts() {
    local rc=0; make_fixture; CURL_EXIT_CODE=7 run_wrapper thin || rc=$?
    # Count DELIVERY ATTEMPTS, not log lines: notify.sh now expands the legacy `%0A`
    # separator into a real newline (issue #1342), so one attempt spans several lines.
    if [[ "$rc" -ne 0 ]] && ! grep -q -- ' show ' "$FIXTURE/systemctl.log" 2>/dev/null && [[ "$(grep -c 'sendMessage' "$FIXTURE/curl.log")" -eq 2 ]]; then ok 'preflight abort retries failed Telegram delivery'; else bad "preflight notification failure (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
preflight_diagnostic_escaping() {
    local rc=0 text escaped; make_fixture; run_wrapper escape || rc=$?; text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"; escaped="${text#*<pre>}"; escaped="${escaped%%</pre>*}"
    if [[ "$rc" -ne 0 && "$escaped" == 'ERROR|A&lt;B&amp;C&gt;D'* ]]; then ok 'preflight escapes <, &, and > exactly'; else bad "preflight escaping (rc=$rc; escaped=$escaped)"; fi
    rm -rf "$FIXTURE"
}
marker_mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1"; }
completion_marker_skip_avoids_all_work() {
    local rc=0; make_fixture; touch "$FIXTURE/engine/state/complete"; WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/psql.log" && ! -s "$FIXTURE/python.log" && ! -s "$FIXTURE/curl.log" ]]; then ok 'fresh completion marker skips all work'; else bad "fresh marker skip (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
stale_completion_marker_runs_and_is_rewritten() {
    local rc=0 mtime=0; make_fixture; touch -t 200001010000 "$FIXTURE/engine/state/complete"; WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?; mtime="$(marker_mtime "$FIXTURE/engine/state/complete")"
    if [[ "$rc" -eq 0 ]] && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" && [[ "$mtime" -gt 946684800 ]]; then ok 'stale completion marker proceeds and is rewritten'; else bad "stale marker run (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
missing_completion_marker_runs() {
    local rc=0; make_fixture; WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" && [[ -f "$FIXTURE/engine/state/complete" ]]; then ok 'missing completion marker runs'; else bad "missing marker run (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
completion_marker_guard_is_disabled_by_default() {
    local rc=0; make_fixture; touch "$FIXTURE/engine/state/complete"; run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log"; then ok 'completion marker guard is disabled by default'; else bad "default guard posture (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
success_reaches_refresh_and_restart() {
    local rc=0; make_fixture; run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q -- '--user stop ralph-engine' "$FIXTURE/systemctl.log" && grep -q -- '--user start ralph-engine' "$FIXTURE/systemctl.log" && grep -q -- '--stale-first' "$FIXTURE/python.log" && [[ -f "$FIXTURE/engine/state/complete" ]]; then ok 'success stops, stale-first refreshes, marks completion, and restarts'; else bad "success path (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
warning_is_nonfatal() { local rc=0; make_fixture; run_wrapper warning || rc=$?; [[ "$rc" -eq 0 && -f "$FIXTURE/engine/state/complete" ]] && ok 'cache warning is nonfatal' || bad "warning path (rc=$rc)"; rm -rf "$FIXTURE"; }
refresh_failure_restarts_without_marker() { local rc=0; make_fixture; run_wrapper bulk-fail || rc=$?; if [[ "$rc" -eq 6 && -f "$FIXTURE/systemctl-state.started" && ! -f "$FIXTURE/engine/state/complete" ]]; then ok 'failed sweep restarts without completion marker'; else bad "failed sweep posture (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
# Issue #1872: contention is waited out (bounded flock -w), and a skip is silent only
# while the last full-population sweep is fresh; a stale or missing marker pages.
lock_contention_skips() { local fd="$1" label="$2" rc=0; make_fixture; printf '{"coverage":"full"}\n' > "$FIXTURE/engine/state/complete"; FLOCK_FAIL_FD="$fd" run_wrapper healthy || rc=$?; if [[ "$rc" -eq 0 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/python.log" && ! -s "$FIXTURE/curl.log" ]]; then ok "$label contention skips silently while the last sweep is fresh"; else bad "$label contention (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
lock_contention_pages_when_stale() {
    local fd="$1" label="$2" rc=0; make_fixture; touch -t 200001010000 "$FIXTURE/engine/state/complete"; FLOCK_FAIL_FD="$fd" run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 75 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/python.log" ]] \
        && grep -q 'Weekend Refresh STARVED' "$FIXTURE/curl-text.log" && ! grep -q 'Weekend Refresh: FAILED' "$FIXTURE/curl-text.log" \
        && [[ "$(grep -c 'Weekend Refresh' "$FIXTURE/curl-text.log")" -eq 1 ]]; then
        ok "$label starvation with a stale sweep pages once and leaves the engine alone"
    else bad "$label stale starvation (rc=$rc; text=$(cat "$FIXTURE/curl-text.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
lock_contention_pages_when_never_completed() {
    local rc=0; make_fixture; rm -f "$FIXTURE/engine/state/complete"; FLOCK_FAIL_FD=8 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 75 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'Weekend Refresh STARVED' "$FIXTURE/curl-text.log" && grep -q 'never ago' "$FIXTURE/curl-text.log"; then ok 'starvation with no completed sweep on record pages'; else bad "never-completed starvation (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
lock_contention_pages_when_last_sweep_partial() {
    local rc=0; make_fixture; printf '{"coverage":"partial"}\n' > "$FIXTURE/engine/state/complete"; FLOCK_FAIL_FD=8 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 75 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'Weekend Refresh STARVED' "$FIXTURE/curl-text.log"; then ok 'a fresh but partial-coverage marker does not suppress the starvation page'; else bad "partial-marker starvation (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
lock_acquisition_waits_with_configured_bound() {
    local rc=0; make_fixture; WEEKEND_REFRESH_LOCK_WAIT_SECONDS=1234 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -qx -- '-w 1234 8' "$FIXTURE/flock.log" && grep -qx -- '-w 1234 9' "$FIXTURE/flock.log"; then ok 'both locks are acquired with the bounded wait, not -n'; else bad "lock wait argv (rc=$rc; $(cat "$FIXTURE/flock.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
catchup_rechecks_marker_after_waiting() {
    local rc=0; make_fixture; touch -t 200001010000 "$FIXTURE/engine/state/complete"
    FLOCK_TOUCH_ON_ACQUIRE="$FIXTURE/engine/state/complete" WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 && -s "$FIXTURE/flock.log" && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/python.log" ]]; then ok 'catch-up that waited out a completing sweep skips instead of re-running'; else bad "post-lock marker recheck (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
lock_wait_tunable_is_validated() {
    local rc=0; make_fixture; WEEKEND_REFRESH_LOCK_WAIT_SECONDS=forever run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/flock.log" ]]; then ok 'non-numeric lock wait aborts before any lock or engine touch'; else bad "lock wait validation (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
partial_exclusion_proceeds() {
    local rc=0 args; make_fixture; run_wrapper partial || rc=$?; args="$(cat "$FIXTURE/python.log")"
    if [[ "$rc" -eq 0 && "$args" == *'--instruments ES,CL,YM'* && "$args" != *'--instruments ES,NQ,CL,YM'* && -f "$FIXTURE/systemctl-state.started" ]]; then ok 'partial exclusion refreshes surviving instruments only'; else bad "partial exclusion (rc=$rc; args=$args)"; fi
    rm -rf "$FIXTURE"
}
all_excluded_aborts() { local rc=0; make_fixture; run_wrapper all-excluded || rc=$?; if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && [[ -s "$FIXTURE/curl.log" ]]; then ok 'all exclusions abort before engine access'; else bad "all excluded (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
ceiling_breach_aborts() { local rc=0; make_fixture; COHORT_SIZE_TOTAL=1200 COHORT_SIZE=800 run_wrapper ceiling || rc=$?; if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q '33%' "$FIXTURE/curl.log"; then ok 'exclusion ceiling breach aborts with percentage'; else bad "ceiling breach (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
ceiling_honoured_just_under_limit() { local rc=0; make_fixture; WEEKEND_REFRESH_MAX_EXCLUDED_PCT=34 COHORT_SIZE_TOTAL=1200 COHORT_SIZE=800 run_wrapper ceiling || rc=$?; if [[ "$rc" -eq 0 ]] && grep -q 'bulk_refresh_winners.py --all' "$FIXTURE/python.log"; then ok 'raised ceiling permits partial cohort'; else bad "ceiling honoured (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
unbounded_by_default() { local rc=0; make_fixture; run_wrapper healthy || rc=$?; if [[ "$rc" -eq 0 && ! -s "$FIXTURE/timeout.log" ]] && grep -q 'bulk_refresh_winners.py --all' "$FIXTURE/python.log"; then ok 'default refresh is unbounded'; else bad "unbounded default (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
explicit_timeout_override_wraps() { local rc=0; make_fixture; WEEKEND_REFRESH_TIMEOUT=60 run_wrapper healthy || rc=$?; if [[ "$rc" -eq 0 ]] && grep -q '^60 ' "$FIXTURE/timeout.log"; then ok 'explicit timeout override wraps refresh'; else bad "timeout override (rc=$rc)"; fi; rm -rf "$FIXTURE"; }
watchdog_stall_alerts_once() {
    local rc=0; make_fixture; BULK_SLEEP=1 WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=1 WEEKEND_REFRESH_STALL_MINUTES=0 WATCHDOG_PROGRESS='4|1' run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && [[ "$(grep -c 'Weekend Refresh STALL' "$FIXTURE/curl.log")" -eq 1 ]]; then ok 'watchdog sends one stall alert without killing refresh'; else bad "watchdog stall (rc=$rc; curl=$(cat "$FIXTURE/curl.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
watchdog_reports_winner_total_not_instrument_count() {
    local rc=0; make_fixture; BULK_SLEEP=1 WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=1 COHORT_SIZE=1200 WATCHDOG_PROGRESS='300|1' run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q 'Refresh cohort size: 1200/1200 stale winners' "$FIXTURE/log" && grep -q 'processed 300/1200' "$FIXTURE/log"; then ok 'watchdog denominator is the winner count, not the instrument count'; else bad "watchdog total (rc=$rc; log=$(grep -i 'watchdog\|cohort size' "$FIXTURE/log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
watchdog_stalls_before_first_commit() {
    local rc=0; make_fixture; BULK_SLEEP=2 WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=1 WEEKEND_REFRESH_STALL_MINUTES=0 WATCHDOG_PROGRESS='0|-1' run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q 'Weekend Refresh STALL' "$FIXTURE/curl.log"; then ok 'a refresh that never commits its first winner still trips the stall alert'; else bad "pre-first-commit stall (rc=$rc; curl=$(grep -c STALL "$FIXTURE/curl.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
cohort_sizing_failure_fails_closed() {
    # A ceiling that cannot measure must not let the sweep proceed on the coarser root share —
    # that is how a transient DB fault would stop the engine and silently under-refresh.
    local rc=0; make_fixture; COHORT_SIZE_FAIL=1 run_wrapper healthy || rc=$?
    # python.log is non-empty here: the preflight heredoc already ran. What must NOT appear is
    # the bulk refresh itself, and the engine must never have been touched.
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && ! grep -q 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" && grep -q 'could not size the winner cohort' "$FIXTURE/log"; then ok 'cohort-sizing failure fails closed before the engine is touched'; else bad "cohort sizing failure (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
malformed_surviving_cohort_aborts() {
    local rc=0; make_fixture; run_wrapper malformed-cohort || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'malformed surviving cohort' "$FIXTURE/log"; then ok 'malformed surviving cohort aborts before engine access'; else bad "malformed cohort (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
watchdog_query_failure_is_nonfatal() {
    local rc=0; make_fixture; BULK_SLEEP=1 WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=1 WATCHDOG_QUERY_FAIL=1 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q 'watchdog progress query failed' "$FIXTURE/log"; then ok 'watchdog query failure is loud and nonfatal'; else bad "watchdog query failure (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
engine_resume_assertion() {
    local rc=0; make_fixture; NEVER_ACTIVE=1 run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 ]] && grep -q 'Engine restart FAILED' "$FIXTURE/curl.log"; then ok 'engine restart requires active state'; else bad "engine restart assertion (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}

# --- guards added from the cross-vendor review of PR #1282 ---
excluded_mtime_does_not_mask_stale_survivors() {
    # Structural assertion (the stub harness replaces python wholesale, so the heredoc's own
    # logic is not otherwise reachable): only surviving files may feed the global mtime check.
    if grep -Fq 'file_mtime = path.stat().st_mtime' "$SCRIPT" && grep -Fq 'mtimes.append(file_mtime)' "$SCRIPT" && ! grep -Fq 'mtimes.append(path.stat().st_mtime)' "$SCRIPT"; then ok 'global freshness check consumes surviving-file mtimes only'; else bad 'excluded-file mtime can still mask stale survivors'; fi
}
low_root_share_but_high_winner_share_aborts() {
    # 1 of 4 roots excluded clears a 25% ROOT ceiling, but that root holds two-thirds of the
    # winners. The ceiling must fail closed on the winner share, which is the population the
    # completion marker claims to have refreshed.
    local rc=0; make_fixture; COHORT_SIZE_TOTAL=1200 COHORT_SIZE=400 run_wrapper partial || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'excluded winner share 66%' "$FIXTURE/log"; then ok 'ceiling fails closed on winner share even when the root share passes'; else bad "winner-share ceiling (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
nonnumeric_tunable_aborts_before_engine_touch() {
    local rc=0; make_fixture; WEEKEND_REFRESH_QUIESCE_ATTEMPTS=oops run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/python.log" ]]; then ok 'a non-numeric tunable aborts before the engine can be stopped'; else bad "tunable validation (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
sigterm_during_refresh_restarts_engine() {
    # An unbounded run makes `systemctl stop` a routine operation. Bash defers traps during a
    # FOREGROUND command, so this asserts the refresh is waited on, not run in the foreground.
    local rc=0 pid script_pid="" survivors=0; make_fixture
    # A distinctive duration so the survivor check cannot collide with unrelated sleeps.
    BULK_SLEEP=98765 run_wrapper healthy & pid=$!
    # $pid is run_wrapper's subshell; the wrapper script itself is its child. Signal the
    # script, not the subshell, or the trap under test never sees anything.
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        script_pid="$(pgrep -P "$pid" 2>/dev/null | head -1)"
        [[ -n "$script_pid" ]] && break
        sleep 0.5
    done
    sleep 2
    kill -TERM "${script_pid:-$pid}" 2>/dev/null
    wait "$pid" 2>/dev/null || rc=$?
    sleep 1
    # Killing only the subshell PID would leave the scorer (and its pool) alive while cleanup
    # restarts the engine. The process-group kill must reap the whole tree.
    survivors="$(pgrep -f 'sleep 98765' 2>/dev/null | wc -l | tr -d ' ')"
    pkill -f 'sleep 98765' 2>/dev/null
    if [[ "$rc" -ne 0 && "$survivors" -eq 0 ]] && grep -q 'Received SIGTERM; stopping refresh' "$FIXTURE/log" && grep -q -- '--user start ralph-engine' "$FIXTURE/systemctl.log"; then ok 'SIGTERM reaps the whole scorer process group and restarts the engine'; else bad "sigterm handling (rc=$rc; survivors=$survivors)"; fi
    rm -rf "$FIXTURE"
}

ceiling_rejects_rounded_down_breach() {
    # 26/101 excluded floors to 25% and would slip under a 25% ceiling on a percentage
    # comparison; the product comparison must catch the true 25.74%.
    local rc=0; make_fixture; COHORT_SIZE_TOTAL=101 COHORT_SIZE=75 run_wrapper partial || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'exceeds ceiling' "$FIXTURE/log"; then ok 'ceiling catches a breach that rounds down to exactly the limit'; else bad "rounded-down ceiling breach (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
ceiling_allows_exactly_at_limit() {
    # 25/100 is exactly 25% and must still pass — `>` not `>=`.
    local rc=0; make_fixture; COHORT_SIZE_TOTAL=100 COHORT_SIZE=75 run_wrapper partial || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q 'bulk_refresh_winners.py --all' "$FIXTURE/python.log"; then ok 'an exclusion share exactly at the ceiling is allowed'; else bad "at-limit ceiling (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
nan_freshness_tunable_is_rejected() {
    # float("nan") makes `newest_age_hours >= nan` false, silently disabling the global
    # stale-cache gate. The integer validation must reject it before the engine is touched.
    local rc=0; make_fixture; WEEKEND_REFRESH_MAX_MTIME_HOURS=nan run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" && ! -s "$FIXTURE/python.log" ]]; then ok 'a nan freshness threshold is rejected before the engine is touched'; else bad "nan tunable (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
leading_zero_tunable_is_rejected() {
    local rc=0; make_fixture; WEEKEND_REFRESH_QUIESCE_ATTEMPTS=08 run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]]; then ok 'a leading-zero tunable is rejected rather than read as bad octal'; else bad "leading-zero tunable (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}

# --- issue #1762: preflight judgment follows the emitted verdict, severities are graded ----
preflight_teardown_abort_after_pass_proceeds() {
    # The pyarrow teardown abort (issue #1762, journal: "terminate called without an active
    # exception", exit 134) happens AFTER the verdict is on the wire. A complete PASS verdict
    # must survive it, loudly — otherwise a healthy cache destroys the nightly sweep.
    local rc=0; make_fixture; run_wrapper abort-after-pass || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" \
        && grep -q 'aborted (exit 134) AFTER emitting a complete PASS verdict' "$FIXTURE/log" \
        && grep -q 'cache preflight passed' "$FIXTURE/log"; then
        ok 'a teardown abort after a complete PASS verdict proceeds loudly on the verdict'
    else bad "abort-after-pass proceed (rc=$rc; log=$(tail -5 "$FIXTURE/log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
preflight_silent_abort_fails_closed() {
    # A crash that loses the buffered verdict (SIGABRT before flush) must behave exactly like
    # the old exit-code gate: no verdict, no refresh, engine untouched.
    local rc=0; make_fixture; run_wrapper abort-silent || rc=$?
    if [[ "$rc" -eq 134 && ! -s "$FIXTURE/systemctl.log" ]] && grep -q 'PREFLIGHT FAILED' "$FIXTURE/curl.log"; then
        ok 'a verdict-loss crash still fails closed before the engine is touched'
    else bad "abort-silent fail-closed (rc=$rc; out=$(cat "$FIXTURE/wrapper.out" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}
preflight_exits_without_interpreter_teardown() {
    # Structural assertion (the stub harness replaces python wholesale): the reader must flush
    # explicitly and leave via os._exit so the pyarrow thread-pool teardown cannot abort after
    # a passing verdict.
    if grep -Fq 'sys.stdout.flush()' "$SCRIPT" && grep -Fq 'sys.stderr.flush()' "$SCRIPT" \
        && grep -Fq 'os._exit(1 if global_fatals else 0)' "$SCRIPT" \
        && ! grep -Fq 'raise SystemExit(1 if global_fatals else 0)' "$SCRIPT"; then
        ok 'preflight reader exits via explicit flush + os._exit, skipping native teardown'
    else bad 'preflight reader still relies on interpreter teardown'; fi
}
sweep_notification_severities_are_graded() {
    # Structural assertion: failures keep the CRITICAL default, the stall is WARNING, and
    # routine start/heartbeat/completion traffic is INFO so the chronic-CRITICAL promoter
    # (#1312) no longer counts successful sweeps as unresolved emergencies.
    if grep -Fq 'local sev="${2:-CRITICAL}"' "$SCRIPT" \
        && grep -Fq -- '--severity "$sev"' "$SCRIPT" \
        && grep -Fq 'restart engine" INFO' "$SCRIPT" \
        && grep -Fq 'ETA ${eta}." INFO' "$SCRIPT" \
        && grep -Fq 'refresh remains running." WARNING' "$SCRIPT" \
        && grep -Fq '"$COMPLETION_SEVERITY"' "$SCRIPT"; then
        ok 'notification severities are graded (failures CRITICAL, stall WARNING, routine INFO)'
    else bad 'notification severity grading'; fi
}

# --- issue #1781: outcome classification -------------------------------------------------
# The notify-py stub transcripts "ARGV: ..." / "STDIN: ..." per --log-only call;
# this helper prints the ARGV line of the record whose STDIN carries $2.
notify_outcome_argv() { awk -v needle="$2" '/^ARGV: /{argv=$0} index($0, "STDIN: ") && index($0, needle) {print argv; exit}' "$1"; }

lifecycle_call_sites_classify_themselves() {
    # Structural assertion: STARTING/heartbeat/completion classify themselves as
    # lifecycle_*; everything else (STALL, every failure, traps) relies on the
    # helper's actionable default, so severity and message text are untouched.
    local completion_arg="\$COMPLETION_SEVERITY\" 'lifecycle_success'"
    if grep -Fq 'local outcome="${3:-actionable}"' "$SCRIPT" \
        && grep -Fq -- '--outcome "$outcome"' "$SCRIPT" \
        && [[ "$(grep -cF "INFO 'lifecycle_start'" "$SCRIPT")" -eq 1 ]] \
        && [[ "$(grep -cF "INFO 'lifecycle_progress'" "$SCRIPT")" -eq 1 ]] \
        && [[ "$(grep -cF -- "$completion_arg" "$SCRIPT")" -eq 1 ]] \
        && [[ "$(grep -cF 'lifecycle_resolved' "$SCRIPT")" -eq 0 ]]; then
        ok 'lifecycle call sites pass --outcome while failure sites keep the actionable default'
    else bad 'lifecycle outcome call sites'; fi
}

lifecycle_outcomes_reach_the_audit_writer() {
    # End-to-end: the wrapper's notify.sh invocation must hand STARTING and the
    # full-coverage completion to notify.py with their lifecycle outcomes.
    local rc=0 argv; make_fixture; run_wrapper healthy || rc=$?
    local okrun=1
    argv="$(notify_outcome_argv "$FIXTURE/notify-py.log" 'Weekend Winner Refresh STARTING')"
    [[ "$argv" == *'--outcome lifecycle_start'* ]] || okrun=0
    argv="$(notify_outcome_argv "$FIXTURE/notify-py.log" 'COMPLETE — full population')"
    [[ "$argv" == *'--outcome lifecycle_success'* ]] || okrun=0
    if [[ "$rc" -eq 0 && "$okrun" == 1 ]]; then
        ok 'STARTING and completion reach the audit writer as lifecycle_start/lifecycle_success'
    else bad "lifecycle outcomes on audit path (rc=$rc; log=$(cat "$FIXTURE/notify-py.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}

heartbeat_outcome_reaches_the_audit_writer() {
    local rc=0 argv; make_fixture
    BULK_SLEEP=1 WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=1 WEEKEND_REFRESH_HEARTBEAT_INTERVAL_SECONDS=0 WATCHDOG_PROGRESS='300|1' run_wrapper healthy || rc=$?
    argv="$(notify_outcome_argv "$FIXTURE/notify-py.log" 'Weekend Refresh heartbeat')"
    if [[ "$rc" -eq 0 && "$argv" == *'--outcome lifecycle_progress'* ]]; then
        ok 'the hourly heartbeat reaches the audit writer as lifecycle_progress'
    else bad "heartbeat outcome (rc=$rc; log=$(cat "$FIXTURE/notify-py.log" 2>/dev/null))"; fi
    rm -rf "$FIXTURE"
}

failure_outcome_keeps_actionable_default() {
    local rc=0 argv; make_fixture; run_wrapper bulk-fail || rc=$?
    argv="$(notify_outcome_argv "$FIXTURE/notify-py.log" 'Weekend Refresh FAILED')"
    if [[ "$rc" -eq 6 && "$argv" == *'--outcome actionable'* && "$argv" != *'--outcome lifecycle'* ]]; then
        ok 'a failed sweep still pages with the actionable default outcome'
    else bad "failure outcome (rc=$rc; argv=$argv)"; fi
    rm -rf "$FIXTURE"
}

echo 'weekend_winner_refresh regression tests'
# --- issue #1342 AC5/AC6: coverage is reported explicitly and recorded durably -----------
LEDGER_REL="engine/state/weekend_refresh_coverage.jsonl"
ledger_field() { "${RALPH_TEST_PYTHON:-python3}" -c "
import json,sys
rows=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]
print(json.dumps([{k:r.get(k) for k in ('run_id','phase','outcome','instruments_total','instruments_covered','instruments_excluded','winners_refreshed','excluded')} for r in rows]))
" "$FIXTURE/$LEDGER_REL" 2>/dev/null; }

full_population_completion_says_full() {
    local rc=0 text; make_fixture; run_wrapper healthy || rc=$?; text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"
    if [[ "$rc" -eq 0 && "$text" == *'COMPLETE — full population'* && "$text" == *'Instruments covered 1 of 1'* \
          && "$text" == *'Winners refreshed: 1100 of 1200 targeted'* ]]; then
        ok 'AC5 full-coverage sweep reports covered X of Y and the refreshed winner count'
    else bad "AC5 full-coverage report (rc=$rc; text=$text)"; fi
    rm -rf "$FIXTURE"
}

partial_completion_is_not_reportable_as_full() {
    local rc=0 text; make_fixture; run_wrapper partial || rc=$?; text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"
    if [[ "$rc" -eq 0 && "$text" == *'PARTIAL — 1 instrument(s) skipped'* && "$text" == *'Instruments covered 3 of 4'* \
          && "$text" == *'NQ: span 28.0d is below hard floor 60.0d'* && "$text" != *'COMPLETE — full population'* ]]; then
        ok 'AC5 a sweep that skipped instruments reports PARTIAL with the excluded reason, never full'
    else bad "AC5 partial report (rc=$rc; text=$text)"; fi
    rm -rf "$FIXTURE"
}

completion_marker_carries_the_coverage_verdict() {
    local rc=0 marker; make_fixture; run_wrapper partial || rc=$?; marker="$(cat "$FIXTURE/engine/state/complete" 2>/dev/null)"
    if [[ "$rc" -eq 0 && "$marker" == *'"coverage":"partial"'* && "$marker" == *'"instruments_covered":3'* ]]; then
        ok 'AC5 the completion marker records the coverage verdict, not just a timestamp'
    else bad "AC5 marker verdict (rc=$rc; marker=$marker)"; fi
    rm -rf "$FIXTURE"
}

coverage_ledger_records_every_exclusion() {
    local rc=0 rows; make_fixture; run_wrapper partial || rc=$?; rows="$(ledger_field)"
    if [[ "$rc" -eq 0 && "$rows" == *'"phase": "preflight"'* && "$rows" == *'"phase": "outcome"'* \
          && "$rows" == *'"outcome": "partial"'* && "$rows" == *'"symbol": "NQ"'* \
          && "$rows" == *'below hard floor'* && "$rows" == *'"winners_refreshed": 1100'* ]]; then
        ok 'AC6 every excluded instrument and its reason is durably recorded per sweep run'
    else bad "AC6 coverage ledger (rc=$rc; rows=$rows)"; fi
    rm -rf "$FIXTURE"
}

coverage_ledger_run_id_joins_both_records() {
    local rc=0 ids; make_fixture; run_wrapper partial || rc=$?
    ids="$("${RALPH_TEST_PYTHON:-python3}" -c "
import json,sys
ids={json.loads(l)['run_id'] for l in open(sys.argv[1]) if l.strip()}
print(len(ids))" "$FIXTURE/$LEDGER_REL" 2>/dev/null)"
    [[ "$rc" -eq 0 && "$ids" == "1" ]] \
      && ok 'AC6 preflight and outcome records share one run_id so they join' \
      || bad "AC6 run_id join (rc=$rc; distinct ids=$ids)"
    rm -rf "$FIXTURE"
}

coverage_ledger_survives_a_ceiling_abort() {
    local rc=0 rows; make_fixture; COHORT_SIZE_TOTAL=1200 COHORT_SIZE=800 run_wrapper ceiling || rc=$?
    rows="$(ledger_field)"
    if [[ "$rc" -ne 0 && "$rows" == *'"phase": "preflight"'* && "$rows" == *'"symbol": "NQ"'* ]]; then
        ok 'AC6 an aborted sweep still records which instruments were dropped and why'
    else bad "AC6 ledger on abort (rc=$rc; rows=$rows)"; fi
    rm -rf "$FIXTURE"
}

coverage_ledger_records_a_failed_refresh() {
    local rc=0 rows; make_fixture; run_wrapper bulk-fail || rc=$?; rows="$(ledger_field)"
    if [[ "$rc" -eq 6 && "$rows" == *'"outcome": "failed"'* ]]; then
        ok 'AC6 a failed refresh is recorded as a failed-coverage outcome'
    else bad "AC6 ledger on refresh failure (rc=$rc; rows=$rows)"; fi
    rm -rf "$FIXTURE"
}

unmeasurable_refreshed_count_is_reported_as_unknown() {
    local rc=0 text; make_fixture; REFRESHED_COUNT_FAIL=1 run_wrapper healthy || rc=$?; text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"
    if [[ "$rc" -eq 0 && "$text" == *'Winners refreshed: unknown of 1200 targeted'* ]]; then
        ok 'AC5 an unmeasurable refreshed count reports unknown rather than a fabricated number'
    else bad "AC5 unknown refreshed count (rc=$rc; text=$text)"; fi
    rm -rf "$FIXTURE"
}

notify_expands_the_legacy_line_separator() {
    local rc=0 text; make_fixture; run_wrapper healthy || rc=$?; text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"
    if [[ "$rc" -eq 0 && "$text" != *'%0A'* && "$(grep -c 'Instruments covered' "$FIXTURE/curl-text.log")" -ge 1 ]]; then
        ok 'notify.sh expands the legacy %0A separator so the coverage report is readable'
    else bad "notify %0A expansion (rc=$rc; text=$text)"; fi
    rm -rf "$FIXTURE"
}


zero_column_inspector_uses_index_rows
assert_preflight_failure 'query failure alerts before engine access' query-fail
assert_preflight_failure 'thin cache alerts before engine access' thin
assert_preflight_failure 'unreadable cache alerts before engine access' unreadable
assert_preflight_failure 'stale newest cohort mtime alerts before engine access' stale-mtime
preflight_notification_failure_still_aborts
preflight_diagnostic_escaping
completion_marker_skip_avoids_all_work
stale_completion_marker_runs_and_is_rewritten
missing_completion_marker_runs
completion_marker_guard_is_disabled_by_default
success_reaches_refresh_and_restart
warning_is_nonfatal
refresh_failure_restarts_without_marker
lock_contention_skips 8 'weekend flock'
lock_contention_skips 9 'nightly-batch flock'
lock_contention_pages_when_stale 8 'weekend flock'
lock_contention_pages_when_stale 9 'nightly-batch flock'
lock_contention_pages_when_never_completed
lock_contention_pages_when_last_sweep_partial
lock_acquisition_waits_with_configured_bound
lock_wait_tunable_is_validated
catchup_rechecks_marker_after_waiting
partial_exclusion_proceeds
full_population_completion_says_full
partial_completion_is_not_reportable_as_full
completion_marker_carries_the_coverage_verdict
coverage_ledger_records_every_exclusion
coverage_ledger_run_id_joins_both_records
coverage_ledger_survives_a_ceiling_abort
coverage_ledger_records_a_failed_refresh
unmeasurable_refreshed_count_is_reported_as_unknown
notify_expands_the_legacy_line_separator
all_excluded_aborts
ceiling_breach_aborts
ceiling_honoured_just_under_limit
unbounded_by_default
explicit_timeout_override_wraps
watchdog_stall_alerts_once
watchdog_reports_winner_total_not_instrument_count
watchdog_stalls_before_first_commit
cohort_sizing_failure_fails_closed
malformed_surviving_cohort_aborts
watchdog_query_failure_is_nonfatal
engine_resume_assertion
excluded_mtime_does_not_mask_stale_survivors
low_root_share_but_high_winner_share_aborts
nonnumeric_tunable_aborts_before_engine_touch
sigterm_during_refresh_restarts_engine
ceiling_rejects_rounded_down_breach
ceiling_allows_exactly_at_limit
nan_freshness_tunable_is_rejected
leading_zero_tunable_is_rejected
preflight_teardown_abort_after_pass_proceeds
preflight_silent_abort_fails_closed
preflight_exits_without_interpreter_teardown
sweep_notification_severities_are_graded
lifecycle_call_sites_classify_themselves
lifecycle_outcomes_reach_the_audit_writer
heartbeat_outcome_reaches_the_audit_writer
failure_outcome_keeps_actionable_default

# ===== #1343: daily cadence — archived-population plumbing ==================
include_archived_default_passes_flag() {
    # Default WEEKEND_REFRESH_INCLUDE_ARCHIVED=true must reach the scorer as
    # --include-archived AND widen the cohort SQL to the archived-inclusive
    # predicate. Both are asserted from the stubs' argv logs, not from exit 0.
    local rc=0; make_fixture; run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && grep -q -- '--include-archived' "$FIXTURE/python.log" && grep -q 'WHERE TRUE' "$FIXTURE/psql.log"; then ok 'INCLUDE_ARCHIVED default reaches scorer argv and cohort SQL'; else bad "include-archived default (rc=$rc; argv=$(grep bulk_refresh "$FIXTURE/python.log" 2>/dev/null | tail -1))"; fi
    rm -rf "$FIXTURE"
}
include_archived_false_omits_flag() {
    local rc=0; make_fixture; WEEKEND_REFRESH_INCLUDE_ARCHIVED=false run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] && ! grep -q -- '--include-archived' "$FIXTURE/python.log" && grep -q "status != 'archived'" "$FIXTURE/psql.log"; then ok 'INCLUDE_ARCHIVED=false omits the flag and keeps the non-archived cohort SQL'; else bad "include-archived false (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
include_archived_invalid_aborts_before_engine() {
    # A malformed toggle must die in the pre-engine validation block: no
    # systemctl activity of any kind may have happened.
    local rc=0; make_fixture; WEEKEND_REFRESH_INCLUDE_ARCHIVED=maybe run_wrapper healthy || rc=$?
    if [[ "$rc" -ne 0 && ! -s "$FIXTURE/systemctl.log" ]]; then ok 'invalid INCLUDE_ARCHIVED aborts before the engine can be touched'; else bad "include-archived invalid (rc=$rc)"; fi
    rm -rf "$FIXTURE"
}
include_archived_default_passes_flag
include_archived_false_omits_flag
include_archived_invalid_aborts_before_engine

echo "PASS=$PASS FAIL=$FAIL"
(( FAIL == 0 ))
