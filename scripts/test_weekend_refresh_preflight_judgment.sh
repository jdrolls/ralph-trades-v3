#!/bin/bash
# Stub harness for weekend_winner_refresh.sh preflight judgment (issue #1762).
# Runs entirely with fake python/psql/systemctl: no database, engine, systemd,
# or network are touched. The real script is driven through its documented env
# overrides (WEEKEND_REFRESH_*), so the production code path is exercised as-is.

set -uo pipefail

SCRIPT_UNDER_TEST="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/weekend_winner_refresh.sh"

PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

# Fake venv python driven by STUB_PY_MODE:
#   pass             -> full PASS verdict, exit 0
#   abort_after_pass -> full PASS verdict, then SIGABRT (teardown abort, exit 134)
#   fatal            -> verdict with an ERROR| fatal line, exit 1
#   abort_silent     -> immediate SIGABRT, no output (buffered verdict lost)
#   (any --all call) -> scorer stub: silent, exit 0
write_python_stub() {
    cat > "$1" <<'STUB'
#!/bin/bash
is_all=false
for arg in "$@"; do
    [[ "$arg" == "--all" ]] && is_all=true
done
if [[ "$is_all" == "true" ]]; then
    sleep 0.2
    exit 0
fi
case "${STUB_PY_MODE:-pass}" in
    pass)
        printf 'OK|newest-cache|age=1.0h\n'
        printf 'SURVIVING|ES,NQ\n'
        printf 'COHORT|2|0\n'
        exit 0
        ;;
    abort_after_pass)
        printf 'OK|newest-cache|age=1.0h\n'
        printf 'SURVIVING|ES,NQ\n'
        printf 'COHORT|2|0\n'
        kill -ABRT $$
        ;;
    fatal)
        printf 'ERROR|newest cohort parquet is 99.0h old (must be <48.0h)\n'
        printf 'SURVIVING|ES,NQ\n'
        printf 'COHORT|2|0\n'
        exit 1
        ;;
    abort_silent)
        kill -ABRT $$
        ;;
esac
exit 3
STUB
}

# Fake psql: cohort query, stale-winner counts, refreshed count.
write_psql_stub() {
    cat > "$1" <<'STUB'
#!/bin/bash
sql=""
for arg in "$@"; do
    case "$arg" in
        *SELECT*|*select*) sql="$arg" ;;
    esac
done
if [[ "$sql" == *"winner_score_history"* ]]; then
    echo 5
elif [[ "$sql" == *"string_to_array"* ]]; then
    echo 90
elif [[ "$sql" == *"FROM winners"* ]]; then
    echo 100
else
    printf 'ES\nNQ\n'
fi
STUB
}

# Fake systemctl: engine reports inactive; every invocation is recorded.
write_systemctl_stub() {
    cat > "$1" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "$SYSTEMCTL_TRANSCRIPT"
verb=""
for arg in "$@"; do
    case "$arg" in
        show|start|stop) verb="$arg"; break ;;
    esac
done
if [[ "$verb" == "show" ]]; then
    echo inactive
fi
exit 0
STUB
}

