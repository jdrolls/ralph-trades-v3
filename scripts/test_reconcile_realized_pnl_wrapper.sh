#!/bin/bash
# Regression test for reconcile-realized-pnl-wrapper.sh (issue #818) — stub-harness probe.
#
# Same stub harness as test_link_roundtrip_wrapper.sh, adapted to the reconciler's
# failure-gated Telegram posture: SUCCESS IS SILENT (SUMMARY -> log only, no Telegram, per
# #800 noise-gating); Telegram fires ONLY on a non-zero exit. flock + timeout are Linux-only
# (absent on the macOS test host) — both are stubbed so the harness exercises the real wrapper
# control-flow rather than short-circuiting on a missing binary (the macOS stub-harness gotcha:
# an unstubbed flock exits 127 -> SKIP branch -> a silent exit-0 "pass" that ran nothing).
#
# Run: bash scripts/test_reconcile_realized_pnl_wrapper.sh   (exit 0 = PASS)
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/reconcile-realized-pnl-wrapper.sh"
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
    LOGFILE="$fake_engine/reconcile_realized_pnl.log"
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
    touch "$fake_engine/reconcile_realized_pnl.log"
    cp "$WRAPPER" "$fake_scripts/reconcile-realized-pnl-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$fake_scripts/"
    chmod +x "$fake_scripts/notify.sh"
    echo "# stub" > "$fake_scripts/reconcile_realized_pnl.py"

    case "$mode" in
        fail)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "[ERROR] simulated reconcile DB crash" >&2
exit 17
EOF
            ;;
        verifyfail)
            # verify_reconciliation found a residual divergent position -> main() returns 1.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY examined=4 corrected=1 divergent=1 skip_sanity=0"
echo "[FAIL] verify_reconciliation: 1 position(s) still divergent beyond \\\$5.00"
exit 1
EOF
            ;;
        clean)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "reconcile_realized_pnl: post-market realized P&L reconciliation (#814)"
echo "SUMMARY examined=5 corrected=2 divergent=0 skip_sanity=1"
echo "[OK] verify_reconciliation: no positions divergent beyond threshold"
exit 0
EOF
            ;;
        *)
            # used by timeout124 / novenv / lockheld (python3 may not run)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY examined=0 corrected=0 divergent=0 skip_sanity=0"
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
    # flock is Linux-only (absent on macOS); stub to acquire-OK so the wrapper proceeds past
    # its concurrency guard (lockheld -> exit 1 so the guard short-circuits).
    local flock_rc=0
    [[ "$mode" == "lockheld" ]] && flock_rc=1
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit $flock_rc
EOF
    chmod +x "$stub_bin/flock"
    # timeout is Linux-only (macOS has no `timeout`); stub to drop the duration arg and exec
    # the command so the stub python3 runs — except timeout124 mode, which exits 124.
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
    ( PATH="$stub_bin:$PATH" bash "$fake_scripts/reconcile-realized-pnl-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE fail ──"
run_case fail
[ "$RC" -eq 17 ] && pass "propagated python3 exit 17 (gotcha #81 recovery operator)" \
                 || fail "exit was $RC, expected 17"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub was invoked" \
                 || fail "python3 never invoked — aborted before the guarded call (missing-binary short-circuit?)"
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

echo "── CASE verifyfail (exit 1 = verify_reconciliation residual) ──"
run_case verifyfail
[ "$RC" -eq 1 ] && pass "propagated exit 1 on verify_reconciliation failure" || fail "exit was $RC, expected 1"
grep -q "FAILED" "$TRANSCRIPT" && pass "FAILED Telegram fired on verify_reconciliation residual" \
    || fail "FAILED Telegram missing on exit 1"
grep -q "Exit code: 1" "$TRANSCRIPT" && pass "Exit code: 1 surfaced (money-path discipline)" \
    || fail "Exit code: 1 not surfaced"
rm -rf "$TEST_TMP"

echo "── CASE clean (SUCCESS IS SILENT — no Telegram, SUMMARY to log) ──"
run_case clean
[ "$RC" -eq 0 ] && pass "exit 0 on clean run" || fail "exit was $RC, expected 0"
grep -q "python3 .*--apply" "$TRANSCRIPT" \
    && pass "wrapper invokes reconciler with --apply (writes corrections)" \
    || fail "wrapper did NOT pass --apply — reconciler would be a dry-run no-op"
grep -q "curl" "$TRANSCRIPT" \
    && fail "Telegram fired on a CLEAN run — success must be SILENT (#800 noise-gating)" \
    || pass "no Telegram on clean run (success is silent)"
grep -q "examined=5 corrected=2 divergent=0" "$LOGFILE" \
    && pass "SUMMARY line written to log on clean run" \
    || fail "SUMMARY line missing from log"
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
grep -q "curl" "$TRANSCRIPT" 2>/dev/null \
    && fail "Telegram fired despite held lock — concurrency guard broken" \
    || pass "no Telegram when lock held (guard short-circuited)"
grep -q "SKIPPED" "$LOGFILE" && pass "SKIPPED written to log when lock held" \
    || fail "SKIPPED not in log on held lock"
rm -rf "$TEST_TMP"

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — reconcile-realized-pnl-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
