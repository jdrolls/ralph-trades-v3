#!/bin/bash
# Regression stub-harness for overnight-follower-heartbeat-wrapper.sh (#645 E1).
#
# Same stub-harness shape as test_execution_verify_wrapper.sh, adapted to the
# heartbeat's contract: the wrapper is QUIET on a clean run (it fires every
# 10 min — no STARTING/COMPLETED spam) and pages only on a `🚨 ALARM:
# follower-propagation ...` line (DIVERGENCE), a non-zero exit with no ALARM
# (FAILED), exit 124 (TIMED OUT), or a missing venv (ABORTED).
#
# flock + timeout are Linux-only — stubbed here so the harness runs on macOS.
#
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all
# Run: bash scripts/test_overnight_follower_heartbeat_wrapper.sh   (exit 0 = PASS)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/overnight-follower-heartbeat-wrapper.sh"
[[ -f "$WRAPPER" ]] || { echo "FAIL: wrapper not found at $WRAPPER"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

# Issue #1781: the notify-py stub transcripts "ARGV: ..." / "STDIN: ..." per
# notify.py --log-only call, so the tests can assert the --outcome each page
# carries; the envelope-builder call stays silent (no envelope => payload branch).
notify_outcome_argv() { awk -v needle="$1" '/^ARGV: /{argv=$0} index($0, "STDIN: ") && index($0, needle) {print argv; exit}' "$NOTIFY_PY_LOG"; }

run_case() {
    local mode="$1"
    TEST_TMP="$(mktemp -d)"
    local stub_bin="$TEST_TMP/stub-bin"
    local fake_engine="$TEST_TMP/engine"
    local fake_scripts="$TEST_TMP/scripts"
    TRANSCRIPT="$TEST_TMP/transcript.log"
    NOTIFY_PY_LOG="$TEST_TMP/notify-py.log"
    LOGFILE="$fake_engine/overnight_follower_heartbeat.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    if [[ "$mode" != "novenv" ]]; then
        printf ':\n' > "$fake_engine/.venv/bin/activate"
    fi
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$LOGFILE"
    cp "$WRAPPER" "$fake_scripts/overnight-follower-heartbeat-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$fake_scripts/"
    chmod +x "$fake_scripts/notify.sh"
    echo "# stub" > "$fake_scripts/overnight_follower_heartbeat.py"

    case "$mode" in
        divergence)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "🚨 ALARM: follower-propagation STALE_PROPAGATION strategy_id=243 sim=SimCT-Apex-3 follower=APEX detail=no echo"
echo "SUMMARY: seats_checked=7 findings=1 ok=6 errors=0"
exit 0
EOF
            ;;
        error)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "🚨 ALARM: follower-propagation ERROR (fail-closed): RuntimeError('db down')"
echo "SUMMARY: seats_checked=0 findings=0 ok=0 errors=1"
exit 1
EOF
            ;;
        clean)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY: seats_checked=7 findings=0 ok=7 errors=0"
exit 0
EOF
            ;;
        resolved)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "✅ RESOLVED: follower-propagation STALE_PROPAGATION strategy_id=243 sim=SimCT-Apex-3 follower=APEX cleared"
echo "SUMMARY: seats_checked=7 findings=0 ok=7 errors=0"
exit 0
EOF
            ;;
        crash)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "Traceback: unexpected non-ALARM crash" >&2
exit 5
EOF
            ;;
        *)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY: seats_checked=0 findings=0 ok=0 errors=0"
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
    cat > "$stub_bin/notify-py" <<EOF
#!/bin/bash
if [[ "\$*" == *alert_envelope.py* || "\$1" == "-c" ]]; then exit 0; fi
{ printf 'ARGV: %s\n' "\$*"; printf 'STDIN: '; cat; printf '\n'; } >> "$NOTIFY_PY_LOG"
exit 0
EOF
    chmod +x "$stub_bin/notify-py"
    cat > "$stub_bin/hostname" <<'EOF'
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
        cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