run_case() {
    local mode="$1"
    LAST_WORK="$(mktemp -d)"
    STUB_DIR="$LAST_WORK/bin"
    SYSTEMCTL_TRANSCRIPT="$LAST_WORK/systemctl-calls.txt"
    mkdir -p "$STUB_DIR"
    : > "$SYSTEMCTL_TRANSCRIPT"
    write_python_stub "$STUB_DIR/python"
    write_psql_stub "$STUB_DIR/psql"
    write_systemctl_stub "$STUB_DIR/systemctl"
    chmod +x "$STUB_DIR/python" "$STUB_DIR/psql" "$STUB_DIR/systemctl"
    STUB_PY_MODE="$mode" SYSTEMCTL_TRANSCRIPT="$SYSTEMCTL_TRANSCRIPT" \
    WEEKEND_REFRESH_PSQL="$STUB_DIR/psql" \
    WEEKEND_REFRESH_PYTHON="$STUB_DIR/python" \
    WEEKEND_REFRESH_SYSTEMCTL="$STUB_DIR/systemctl" \
    WEEKEND_REFRESH_ENGINE_UNIT="ralph-engine-stub" \
    WEEKEND_REFRESH_LOCK="$LAST_WORK/weekend.lock" \
    NIGHTLY_BATCH_LOCK="$LAST_WORK/nightly.lock" \
    WEEKEND_REFRESH_CACHE_DIR="$LAST_WORK/cache" \
    WEEKEND_REFRESH_STATE_DIR="$LAST_WORK/state" \
    WEEKEND_REFRESH_LOG="$LAST_WORK/work.log" \
    WEEKEND_REFRESH_OUTPUT_LOG="$LAST_WORK/output.log" \
    WEEKEND_REFRESH_COMPLETION_MARKER="$LAST_WORK/state/marker.json" \
    WEEKEND_REFRESH_COVERAGE_LEDGER="$LAST_WORK/state/coverage.jsonl" \
    WEEKEND_REFRESH_WATCHDOG_INTERVAL_SECONDS=0 \
    RALPH_ENV_FILE="$LAST_WORK/nonexistent.env" \
    TELEGRAM_BOT_TOKEN="" TELEGRAM_CHAT_ID="" \
        bash "$SCRIPT_UNDER_TEST" >"$LAST_WORK/stdout.log" 2>&1
    RUN_EXIT=$?
}

assert_log_contains() { grep -qF "$1" "$LAST_WORK/work.log"; }
assert_log_not_contains() { ! grep -qF "$1" "$LAST_WORK/work.log"; }

echo "case 1: clean PASS verdict, exit 0 -> sweep completes"
run_case pass
if [[ "$RUN_EXIT" -eq 0 ]] && assert_log_contains "cache preflight passed"; then
    pass "sweep completed on a clean PASS verdict"
else
    fail "exit=$RUN_EXIT; work log follows:"; fail "$(cat "$LAST_WORK/work.log")"
fi
if [[ -f "$LAST_WORK/state/marker.json" ]] && grep -q '"coverage":"full"' "$LAST_WORK/state/marker.json"; then
    pass "completion marker written with full coverage"
else
    fail "completion marker missing or not full: $(cat "$LAST_WORK/state/marker.json" 2>/dev/null)"
fi

echo "case 2: SIGABRT after complete PASS verdict -> proceeds on the verdict"
run_case abort_after_pass
if [[ "$RUN_EXIT" -eq 0 ]] \
    && assert_log_contains "AFTER emitting a complete PASS verdict" \
    && assert_log_contains "cache preflight passed"; then
    pass "teardown abort did not destroy a passing preflight"
else
    fail "exit=$RUN_EXIT; work log follows:"; fail "$(cat "$LAST_WORK/work.log")"
fi

echo "case 3: fatal verdict with exit 1 -> fails closed, engine untouched"
run_case fatal
if [[ "$RUN_EXIT" -eq 1 ]] \
    && assert_log_contains "cache preflight failed (exit 1)" \
    && ! grep -q "stop" "$SYSTEMCTL_TRANSCRIPT"; then
    pass "fatal verdict aborted the sweep before the engine was touched"
else
    fail "exit=$RUN_EXIT; log/systemctl follow:"; fail "$(cat "$LAST_WORK/work.log")"; fail "$(cat "$SYSTEMCTL_TRANSCRIPT")"
fi

echo "case 4: silent SIGABRT (verdict lost) -> fails closed on exit 134"
run_case abort_silent
if [[ "$RUN_EXIT" -eq 134 ]] \
    && assert_log_contains "cache preflight failed (exit 134)" \
    && ! grep -q "stop" "$SYSTEMCTL_TRANSCRIPT"; then
    pass "verdict-loss crash aborted the sweep before the engine was touched"
else
    fail "exit=$RUN_EXIT; log/systemctl follow:"; fail "$(cat "$LAST_WORK/work.log")"; fail "$(cat "$SYSTEMCTL_TRANSCRIPT")"
fi

echo
echo "passed: $PASS  failed: $FAIL"
[[ "$FAIL" -eq 0 ]]
