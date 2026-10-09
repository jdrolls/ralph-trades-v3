#!/usr/bin/env bash
# nt_heartbeat_coverage_wrapper.test.sh — hermetic harness for the #2156 coverage guard.
#
# Runs the REAL wrapper in a scratch tree with a stub checker and a stub notify.sh,
# and checks the systemd units' deployability. It never touches a DB, host, or systemd.
#   1. checker exit 0 -> wrapper exit 0, no page
#   2. checker exit 1 (findings, paged by the checker itself) -> exit 1, no second page,
#      but only with a SUMMARY: status=findings line; a bare exit 1 (uncaught
#      Python exception) is a failure and pages
#   3. checker exit 2 (DB error) -> exit 2 and one WARNING page (never a silent pass)
#   4. checker crash (exit 7) -> exit 7 and a WARNING page (gotcha #81 capture works)
#   5. missing venv python -> exit 2 and a WARNING page
#   6. the wrapper alerts only through notify.sh, never a fresh curl
#   7. units are manifest-owned on live, SAFE on live only, %h-addressed, RALPH_DB_LOCAL=1
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAPPER="$REPO_ROOT/scripts/nt-heartbeat-coverage-wrapper.sh"
SERVICE="$REPO_ROOT/scripts/systemd/ralph-nt-heartbeat-coverage.service"
TIMER="$REPO_ROOT/scripts/systemd/ralph-nt-heartbeat-coverage.timer"
MANIFEST="$REPO_ROOT/scripts/systemd/UNITS_MANIFEST.tsv"
SMOKE="$REPO_ROOT/scripts/smoke-audit-timers.sh"
PASS=0
FAIL=0
pass() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }

SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT
TREE="$SCRATCH/repo"
mkdir -p "$TREE/scripts" "$TREE/engine/.venv/bin"
cp "$WRAPPER" "$TREE/scripts/nt-heartbeat-coverage-wrapper.sh"
printf 'TELEGRAM_BOT_TOKEN=t\nTELEGRAM_CHAT_ID=c\n' > "$TREE/engine/.env"
NOTIFY_LOG="$SCRATCH/notify.log"
cat > "$TREE/scripts/notify.sh" <<EOF
#!/bin/bash
printf '%s\n' "\$*" >> "$NOTIFY_LOG"
EOF
chmod +x "$TREE/scripts/notify.sh"
# The stub "python" ignores the script path and emits what STUB_RC/STUB_OUT say.
cat > "$TREE/engine/.venv/bin/python3" <<'EOF'
#!/bin/bash
[[ -n "${STUB_OUT:-}" ]] && printf '%s\n' "$STUB_OUT"
exit "${STUB_RC:-0}"
EOF
chmod +x "$TREE/engine/.venv/bin/python3"

run_case() {
    : > "$NOTIFY_LOG"
    local rc=0
    HOME="$SCRATCH/home" NT_HEARTBEAT_COVERAGE_LOCK="$SCRATCH/lock" \
        NT_HEARTBEAT_COVERAGE_LOG="$SCRATCH/run.log" \
        STUB_RC="$1" STUB_OUT="${2:-}" "${@:3}" \
        bash "$TREE/scripts/nt-heartbeat-coverage-wrapper.sh" > "$SCRATCH/out" 2>&1 || rc=$?
    echo "$rc"
}
pages() { grep -c -- '--severity WARNING' "$NOTIFY_LOG" 2>/dev/null || true; }

rc="$(run_case 0 'SUMMARY: status=ok roots=21')"
[[ "$rc" == 0 && "$(pages)" == 0 ]] && pass "ok run exits 0 and pages nothing" || fail "ok run rc=$rc pages=$(pages)"

rc="$(run_case 1 'SUMMARY: status=findings roots=21')"
[[ "$rc" == 1 && "$(pages)" == 0 ]] && pass "findings exit 1 without a second wrapper page" || fail "findings rc=$rc pages=$(pages)"

rc="$(run_case 1 'Traceback (most recent call last): ValueError')"
[[ "$rc" == 2 && "$(pages)" == 1 ]] && grep -q 'without a valid SUMMARY line' "$NOTIFY_LOG" \
    && pass "exit 1 without a findings SUMMARY is a failure and pages" || fail "bare exit 1 rc=$rc pages=$(pages)"

