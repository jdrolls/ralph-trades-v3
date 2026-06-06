#!/bin/bash
# Regression test for edge-validate-wrapper.sh (issue #497) — stub-harness probe.
#
# Mirrors scripts/test_sunday_backfill_set_e.sh. Stubs python3 + curl + hostname,
# builds a fake engine/scripts layout so SCRIPT_DIR/ENGINE_DIR resolve into the
# sandbox, and asserts the three behaviours static grep can't:
#   CASE fail  — python3 exits non-zero  → wrapper captures it (gotcha #81),
#                fires the FAILED Telegram with the exit code, propagates exit.
#   CASE alarm — python3 exits 0 but prints the "🚨 WARNING" systemic-break line
#                → wrapper fires the SYSTEMIC-BREAK ALARM Telegram (producer/
#                consumer signal-emission: surfacing the alarm is the point).
#   CASE clean — python3 exits 0 with a SUMMARY → wrapper fires COMPLETED with
#                the funnel counts.
#
# Run: bash scripts/test_edge_validate_wrapper.sh   (exit 0 = PASS)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/edge-validate-wrapper.sh"
[[ -f "$WRAPPER" ]] || { echo "FAIL: wrapper not found at $WRAPPER"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

# Builds a sandbox, runs the wrapper with stubs, sets globals: RC, TRANSCRIPT.
run_case() {
    local mode="$1"
    TEST_TMP="$(mktemp -d)"
    local stub_bin="$TEST_TMP/stub-bin"
    local fake_engine="$TEST_TMP/engine"
    local fake_scripts="$TEST_TMP/scripts"
    TRANSCRIPT="$TEST_TMP/transcript.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    cat > "$fake_engine/.venv/bin/activate" <<'EOF'
:
EOF
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$fake_engine/edge_validate.log"
    cp "$WRAPPER" "$fake_scripts/edge-validate-wrapper.sh"
    echo "# stub" > "$fake_scripts/edge_validate.py"

    # python3 stub — behaviour varies by mode.
    case "$mode" in
        fail)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "[ERROR] simulated edge_validate crash" >&2
exit 42
EOF
            ;;
        alarm)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 0"
echo "  edge_rejected  : 0"
echo "  discovered/defer: 20  (of which error/uncomputable defers: 18)"
echo "  errors         : 0"
echo "🚨 WARNING: 18/20 (90%) winners DEFERRED due to ERROR/uncomputable marks"
exit 0
EOF
            ;;
        clean)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 3"
echo "  edge_rejected  : 1"
echo "  discovered/defer: 4  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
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
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit 0
EOF
    chmod +x "$stub_bin/flock"
    # timeout is Linux-only (macOS has no `timeout`); on dora it exists. Stub it
    # to drop the duration arg and exec the command so the stub python3 runs.
    cat > "$stub_bin/timeout" <<EOF
#!/bin/bash
shift
exec "\$@"
EOF
    chmod +x "$stub_bin/timeout"

    RC=0
    ( PATH="$stub_bin:$PATH" bash "$fake_scripts/edge-validate-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE fail ──"
run_case fail
[ "$RC" -eq 42 ] && pass "propagated python3 exit 42 (gotcha #81 recovery operator)" \
                 || fail "exit was $RC, expected 42"
grep -q "STARTING" "$TRANSCRIPT" && pass "STARTING Telegram fired" \
                 || fail "STARTING Telegram missing"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub was invoked" \
                 || fail "python3 never invoked — aborted before the guarded call"
if grep -q "FAILED" "$TRANSCRIPT" && grep -q "Exit code: 42" "$TRANSCRIPT"; then
    py=$(grep -n "python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    fl=$(grep -n "FAILED" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    [ -n "$py" ] && [ -n "$fl" ] && [ "$fl" -gt "$py" ] \
        && pass "FAILED Telegram (w/ Exit code: 42) fired AFTER python3" \
        || fail "FAILED order wrong (py=$py fl=$fl)"
else
    fail "FAILED Telegram or 'Exit code: 42' missing — set -e abort regression"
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
grep -q "COMPLETED" "$TRANSCRIPT" && pass "COMPLETED Telegram fired" \
    || fail "COMPLETED Telegram missing"
grep -q "edge_validated : 3" "$TRANSCRIPT" \
    && pass "funnel SUMMARY counts present in COMPLETED (ISC-8)" \
    || fail "funnel SUMMARY counts missing from COMPLETED"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "ALARM fired on a clean run (false alarm)" \
    || pass "no false alarm on clean run"
rm -rf "$TEST_TMP"

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — edge-validate-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