exit 124
EOF
    else
        cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
shift
exec "$@"
EOF
    fi
    chmod +x "$stub_bin/timeout"

    RC=0
    ( PATH="$stub_bin:$PATH" RALPH_NOTIFY_PYTHON="$stub_bin/notify-py" env ${CASE_ENV:-} bash "$fake_scripts/overnight-follower-heartbeat-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE divergence (ALARM, exit 0) ──"
run_case divergence
[ "$RC" -eq 0 ] && pass "exit 0 on findings (ALARM grep is the page trigger)" || fail "exit was $RC, expected 0"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub invoked" || fail "python3 never invoked"
grep -q "DIVERGENCE" "$TRANSCRIPT" && pass "DIVERGENCE page fired on ALARM (ISC-3)" \
    || fail "DIVERGENCE page NOT fired — ALARM grep broken"
# Order: page must fire AFTER python3 ran.
py=$(grep -n "python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
dv=$(grep -n "DIVERGENCE" "$TRANSCRIPT" | head -1 | cut -d: -f1)
[ -n "$py" ] && [ -n "$dv" ] && [ "$dv" -gt "$py" ] && pass "page fired AFTER python3 (no set -e abort)" \
    || fail "page order wrong (py=$py dv=$dv)"
rm -rf "$TEST_TMP"

echo "── CASE error (ALARM + exit 1, fail-closed) ──"
run_case error
[ "$RC" -eq 1 ] && pass "propagated exit 1 on fail-closed ERROR" || fail "exit was $RC, expected 1"
grep -q "DIVERGENCE" "$TRANSCRIPT" && pass "DIVERGENCE page fired on fail-closed ALARM (ISC-7)" \
    || fail "fail-closed ERROR did not page"
# Must not ALSO send the generic FAILED page (ALARM already covers it -> no double-page).
grep -q "FAILED" "$TRANSCRIPT" && fail "double-paged FAILED alongside DIVERGENCE" \
    || pass "no double-page (FAILED suppressed when ALARM present)"
rm -rf "$TEST_TMP"

echo "── CASE clean (silent) ──"
run_case clean
[ "$RC" -eq 0 ] && pass "exit 0 on clean run" || fail "exit was $RC, expected 0"
grep -q "curl" "$TRANSCRIPT" && fail "paged on a clean run (10-min spam regression)" \
    || pass "SILENT on clean run — no Telegram (ISC-10)"
grep -q "findings=0 ok=7" "$LOGFILE" && pass "clean SUMMARY logged" || fail "clean SUMMARY not logged"
rm -rf "$TEST_TMP"

echo "── CASE crash (exit 5, no ALARM) ──"
run_case crash
[ "$RC" -eq 5 ] && pass "propagated crash exit 5" || fail "exit was $RC, expected 5"
grep -q "FAILED" "$TRANSCRIPT" && pass "FAILED page fired on non-ALARM crash" \
    || fail "non-ALARM crash did not page FAILED"
grep -q "DIVERGENCE" "$TRANSCRIPT" && fail "DIVERGENCE page on a crash with no ALARM" \
    || pass "no DIVERGENCE page without an ALARM line"
rm -rf "$TEST_TMP"

echo "── CASE timeout124 ──"
run_case timeout124
[ "$RC" -eq 124 ] && pass "propagated exit 124 on timeout" || fail "exit was $RC, expected 124"
grep -q "TIMED OUT" "$TRANSCRIPT" && pass "TIMED OUT page fired" || fail "TIMED OUT page missing"
rm -rf "$TEST_TMP"

echo "── CASE novenv ──"
run_case novenv
[ "$RC" -eq 1 ] && pass "exit 1 on missing venv" || fail "exit was $RC, expected 1"
grep -q "ABORTED" "$TRANSCRIPT" && pass "ABORTED page fired on missing venv" || fail "ABORTED page missing"
rm -rf "$TEST_TMP"

echo "── CASE lockheld ──"
run_case lockheld
[ "$RC" -eq 0 ] && pass "exit 0 when lock held (clean skip)" || fail "exit was $RC, expected 0"
grep -q "curl" "$TRANSCRIPT" 2>/dev/null && fail "paged despite held lock — guard broken" \
    || pass "no page when lock held (guard short-circuited)"
grep -q "SKIPPED" "$LOGFILE" && pass "SKIPPED written to log on held lock" || fail "SKIPPED not in log"
rm -rf "$TEST_TMP"

echo "── CASE ctprobe default-on (#652 ISC-13) ──"
CASE_ENV=""
run_case ctprobe_default
grep -q -- "--ct-probe" "$TRANSCRIPT" && pass "wrapper passes --ct-probe by default (E3 LIVE, not dormant)" \
    || fail "wrapper did NOT pass --ct-probe by default"
grep -q -- "--no-ct-probe" "$TRANSCRIPT" && fail "passed --no-ct-probe with default env" \
    || pass "did not pass --no-ct-probe by default"
rm -rf "$TEST_TMP"

echo "── CASE ctprobe env kill-switch (#652 ISC-13) ──"
CASE_ENV="FOLLOWER_HEARTBEAT_CT_PROBE=0"
run_case ctprobe_off
CASE_ENV=""
grep -q -- "--no-ct-probe" "$TRANSCRIPT" && pass "FOLLOWER_HEARTBEAT_CT_PROBE=0 -> --no-ct-probe kill-switch" \
    || fail "kill-switch did NOT pass --no-ct-probe"
rm -rf "$TEST_TMP"

echo "── CASE divergence outcome stays actionable (#1781) ──"
run_case divergence
argv="$(notify_outcome_argv 'DIVERGENCE')"
[[ "$argv" == *'--outcome actionable'* ]] \
    && pass "DIVERGENCE page reaches the audit writer as actionable" \
    || fail "DIVERGENCE outcome wrong (argv=$argv)"
[[ "$argv" != *'--outcome lifecycle'* ]] \
    && pass "DIVERGENCE never classified as lifecycle" \
    || fail "DIVERGENCE misclassified as lifecycle (argv=$argv)"
rm -rf "$TEST_TMP"

echo "── CASE resolved outcome is lifecycle_resolved (#1781) ──"
run_case resolved
[ "$RC" -eq 0 ] && pass "exit 0 on resolved run" || fail "exit was $RC, expected 0"
grep -q "RESOLVED" "$TRANSCRIPT" && pass "RESOLVED page fired" || fail "RESOLVED page missing"
argv="$(notify_outcome_argv 'RESOLVED')"
[[ "$argv" == *'--outcome lifecycle_resolved'* ]] \
    && pass "RESOLVED page reaches the audit writer as lifecycle_resolved" \
    || fail "RESOLVED outcome wrong (argv=$argv)"
grep -q "DIVERGENCE" "$TRANSCRIPT" && fail "DIVERGENCE page fired on a resolved run" \
    || pass "no DIVERGENCE page on a resolved run"
rm -rf "$TEST_TMP"

echo "── CASE crash + timeout keep actionable outcome (#1781) ──"
run_case crash
argv="$(notify_outcome_argv 'FAILED')"
[[ "$argv" == *'--outcome actionable'* ]] \
    && pass "FAILED page on crash stays actionable" \
    || fail "crash FAILED outcome wrong (argv=$argv)"
rm -rf "$TEST_TMP"
run_case timeout124
argv="$(notify_outcome_argv 'TIMED OUT')"
[[ "$argv" == *'--outcome actionable'* ]] \
    && pass "TIMED OUT page stays actionable" \
    || fail "TIMED OUT outcome wrong (argv=$argv)"
rm -rf "$TEST_TMP"

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — overnight-follower-heartbeat-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
