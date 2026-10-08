#!/bin/bash
# Regression test for execution-verify-wrapper.sh (issue #497) — stub-harness probe.
#
# Same three-case stub harness as test_edge_validate_wrapper.sh, adapted to the
# execution_verify SUMMARY/alarm markers ("total=.." / "ALARM: systemic
# execution verification ...").
#
# Run: bash scripts/test_execution_verify_wrapper.sh   (exit 0 = PASS)
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/execution-verify-wrapper.sh"
[[ -f "$WRAPPER" ]] || { echo "FAIL: wrapper not found at $WRAPPER"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

run_case() {
    local mode="$1"
    TEST_TMP="$(mktemp -d)"
    local stub_bin="$TEST_TMP/stub-bin"
    local fake_engine="$TEST_TMP/engine"
    local fake_scripts="$TEST_TMP/scripts"
    TRANSCRIPT="$TEST_TMP/transcript.log"
    LOGFILE="$fake_engine/execution_verify.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    # novenv mode: omit the activate file (and never create venv python3) so the
    # wrapper's `! -x python3 && ! -f activate` venv-check aborts.
    if [[ "$mode" != "novenv" ]]; then
        cat > "$fake_engine/.venv/bin/activate" <<'EOF'
:
EOF
    fi
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$fake_engine/execution_verify.log"
    cp "$WRAPPER" "$fake_scripts/execution-verify-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$fake_scripts/"
    chmod +x "$fake_scripts/notify.sh"
    echo "# stub" > "$fake_scripts/execution_verify.py"

    case "$mode" in
        fail)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "[ERROR] simulated execution_verify DB crash" >&2
exit 17
EOF
            ;;
        alarm)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY"
echo "total=8 verified=0 exec_failed=0 quarantined=0 verifying=8 error_defers=6"
echo "ALARM: systemic execution verification error-defer fraction 0.750 exceeds 0.250"
exit 0
EOF
            ;;
        clean)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY"
echo "total=5 verified=2 exec_failed=0 quarantined=0 verifying=3 error_defers=0"
exit 0
EOF
            ;;
        *)
            # used by the timeout124/novenv/lockheld modes (python3 may not run)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY"
echo "total=0 verified=0 exec_failed=0 quarantined=0 verifying=0 error_defers=0"
exit 0
EOF
            ;;
    esac
    chmod +x "$stub_bin/python3"

    cat > "$stub_bin/curl" <<EOF
#!/bin/bash
echo "curl \$@" >> "$TRANSCRIPT"
EOF
    chmod +x "$stub_bin/curl"
    cat > "$stub_bin/hostname" <<EOF
#!/bin/bash
echo "test-host"
EOF
    chmod +x "$stub_bin/hostname"
    # flock is Linux-only (absent on the macOS test host); on dora it exists.
    # Stub it to acquire-OK so the wrapper proceeds past its concurrency guard.
    local flock_rc=0
    [[ "$mode" == "lockheld" ]] && flock_rc=1
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit $flock_rc
EOF
    chmod +x "$stub_bin/flock"
    # timeout is Linux-only (macOS has no `timeout`); on dora it exists. Stub it
    # to drop the duration arg and exec the command so the stub python3 runs —
    # except timeout124 mode, where it exits 124 to simulate a real timeout.
    if [[ "$mode" == "timeout124" ]]; then
        cat > "$stub_bin/timeout" <<EOF
#!/bin/bash
exit 124
EOF
    else
        cat > "$stub_bin/timeout" <<EOF
#!/bin/bash
shift
exec "\$@"
EOF
    fi
    chmod +x "$stub_bin/timeout"

    RC=0
    ( PATH="$stub_bin:$PATH" bash "$fake_scripts/execution-verify-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE fail ──"
run_case fail
[ "$RC" -eq 17 ] && pass "propagated python3 exit 17 (gotcha #81 recovery operator)" \
                 || fail "exit was $RC, expected 17"
grep -q "STARTING" "$TRANSCRIPT" && fail "STARTING Telegram fired" \
                 || pass "STARTING is Telegram-silent"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub was invoked" \
                 || fail "python3 never invoked — aborted before the guarded call"
grep -q -- "--include-failed" "$TRANSCRIPT" && pass "nightly passes --include-failed" \
                 || fail "nightly python3 invocation missing --include-failed"
grep -q -- "--cross-seat-fills" "$TRANSCRIPT" && pass "cross-seat default remains enabled" \
                 || fail "cross-seat default flag missing"
if grep -q "FAILED" "$TRANSCRIPT" && grep -q "Exit code: 17" "$TRANSCRIPT"; then
    py=$(grep -n "python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    fl=$(grep -n "FAILED" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    [ -n "$py" ] && [ -n "$fl" ] && [ "$fl" -gt "$py" ] \
        && pass "FAILED Telegram (w/ Exit code: 17) fired AFTER python3" \
        || fail "FAILED order wrong (py=$py fl=$fl)"
else
    fail "FAILED Telegram or 'Exit code: 17' missing — set -e abort regression"
fi
rm -rf "$TEST_TMP"

echo "── CASE alarm (exit 0 + systemic-break) ──"
run_case alarm
[ "$RC" -eq 0 ] && pass "exit 0 on alarm-but-success" || fail "exit was $RC, expected 0"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && pass "ALARM Telegram fired on exit-0 systemic break (signal surfaced)" \
    || fail "ALARM Telegram NOT fired — systemic-break signal swallowed (ISC-6 broken)"
grep -q "COMPLETED" "$TRANSCRIPT" \
    && fail "COMPLETED fired alongside ALARM — should be one or the other" \
    || pass "no benign COMPLETED masking the alarm"
rm -rf "$TEST_TMP"

echo "── CASE clean ──"
run_case clean
[ "$RC" -eq 0 ] && pass "exit 0 on clean run" || fail "exit was $RC, expected 0"
grep -q '^curl ' "$TRANSCRIPT" && fail "clean completion called Telegram" \
    || pass "clean completion is Telegram-silent"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "ALARM fired on a clean run (false alarm)" \
    || pass "no false alarm on clean run"
rm -rf "$TEST_TMP"

echo "── CASE timeout124 ──"
run_case timeout124
[ "$RC" -eq 124 ] && pass "propagated exit 124 on timeout" || fail "exit was $RC, expected 124"
grep -q "TIMED OUT" "$TRANSCRIPT" && pass "TIMED OUT Telegram fired" \
    || fail "TIMED OUT Telegram missing"
rm -rf "$TEST_TMP"

echo "── CASE novenv ──"
run_case novenv
[ "$RC" -eq 1 ] && pass "exit 1 on missing venv" || fail "exit was $RC, expected 1"
grep -q "ABORTED" "$TRANSCRIPT" && pass "ABORTED Telegram fired on missing venv" \
    || fail "ABORTED Telegram missing"
rm -rf "$TEST_TMP"

echo "── CASE lockheld ──"
run_case lockheld
[ "$RC" -eq 0 ] && pass "exit 0 when lock held (clean skip)" || fail "exit was $RC, expected 0"
grep -q "STARTING" "$TRANSCRIPT" 2>/dev/null \
    && fail "STARTING fired despite held lock — concurrency guard broken" \
    || pass "no STARTING when lock held (guard short-circuited)"
grep -q "SKIPPED" "$LOGFILE" && pass "SKIPPED written to log when lock held" \
    || fail "SKIPPED not in log on held lock"
rm -rf "$TEST_TMP"

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — execution-verify-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
