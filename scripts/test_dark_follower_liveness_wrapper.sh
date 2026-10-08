#!/bin/bash
# Stub-harness regression test for dark-follower-liveness-wrapper.sh (#1057).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/dark-follower-liveness-wrapper.sh"
[[ -f "$WRAPPER" ]] || { echo "FAIL: wrapper not found"; exit 1; }
FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

run_case() {
    local mode="$1"
    TEST_TMP="$(mktemp -d)"
    local bin="$TEST_TMP/bin" engine="$TEST_TMP/engine" scripts="$TEST_TMP/scripts"
    TRANSCRIPT="$TEST_TMP/transcript.log"
    LOGFILE="$engine/dark_follower_liveness.log"
    mkdir -p "$bin" "$engine/.venv/bin" "$scripts"
    [[ "$mode" == "novenv" ]] || printf ':\n' > "$engine/.venv/bin/activate"
    printf 'TELEGRAM_BOT_TOKEN=stub-token\nTELEGRAM_CHAT_ID=stub-chat\n' > "$engine/.env"
    touch "$LOGFILE"
    cp "$WRAPPER" "$scripts/dark-follower-liveness-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$scripts/"
    mv "$scripts/notify.sh" "$scripts/notify-real.sh"
    cat > "$scripts/notify.sh" <<EOF
#!/bin/bash
echo "notify \$@" >> "$TRANSCRIPT"
exec "$scripts/notify-real.sh" "\$@"
EOF
    chmod +x "$scripts/notify.sh"
    cat > "$bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
case "$mode" in
  alarm) echo "🚨 ALARM: dark-follower-liveness DARK_FOLLOWER account=PA-123 firm=Apex master=SIM-1 master_fills=2 session_start=2026-07-13T13:30:00+00:00"; echo "SUMMARY: followers_checked=2 findings=1 ok=1 errors=0"; exit 0 ;;
  stale) echo "⚠️ STALE_SCOPE_EXIT: dark-follower-liveness subject=__whole_copier_dark__:PA-123 accounts=PA-123"; echo "SUMMARY: followers_checked=1 findings=0 ok=0 errors=0 skipped_stale=1 stale_scope_exits=1"; exit 0 ;;
  restricted) echo "⚠️ FOLLOWER_RESTRICTION: dark-follower-liveness class=confirmed account=BX103090-09 firm=bulenox rejected_copies=3 market_rejects=2 native_reason=\"Order can be placed by administrators only\" | action: disarm the Apex Copier tab mirroring to BX103090-09"; echo "SUMMARY: followers_checked=2 findings=0 ok=2 errors=0 follower_restrictions=1"; exit 0 ;;
  restrerr) echo "SUMMARY: followers_checked=2 findings=0 ok=2 errors=0 restriction_check_errors=1"; exit 0 ;;
  error) echo "SUMMARY: followers_checked=0 findings=0 ok=0 errors=1"; exit 1 ;;
  clean) echo "SUMMARY: followers_checked=2 findings=0 ok=2 errors=0"; exit 0 ;;
  *) echo "SUMMARY: followers_checked=0 findings=0 ok=0 errors=0"; exit 0 ;;
esac
EOF
    cat > "$bin/curl" <<EOF
#!/bin/bash
echo "curl \$@" >> "$TRANSCRIPT"
EOF
    cat > "$bin/flock" <<'EOF'
#!/bin/bash
exit 0
EOF
    cat > "$bin/hostname" <<'EOF'
#!/bin/bash
echo test-host
EOF
    cat > "$bin/timeout" <<EOF
