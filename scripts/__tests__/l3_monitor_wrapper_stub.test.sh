#!/usr/bin/env bash
# scripts/__tests__/l3_monitor_wrapper_stub.test.sh
#
# #725 — mandatory stub-harness (FixIssue #52 ISC) for scripts/l3-monitor-wrapper.sh.
# Proves the wrapper's NEW behavioural shell logic end-to-end with controlled binary
# stubs (flock/timeout/python3/curl) — NO real DB, NO real venv, runs on any host:
#   1. python3 exits NON-ZERO  -> wrapper sends a FAILED Telegram AND exits non-zero
#      (gotcha #81: silence must never be the failure mode; EXIT_CODE captured under set -e).
#   2. python3 exits 0 with an "ALARM: l3_monitor" line -> wrapper escalates (SYSTEMIC ALARM)
#      even though the run exited 0 (the monitor prints ALARM but may exit 0).
#   3. python3 exits 0, clean summary -> wrapper sends COMPLETED, exit 0.
# Run: bash scripts/__tests__/l3_monitor_wrapper_stub.test.sh

set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAP="$REPO_ROOT/scripts/l3-monitor-wrapper.sh"
PASS=0
ok()  { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[ -f "$WRAP" ] || die "wrapper not found: $WRAP"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# Fake repo layout the wrapper resolves: scripts/ + engine/.venv/bin/activate + engine/.env
mkdir -p "$WORK/scripts" "$WORK/engine/.venv/bin"
cp "$WRAP" "$WORK/scripts/l3-monitor-wrapper.sh"
# #1310: the wrapper now delivers through the notify chokepoint, so the
# temp repo needs it too or the wrapper silently sends nothing.
cp "$REPO_ROOT/scripts/notify.sh" "$REPO_ROOT/scripts/notify.endpoint" "$WORK/scripts/"
chmod +x "$WORK/scripts/notify.sh"
echo "# fake venv activate" > "$WORK/engine/.venv/bin/activate"
printf 'TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_CHAT_ID=chat\n' > "$WORK/engine/.env"

# Stub bin: flock (acquired), timeout (run the command), curl (log calls), python3 (scripted).
STUB="$WORK/stubbin"
mkdir -p "$STUB"
cat > "$STUB/flock" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$STUB/timeout" <<'EOF'
#!/usr/bin/env bash
# drop the duration arg, exec the rest (mirror coreutils timeout for the stub)
shift
exec "$@"
EOF
cat > "$STUB/curl" <<'EOF'
#!/usr/bin/env bash
echo "CURL_CALLED $*" >> "$CURL_LOG"
exit 0
EOF
chmod +x "$STUB"/*

run_case() {
  # $1 = python3 exit code, $2 = stdout the python stub emits
  local rc="$1" out="$2"
  : > "$WORK/curl.log"
  cat > "$STUB/python3" <<EOF
#!/usr/bin/env bash
cat <<'PYOUT'
$out
PYOUT
exit $rc
EOF
  chmod +x "$STUB/python3"
  CURL_LOG="$WORK/curl.log" PATH="$STUB:$PINTPATH" bash "$WORK/scripts/l3-monitor-wrapper.sh"
}
PINTPATH="$PATH"

echo "═══ #725 l3-monitor-wrapper stub-harness ═══"

# ── Case 1: python3 fails (exit 2) → FAILED telegram + non-zero wrapper exit ──
set +e
run_case 2 "boom traceback" >/dev/null 2>&1
WRC=$?
set -e
[ "$WRC" -ne 0 ] || die "Case1 — wrapper must exit non-zero when python3 fails (got $WRC)"
grep -q "FAILED" "$WORK/curl.log" || die "Case1 — wrapper must send a FAILED Telegram on python3 failure"
ok "Case1 — python3 failure → wrapper exits non-zero AND sends FAILED (no silent success)"

# ── Case 2: exit 0 but ALARM line → SYSTEMIC ALARM escalation ──
set +e
run_case 0 "total=5 breaches=0 demoted=0 autodemote=False sla_action=n/a write_failures=0
ALARM: l3_monitor — 4/5 live seats unmonitorable (insufficient live evidence)" >/dev/null 2>&1
WRC=$?
set -e
[ "$WRC" -eq 0 ] || die "Case2 — wrapper should exit 0 when python3 exits 0 (got $WRC)"
grep -q "SYSTEMIC ALARM" "$WORK/curl.log" || die "Case2 — wrapper must escalate SYSTEMIC ALARM on an ALARM line despite exit 0"
ok "Case2 — exit 0 + ALARM line → wrapper escalates SYSTEMIC ALARM"

# ── Case 3: clean run → COMPLETED ──
set +e
run_case 0 "total=3 breaches=0 demoted=0 deferred_open_position=0 observed=0 healthy=3 verifying=0 fleet_match_rate=0.910 autodemote=False sla_action=n/a write_failures=0" >/dev/null 2>&1
WRC=$?
set -e
[ "$WRC" -eq 0 ] || die "Case3 — clean run should exit 0 (got $WRC)"
grep -q "COMPLETED" "$WORK/curl.log" || die "Case3 — clean run must send COMPLETED"
grep -q "SYSTEMIC ALARM" "$WORK/curl.log" && die "Case3 — clean run must NOT escalate ALARM"
ok "Case3 — clean run → COMPLETED, no false ALARM"

echo "═══ stub-harness PASSED ($PASS checks) ═══"
