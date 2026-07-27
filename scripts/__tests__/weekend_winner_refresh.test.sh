#!/usr/bin/env bash
# Hermetic regression coverage for #1199 weekend preflight ordering and locks.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT/scripts/weekend_winner_refresh.sh"
BASH_RUNNER=(bash)
if shopt -s patsub_replacement 2>/dev/null; then
    BASH_RUNNER=(bash -O patsub_replacement)
fi
PASS=0; FAIL=0
ok() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

make_fixture() {
    FIXTURE="$(mktemp -d)"
    mkdir -p "$FIXTURE/engine/data/nt_exports/cache" "$FIXTURE/engine/state" "$FIXTURE/bin"
    printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$FIXTURE/engine/.env"
    touch "$FIXTURE/engine/data/nt_exports/cache/ES_stitched.parquet"

    cat > "$FIXTURE/bin/psql" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$PSQL_LOG"
[[ "${CASE_MODE:-}" == query-fail ]] && exit 7
echo ES
EOF
    cat > "$FIXTURE/bin/python" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$PYTHON_LOG"
if [[ "$1" == "-" ]]; then
    case "${CASE_MODE:-}" in
        thin) echo 'ERROR|ES: span=59.0d<60.0d'; exit 1 ;;
        unreadable) echo 'ERROR|ES: parquet unreadable'; exit 1 ;;
        stale-mtime) echo 'ERROR|newest cohort parquet is 49.0h old'; exit 1 ;;
        escape) echo 'ERROR|A<B&C>D'; exit 1 ;;
        warning) echo 'WARNING|ES: span 123.0d is below target 300.0d'; exit 0 ;;
        *) echo 'OK|ES|span=301.0d'; echo 'OK|newest-cache|age=0.0h'; exit 0 ;;
    esac
fi
# The bulk command is represented by this stub; assert its exact --all path.
[[ "$*" == *"bulk_refresh_winners.py --all"* ]] || exit 9
[[ "${CASE_MODE:-}" == bulk-fail ]] && exit 6
exit 0
EOF
    cat > "$FIXTURE/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$SYSTEMCTL_LOG"
case "$2" in
    show)
        if [[ "${ENGINE_ACTIVE:-1}" == 1 && ! -f "${SYSTEMCTL_STATE}.stopped" ]]; then
            echo active
        else
            echo inactive
        fi
        exit 0
        ;;
    stop) [[ "${CASE_MODE:-}" == stop-fail ]] && exit 5; touch "${SYSTEMCTL_STATE}.stopped"; exit 0 ;;
    start) rm -f "${SYSTEMCTL_STATE}.stopped"; exit 0 ;;
esac
exit 0
EOF
    cat > "$FIXTURE/bin/curl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$CURL_LOG"
for arg in "$@"; do
    [[ "$arg" == text=* ]] && printf '%s\n' "${arg#text=}" >> "$CURL_TEXT_LOG"
done
printf '%s\n' "${CURL_HTTP_CODE:-200}"
exit "${CURL_EXIT_CODE:-0}"
EOF
    cat > "$FIXTURE/bin/timeout" <<'EOF'
#!/usr/bin/env bash
shift
exec "$@"
EOF
    cat > "$FIXTURE/bin/flock" <<'EOF'
#!/usr/bin/env bash
[[ "${FLOCK_FAIL_FD:-}" == "${2:-}" ]] && exit 1
exit 0
EOF
    chmod +x "$FIXTURE/bin/"*
}

run_wrapper() {
    local mode="$1"; shift
    CASE_MODE="$mode" ENGINE_ACTIVE="${ENGINE_ACTIVE:-1}" FLOCK_FAIL_FD="${FLOCK_FAIL_FD:-}" CURL_EXIT_CODE="${CURL_EXIT_CODE:-0}" CURL_HTTP_CODE="${CURL_HTTP_CODE:-200}" \
    SYSTEMCTL_LOG="$FIXTURE/systemctl.log" SYSTEMCTL_STATE="$FIXTURE/systemctl-state" \
    PSQL_LOG="$FIXTURE/psql.log" PYTHON_LOG="$FIXTURE/python.log" CURL_LOG="$FIXTURE/curl.log" CURL_TEXT_LOG="$FIXTURE/curl-text.log" \
    WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS="${WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS:-}" \
    PATH="$FIXTURE/bin:$PATH" RALPH_ENGINE_DIR="$FIXTURE/engine" \
    WEEKEND_REFRESH_PSQL="$FIXTURE/bin/psql" WEEKEND_REFRESH_PYTHON="$FIXTURE/bin/python" \
    WEEKEND_REFRESH_SYSTEMCTL="$FIXTURE/bin/systemctl" WEEKEND_REFRESH_LOG="$FIXTURE/log" \
    WEEKEND_REFRESH_CACHE_DIR="$FIXTURE/engine/data/nt_exports/cache" WEEKEND_REFRESH_STATE_DIR="$FIXTURE/engine/state" \
    WEEKEND_REFRESH_LOCK="$FIXTURE/weekend.lock" NIGHTLY_BATCH_LOCK="$FIXTURE/nightly.lock" \
    WEEKEND_REFRESH_COMPLETION_MARKER="$FIXTURE/engine/state/complete" \
    "${BASH_RUNNER[@]}" "$SCRIPT" "$@" >/dev/null 2>&1
}