#!/bin/bash
if [[ "$mode" == "timeout" ]]; then exit 124; fi
shift
exec "\$@"
EOF
    chmod +x "$bin"/*
    RC=0
    (PATH="$bin:$PATH" bash "$scripts/dark-follower-liveness-wrapper.sh") > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE novenv (ABORTED) ──"
run_case novenv
[[ "$RC" -eq 1 ]] && pass "missing venv exits 1" || fail "missing venv exit was $RC"
grep -q ABORTED "$TRANSCRIPT" && pass "ABORTED Telegram page fired" || fail "ABORTED page missing"
rm -rf "$TEST_TMP"

echo "── CASE error (FAILED) ──"
run_case error
[[ "$RC" -ne 0 ]] && pass "python error exits non-zero" || fail "python error exit was zero"
grep -q FAILED "$TRANSCRIPT" && pass "FAILED Telegram page fired" || fail "FAILED page missing"
rm -rf "$TEST_TMP"

echo "── CASE alarm (CRITICAL) ──"
run_case alarm
[[ "$RC" -eq 0 ]] && pass "finding exits 0" || fail "finding exit was $RC"
grep -q CRITICAL "$TRANSCRIPT" && pass "CRITICAL Telegram page fired" || fail "CRITICAL page missing"
grep -q 'DARK_FOLLOWER account=PA-123' "$TRANSCRIPT" && pass "page includes producer alarm" || fail "alarm text missing"
rm -rf "$TEST_TMP"

echo "── CASE stale scope exit (WARNING) ──"
run_case stale
[[ "$RC" -eq 0 ]] && pass "stale-scope finding exits 0" || fail "stale-scope exit was $RC"
grep -q 'STALE SCOPE' "$TRANSCRIPT" && pass "STALE SCOPE Telegram page fired" || fail "STALE SCOPE page missing"
grep -q 'STALE_SCOPE_EXIT' "$TRANSCRIPT" && pass "page includes stale-scope notice" || fail "stale-scope notice missing"
grep -q 'notify --type dark_follower_liveness --subject dark_follower --severity WARNING' "$TRANSCRIPT" \
    && pass "stale-scope audit classification is actionable liveness WARNING" \
    || fail "stale-scope audit classification mismatch"
rm -rf "$TEST_TMP"

echo "── CASE follower restriction (WARNING, #2100) ──"
run_case restricted
[[ "$RC" -eq 0 ]] && pass "restriction finding exits 0" || fail "restriction exit was $RC"
grep -q 'FOLLOWER RESTRICTED' "$TRANSCRIPT" && pass "FOLLOWER RESTRICTED page fired" || fail "restriction page missing"
grep -q 'account=BX103090-09' "$TRANSCRIPT" && pass "page names the restricted account" || fail "restricted account missing"
grep -q 'notify --type dark_follower_restriction --subject dark_follower --severity WARNING' "$TRANSCRIPT" \
    && pass "restriction page is a delivered WARNING" \
    || fail "restriction severity/type mismatch"
grep -q 'severity CRITICAL' "$TRANSCRIPT" && fail "restriction escalated to CRITICAL" || pass "restriction did not page CRITICAL"
rm -rf "$TEST_TMP"

echo "── CASE restriction detector error (WARNING, rate-limited, #2100) ──"
export DARK_FOLLOWER_RESTRICTION_ERR_STAMP="$(mktemp -u /tmp/dfl-restr-stamp.XXXXXX)"
run_case restrerr
[[ "$RC" -eq 0 ]] && pass "restriction error exits 0" || fail "restriction error exit was $RC"
grep -q 'restriction detector FAILED' "$TRANSCRIPT" && pass "detector-error page fired" || fail "detector-error page missing"
grep -q 'notify --type dark_follower_restriction --subject dark_follower --severity WARNING' "$TRANSCRIPT" \
    && pass "detector-error page is a delivered WARNING" || fail "detector-error severity/type mismatch"
rm -rf "$TEST_TMP"
run_case restrerr
grep -q 'restriction detector FAILED' "$TRANSCRIPT" && fail "detector-error re-paged inside 6h" || pass "detector-error page rate-limited by stamp"
rm -rf "$TEST_TMP" "$DARK_FOLLOWER_RESTRICTION_ERR_STAMP"
unset DARK_FOLLOWER_RESTRICTION_ERR_STAMP

echo "── CASE timeout (TIMED OUT) ──"
run_case timeout
[[ "$RC" -eq 124 ]] && pass "timeout preserves exit 124" || fail "timeout exit was $RC"
grep -q 'TIMED OUT' "$TRANSCRIPT" && pass "TIMED OUT Telegram page fired" || fail "timeout page missing"
rm -rf "$TEST_TMP"

echo "── CASE clean (silent) ──"
run_case clean
[[ "$RC" -eq 0 ]] && pass "clean summary exits 0" || fail "clean exit was $RC"
grep -q curl "$TRANSCRIPT" && fail "Telegram called for clean run" || pass "no Telegram page for clean run"
rm -rf "$TEST_TMP"

if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo "ALL PASSED — dark-follower-liveness-wrapper.sh stub-harness green"
    exit 0
fi
echo "$FAIL_COUNT assertion(s) failed"
exit 1