rc="$(run_case 0 '')"
[[ "$rc" == 2 && "$(pages)" == 1 ]] && pass "exit 0 without an ok SUMMARY is a failure and pages" || fail "bare exit 0 rc=$rc pages=$(pages)"

rc="$(run_case 2 'ERROR: coverage could not be evaluated: OperationalError')"
[[ "$rc" == 2 && "$(pages)" == 1 ]] && grep -q 'nt_heartbeat_coverage_failed' "$NOTIFY_LOG" \
    && grep -q 'UNKNOWN, not proven clean' "$NOTIFY_LOG" \
    && pass "DB error exits 2 and pages WARNING" || fail "DB error rc=$rc pages=$(pages)"

rc="$(run_case 7 'Traceback (most recent call last)')"
[[ "$rc" == 7 && "$(pages)" == 1 ]] && pass "crash exit is captured (gotcha #81) and paged" || fail "crash rc=$rc pages=$(pages)"

rc="$(run_case 0 'SUMMARY: status=ok roots=21' env NT_HEARTBEAT_COVERAGE_PYTHON="$SCRATCH/nope/python3")"
[[ "$rc" == 2 && "$(pages)" == 1 ]] && grep -q 'nt_heartbeat_coverage_aborted' "$NOTIFY_LOG" \
    && pass "missing venv python exits 2 and pages" || fail "missing python rc=$rc pages=$(pages)"

# Comments may name the forbidden pattern; executable lines may not.
if grep -hvE '^[[:space:]]*#' "$WRAPPER" "$REPO_ROOT/scripts/nt_heartbeat_coverage.py" | grep -qE 'curl|api\.telegram\.org'; then
    fail "wrapper/checker contain a raw curl or Telegram URL"
else
    pass "alerts only through the notify chokepoint"
fi
grep -q 'EXIT_CODE=0' "$WRAPPER" && grep -q '|| EXIT_CODE=\$?' "$WRAPPER" \
    && pass "wrapper uses the gotcha #81 capture" || fail "gotcha #81 capture missing"

# ── unit deployability ───────────────────────────────────────────────────────
[[ "$(awk -F'\t' '$1=="ralph-nt-heartbeat-coverage.timer"{print $2}' "$MANIFEST")" == live ]] \
    && pass "manifest owns the timer on ralph-live" || fail "manifest row missing or not live"
# Capture before grepping: `cmd | grep -q` under pipefail fails intermittently
# when grep exits early and the producer takes SIGPIPE.
SMOKE_LIVE="$(bash "$SMOKE" live --list-expected)" || fail "smoke-audit live listing failed"
SMOKE_DISC="$(bash "$SMOKE" discovery --list-expected)" || fail "smoke-audit discovery listing failed"
grep -q $'^ralph-nt-heartbeat-coverage\tSAFE$' <<<"$SMOKE_LIVE" \
    && pass "smoke-audit classifies it SAFE on live" || fail "not SAFE on live"
grep -q '^ralph-nt-heartbeat-coverage' <<<"$SMOKE_DISC" \
    && fail "also registered on discovery" || pass "not registered on discovery"
UNIT_BODY="$(grep -hv '^#' "$SERVICE" "$TIMER")"
grep -qE '/home/|/root/' <<<"$UNIT_BODY" \
    && fail "absolute home path in units" || pass "units use %h only"
grep -q '^Environment=RALPH_DB_LOCAL=1$' "$SERVICE" && pass "service sets RALPH_DB_LOCAL=1 (gotcha #107)" || fail "RALPH_DB_LOCAL missing"
grep -q '^ExecStart=/bin/bash %h/live/ralph-trades-v3/scripts/nt-heartbeat-coverage-wrapper.sh$' "$SERVICE" \
    && pass "ExecStart runs the wrapper through /bin/bash" || fail "ExecStart wrong"
grep -q '^OnCalendar=Mon..Fri \*-\*-\* 10:30:00 UTC$' "$TIMER" && grep -q '^OnCalendar=Mon..Fri \*-\*-\* 16:00:00 UTC$' "$TIMER" \
    && pass "timer fires Mon-Fri 10:30 and 16:00 UTC" || fail "timer schedule wrong"
if command -v systemd-analyze >/dev/null 2>&1; then
    systemd-analyze calendar 'Mon..Fri *-*-* 10:30:00 UTC' >/dev/null 2>&1 \
        && pass "OnCalendar expression parses" || fail "OnCalendar does not parse"
fi

echo "nt_heartbeat_coverage_wrapper: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