assert_preflight_failure() {
    local name="$1" mode="$2" rc=0
    make_fixture
    run_wrapper "$mode" || rc=$?
    if [[ "$rc" -ne 0 ]] \
        && ! grep -q -- ' stop ' "$FIXTURE/systemctl.log" 2>/dev/null \
        && ! grep -q -- ' show ' "$FIXTURE/systemctl.log" 2>/dev/null \
        && [[ -s "$FIXTURE/curl.log" ]]; then
        ok "$name"
    else
        bad "$name (rc=$rc; systemctl=$(cat "$FIXTURE/systemctl.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

preflight_notification_failure_still_aborts() {
    local rc=0
    make_fixture
    CURL_EXIT_CODE=7 run_wrapper thin || rc=$?
    if [[ "$rc" -ne 0 ]] \
        && ! grep -q -- ' stop ' "$FIXTURE/systemctl.log" 2>/dev/null \
        && ! grep -q -- ' show ' "$FIXTURE/systemctl.log" 2>/dev/null \
        && [[ "$(wc -l < "$FIXTURE/curl.log")" -eq 2 ]]; then
        ok 'preflight aborts before engine access and retries failed Telegram delivery'
    else
        bad "preflight notification failure (rc=$rc; systemctl=$(cat "$FIXTURE/systemctl.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

preflight_diagnostic_is_html_escaped() {
    local rc=0
    make_fixture
    run_wrapper thin || rc=$?
    if [[ "$rc" -ne 0 ]] \
        && grep -q -- '&lt;' "$FIXTURE/curl.log" \
        && ! grep -q -- 'span=59.0d<60.0d' "$FIXTURE/curl.log"; then
        ok 'preflight diagnostic HTML-escapes comparators'
    else
        bad "preflight diagnostic escaping (curl=$(cat "$FIXTURE/curl.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

preflight_diagnostic_escapes_all_html_metacharacters_with_patsub_replacement() {
    local rc=0 text escaped
    make_fixture
    run_wrapper escape || rc=$?
    text="$(cat "$FIXTURE/curl-text.log" 2>/dev/null)"
    escaped="${text#*<pre>}"
    escaped="${escaped%%</pre>*}"
    if [[ "$rc" -ne 0 && "$escaped" == 'ERROR|A&lt;B&amp;C&gt;D' ]]; then
        ok 'preflight escapes <, &, and > exactly with patsub_replacement enabled'
    else
        bad "preflight exact escaping (rc=$rc; escaped=$escaped)"
    fi
    rm -rf "$FIXTURE"
}

zero_column_inspector_uses_index_rows() {
    if ! grep -Fq 'frame = pd.read_parquet(path, columns=[])' "$SCRIPT"; then
        bad 'preflight inspector retains zero-column parquet read'
    elif grep -Fq 'if frame.empty:' "$SCRIPT"; then
        bad 'preflight inspector does not use column-sensitive frame.empty'
    elif grep -Fq 'if len(frame.index) == 0:' "$SCRIPT"; then
        ok 'preflight inspector uses index row count for zero-column parquet reads'
    else
        bad 'preflight inspector checks zero-column parquet emptiness by index length'
    fi
}

marker_mtime() {
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1"
}

completion_marker_skip_avoids_all_work() {
    local rc=0
    make_fixture
    touch "$FIXTURE/engine/state/complete"
    WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] \
        && grep -q -- 'SKIPPED: full-population sweep completed' "$FIXTURE/log" \
        && [[ ! -s "$FIXTURE/systemctl.log" ]] \
        && [[ ! -s "$FIXTURE/psql.log" ]] \
        && [[ ! -s "$FIXTURE/python.log" ]] \
        && [[ ! -s "$FIXTURE/curl.log" ]] \
        && [[ ! -e "$FIXTURE/weekend.lock" && ! -e "$FIXTURE/nightly.lock" ]]; then
        ok 'fresh completion marker skips before locks, preflight, engine work, or Telegram'
    else
        bad "fresh marker skip (rc=$rc; log=$(cat "$FIXTURE/log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

stale_completion_marker_runs_and_is_rewritten() {
    local rc=0 mtime=0
    make_fixture
    touch -t 200001010000 "$FIXTURE/engine/state/complete"
    WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    mtime="$(marker_mtime "$FIXTURE/engine/state/complete" 2>/dev/null || echo 0)"
    if [[ "$rc" -eq 0 ]] \
        && grep -q -- '^- ' "$FIXTURE/python.log" \
        && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" \
        && [[ "$mtime" -gt 946684800 ]]; then
        ok 'stale completion marker proceeds through preflight and is rewritten'
    else
        bad "stale marker run (rc=$rc; mtime=$mtime; python=$(cat "$FIXTURE/python.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

missing_completion_marker_runs() {
    local rc=0
    make_fixture
    WEEKEND_REFRESH_SKIP_IF_COMPLETED_WITHIN_HOURS=96 run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] \
        && grep -q -- '^- ' "$FIXTURE/python.log" \
        && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" \
        && [[ -f "$FIXTURE/engine/state/complete" ]]; then
        ok 'missing completion marker runs the first catch-up sweep'
    else
        bad "missing marker run (rc=$rc; python=$(cat "$FIXTURE/python.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

completion_marker_guard_is_disabled_by_default() {
    local rc=0
    make_fixture
    touch "$FIXTURE/engine/state/complete"
    run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] \
        && grep -q -- '^- ' "$FIXTURE/python.log" \
        && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" \
        && ! grep -q -- 'SKIPPED: full-population sweep completed' "$FIXTURE/log"; then
        ok 'completion marker guard is disabled by default for the Friday sweep'
    else
        bad "default guard posture (rc=$rc; log=$(cat "$FIXTURE/log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

success_reaches_refresh_and_restart() {
    local rc=0
    make_fixture
    run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] \
        && grep -q -- '--user stop ralph-engine' "$FIXTURE/systemctl.log" \
        && grep -q -- '--user start ralph-engine' "$FIXTURE/systemctl.log" \
        && grep -q -- 'bulk_refresh_winners.py --all' "$FIXTURE/python.log" \
        && [[ -f "$FIXTURE/engine/state/complete" ]] \
        && [[ -e "$FIXTURE/weekend.lock" && -e "$FIXTURE/nightly.lock" ]] \
        && ! grep -Eq 'ibkr_backfill|gateway|backfill' "$FIXTURE/python.log"; then
        ok 'success holds both flocks, bulk-refreshes, marks completion, and restarts without gateway/backfill'
    else
        bad "success path (rc=$rc; systemctl=$(cat "$FIXTURE/systemctl.log" 2>/dev/null); python=$(cat "$FIXTURE/python.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

lock_contention_skips() {
    local fd="$1" label="$2" rc=0
    make_fixture
    FLOCK_FAIL_FD="$fd" run_wrapper healthy || rc=$?
    if [[ "$rc" -eq 0 ]] \
        && [[ ! -s "$FIXTURE/systemctl.log" ]] \
        && [[ ! -s "$FIXTURE/python.log" ]]; then
        ok "$label contention skips without engine or refresh work"
    else
        bad "lock contention (rc=$rc; systemctl=$(cat "$FIXTURE/systemctl.log" 2>/dev/null); python=$(cat "$FIXTURE/python.log" 2>/dev/null))"
    fi
    rm -rf "$FIXTURE"
}

warning_is_nonfatal() {
    local rc=0
    make_fixture
    run_wrapper warning || rc=$?
    [[ "$rc" -eq 0 && -f "$FIXTURE/engine/state/complete" ]] \
        && ok 'cache span below 300d warns but does not block the sweep' \
        || bad "warning path (rc=$rc)"
    rm -rf "$FIXTURE"
}

refresh_failure_restarts_without_marker() {
    local rc=0
    make_fixture
    run_wrapper bulk-fail || rc=$?
    if [[ "$rc" -eq 6 ]] \
        && grep -q -- '--user start ralph-engine' "$FIXTURE/systemctl.log" \
        && [[ ! -f "$FIXTURE/engine/state/complete" ]]; then
        ok 'failed full sweep restarts engine without writing completion marker'
    else
        bad "failed sweep posture (rc=$rc)"
    fi
    rm -rf "$FIXTURE"
}

echo 'weekend_winner_refresh regression tests'
zero_column_inspector_uses_index_rows
assert_preflight_failure 'query failure alerts before any engine state read/stop' query-fail
assert_preflight_failure 'thin cache alerts before any engine state read/stop' thin
assert_preflight_failure 'unreadable cache alerts before any engine state read/stop' unreadable
assert_preflight_failure 'stale newest cohort mtime alerts before any engine state read/stop' stale-mtime
preflight_notification_failure_still_aborts
preflight_diagnostic_is_html_escaped
preflight_diagnostic_escapes_all_html_metacharacters_with_patsub_replacement
completion_marker_skip_avoids_all_work
stale_completion_marker_runs_and_is_rewritten
missing_completion_marker_runs
completion_marker_guard_is_disabled_by_default
success_reaches_refresh_and_restart
warning_is_nonfatal
refresh_failure_restarts_without_marker
lock_contention_skips 8 'weekend flock'
lock_contention_skips 9 'nightly-batch flock'
echo "PASS=$PASS FAIL=$FAIL"
(( FAIL == 0 ))
