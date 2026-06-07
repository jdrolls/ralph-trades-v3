#!/bin/bash
# Regression test for ft-funnel-wrapper.sh (issue #489) — stub-harness probe.
#
# Same stub harness as test_execution_verify_wrapper.sh, adapted to the funnel wrapper, whose
# success surface is the delimited ===FT_FUNNEL_MSG_*=== block forwarded verbatim (not a
# SUMMARY line). flock + timeout are Linux-only (absent on macOS) and are stubbed so the
# harness exercises the real control-flow rather than short-circuiting on a missing binary.
#
# Run: bash scripts/test_ft_funnel_wrapper.sh   (exit 0 = PASS)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/ft-funnel-wrapper.sh"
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
    LOGFILE="$fake_engine/ft_funnel.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    if [[ "$mode" != "novenv" ]]; then
        cat > "$fake_engine/.venv/bin/activate" <<'EOF'
:
EOF
    fi
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$fake_engine/ft_funnel.log"
    cp "$WRAPPER" "$fake_scripts/ft-funnel-wrapper.sh"
    echo "# stub" > "$fake_scripts/ft_funnel.py"

    case "$mode" in
        fail)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "ERROR: ft_funnel could not load seats: connection refused" >&2
exit 1
EOF
            ;;
        nomsg)
            # exit 0 but no delimited block -> wrapper falls back to the SUMMARY line.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY verified=0 pending=0 failed=0 grandfathered=0 other=0 total=0"
exit 0
EOF
            ;;
        clean)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  [pending      ] seat#2 ES             need 2 more matched trades"
echo "===FT_FUNNEL_MSG_START==="
echo "🔭 <b>FT Funnel</b> — verified 1 · pending 2 · failed 1 · grandfathered 7"
echo "🔴 <b>FAILED</b> (needs attention):"
echo " • seat#3 GC — T0: opening basis mismatch"
echo "🟡 <b>PENDING</b> (closest to verify):"
echo " • seat#2 ES — need 2 more matched trades"
echo "===FT_FUNNEL_MSG_END==="
echo "SUMMARY verified=1 pending=2 failed=1 grandfathered=7 other=0 total=11"
exit 0
EOF
            ;;
        *)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "===FT_FUNNEL_MSG_START==="
echo "🔭 <b>FT Funnel</b> — (no FT-pipeline seats in cohort)"
echo "===FT_FUNNEL_MSG_END==="
echo "SUMMARY verified=0 pending=0 failed=0 grandfathered=0 other=0 total=0"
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
    local flock_rc=0
    [[ "$mode" == "lockheld" ]] && flock_rc=1
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit $flock_rc
EOF
    chmod +x "$stub_bin/flock"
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
    ( PATH="$stub_bin:$PATH" bash "$fake_scripts/ft-funnel-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE clean ──"
run_case clean
[ "$RC" -eq 0 ] && pass "exit 0 on clean run" || fail "exit was $RC, expected 0"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub was invoked" \
                 || fail "python3 never invoked — missing-binary short-circuit?"
# The morning surface = the funnel block forwarded verbatim (block-only content).
grep -q "seat#3 GC — T0: opening basis mismatch" "$TRANSCRIPT" \
    && pass "funnel block (failed row + T0 reason) forwarded to Telegram" \
    || fail "funnel block content not forwarded"
grep -q "verified 1 · pending 2" "$TRANSCRIPT" \
    && pass "funnel header counts forwarded" || fail "funnel header counts missing"
# STARTING preamble line must NOT leak into the funnel surface block, but STARTING itself fires.
grep -q "FT Funnel (morning): STARTING" "$TRANSCRIPT" && pass "STARTING Telegram fired" \
    || fail "STARTING Telegram missing"
rm -rf "$TEST_TMP"

echo "── CASE fail (DB load error, exit 1) ──"
run_case fail
[ "$RC" -eq 1 ] && pass "propagated exit 1 on DB load error" || fail "exit was $RC, expected 1"
grep -q "FAILED" "$TRANSCRIPT" && pass "FAILED Telegram fired (no silent empty funnel)" \
    || fail "FAILED Telegram missing"
grep -q "Exit code: 1" "$TRANSCRIPT" && pass "Exit code: 1 surfaced" || fail "Exit code: 1 not surfaced"
rm -rf "$TEST_TMP"

echo "── CASE nomsg (exit 0, no block -> SUMMARY fallback) ──"
run_case nomsg
[ "$RC" -eq 0 ] && pass "exit 0 on nomsg" || fail "exit was $RC, expected 0"
grep -q "SUMMARY verified=0" "$TRANSCRIPT" \
    && pass "SUMMARY fallback sent when no block present" || fail "SUMMARY fallback missing"
rm -rf "$TEST_TMP"

echo "── CASE timeout124 ──"
run_case timeout124
[ "$RC" -eq 124 ] && pass "propagated exit 124 on timeout" || fail "exit was $RC, expected 124"
grep -q "TIMED OUT" "$TRANSCRIPT" && pass "TIMED OUT Telegram fired" || fail "TIMED OUT Telegram missing"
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
    echo "ALL PASSED — ft-funnel-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
