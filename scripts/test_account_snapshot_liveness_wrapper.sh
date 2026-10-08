#!/bin/bash
# Regression stub-harness for account-snapshot-liveness-wrapper.sh (#1055).
# Stubs flock/timeout/curl/python3 in a synthetic PATH: no real venv, DB, or
# network is used. It also executes the monitor's pure peer-gate helper with the
# real local Python interpreter to prove whole-host stale suppression offline.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/account-snapshot-liveness-wrapper.sh"
MONITOR="$SCRIPT_DIR/account_snapshot_liveness.py"
REAL_PYTHON="$(command -v python3)"
[[ -f "$WRAPPER" && -f "$MONITOR" ]] || { echo "FAIL: monitor wrapper files not found"; exit 1; }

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
    LOGFILE="$fake_engine/account_snapshot_liveness.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    if [[ "$mode" != "novenv" ]]; then
        printf ':\n' > "$fake_engine/.venv/bin/activate"
    fi
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$LOGFILE"
    cp "$WRAPPER" "$fake_scripts/account-snapshot-liveness-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$fake_scripts/"
    chmod +x "$fake_scripts/notify.sh"
    echo "# stub" > "$fake_scripts/account_snapshot_liveness.py"

    case "$mode" in
        stale)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "🚨 ALARM: account-snapshot-liveness STALE_SNAPSHOT account=PA-123 firm=Apex lag_min=95 last_received=2026-07-13T00:00:00+00:00 fresh_peers=4"
echo "SUMMARY: accounts_checked=5 findings=1 ok=4 errors=0"
exit 0
EOF
            ;;
        all_fresh)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY: accounts_checked=5 findings=0 ok=5 errors=0"
exit 0
EOF
            ;;
        error)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "🚨 ALARM: account-snapshot-liveness ERROR (fail-closed): RuntimeError('db down')"
echo "SUMMARY: accounts_checked=0 findings=0 ok=0 errors=1"
exit 1
EOF
            ;;
        *)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "SUMMARY: accounts_checked=0 findings=0 ok=0 errors=0"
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
    cat > "$stub_bin/hostname" <<'EOF'
#!/bin/bash
echo "test-host"
EOF
    chmod +x "$stub_bin/hostname"
    cat > "$stub_bin/flock" <<'EOF'
#!/bin/bash
exit 0
EOF
    chmod +x "$stub_bin/flock"
    cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
shift
exec "$@"
EOF
    chmod +x "$stub_bin/timeout"

    RC=0
    ( PATH="$stub_bin:$PATH" bash "$fake_scripts/account-snapshot-liveness-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE stale (synthetic stale account pages) ──"
run_case stale
[ "$RC" -eq 0 ] && pass "exit 0 on a surfaced stale finding" || fail "exit was $RC, expected 0"
grep -q "sendMessage" "$TRANSCRIPT" && pass "CRITICAL sendMessage call fired" || fail "CRITICAL page missing"
grep -q "STALE_SNAPSHOT account=PA-123" "$TRANSCRIPT" && pass "page contains the stale-account ALARM" \
    || fail "page does not contain stale ALARM text"
rm -rf "$TEST_TMP"

echo "── CASE all_fresh (silent) ──"
run_case all_fresh
[ "$RC" -eq 0 ] && pass "exit 0 when all accounts are fresh" || fail "exit was $RC, expected 0"
grep -q "curl" "$TRANSCRIPT" && fail "curl invoked on all-fresh run" \
    || pass "no curl/sendMessage on all-fresh run"
grep -q "findings=0 ok=5" "$LOGFILE" && pass "all-fresh SUMMARY logged" \
    || fail "all-fresh SUMMARY missing from log"
rm -rf "$TEST_TMP"

echo "── CASE error (fail-closed ERROR pages once) ──"
run_case error
[ "$RC" -eq 1 ] && pass "propagated fail-closed exit 1" || fail "exit was $RC, expected 1"
grep -q "CRITICAL" "$TRANSCRIPT" && pass "CRITICAL page fired on ERROR ALARM" \
    || fail "ERROR did not page CRITICAL"
grep -q "FAILED" "$TRANSCRIPT" && fail "double-paged FAILED alongside ERROR ALARM" \
    || pass "no double-page when ERROR ALARM already covers failure"
rm -rf "$TEST_TMP"

echo "── CASE novenv (ABORTED) ──"
run_case novenv
[ "$RC" -eq 1 ] && pass "exit 1 on missing venv" || fail "exit was $RC, expected 1"
grep -q "ABORTED" "$TRANSCRIPT" && pass "ABORTED sendMessage fired" || fail "ABORTED page missing"
rm -rf "$TEST_TMP"

echo "── CASE pure peer gate (whole-host stale suppression) ──"
PURE_OUT="$($REAL_PYTHON - "$MONITOR" <<'PY'
import importlib.util
import sys
from datetime import datetime, timedelta, timezone

spec = importlib.util.spec_from_file_location("snapshot_liveness", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
now = datetime(2026, 7, 13, tzinfo=timezone.utc)
all_stale = [
    module.AccountSnapshot("PA-1", "Apex", now - timedelta(minutes=91)),
    module.AccountSnapshot("PA-2", "Apex", now - timedelta(minutes=100)),
]
findings, suppressed, fresh_count, never_posted = module.evaluate_snapshot_liveness(all_stale, 90, now)
assert findings == []
assert suppressed == 2
assert fresh_count == 0
assert never_posted == 0
with_peer = all_stale + [module.AccountSnapshot("PA-3", "Apex", now - timedelta(minutes=1))]
findings, suppressed, fresh_count, _ = module.evaluate_snapshot_liveness(with_peer, 90, now)
assert len(findings) == 2
assert all(finding.fresh_peers == 1 for finding in findings)
assert suppressed == 0
assert fresh_count == 1
print("peer-gate assertions passed")
PY
)" || PURE_RC=$?
PURE_RC="${PURE_RC:-0}"
[ "$PURE_RC" -eq 0 ] && grep -q "peer-gate assertions passed" <<< "$PURE_OUT" \
    && pass "all-stale fleet is suppressed; a fresh peer surfaces each stale account" \
    || fail "pure peer-gate assertions failed: ${PURE_OUT:-no output}"

echo "── CASE dry-run dedup guard (static control-flow assertion) ──"
if "$REAL_PYTHON" - "$MONITOR" <<'PY'
import ast
import sys

tree = ast.parse(open(sys.argv[1]).read())
run = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run")
dry_run_if = next(
    node for node in ast.walk(run)
    if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "dry_run"
)
assert dry_run_if.orelse
dedup_calls = {
    node.func.id for node in ast.walk(run)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    and node.func.id in {
        "classify_fire_sync", "record_fire_sync", "list_open_subjects_sync", "acknowledge_sync"
    }
}
assert dedup_calls == {
    "classify_fire_sync", "record_fire_sync", "list_open_subjects_sync", "acknowledge_sync"
}
for call in [
    node for node in ast.walk(run)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    and node.func.id in dedup_calls
]:
    assert any(call in ast.walk(branch) for branch in dry_run_if.orelse)
print("all dedup calls are exclusively in the non-dry-run AST branch")
PY
then
    pass "all dedup calls are exclusively in the non-dry-run branch"
else
    fail "dry-run control-flow assertion failed"
fi

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — account-snapshot-liveness-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
