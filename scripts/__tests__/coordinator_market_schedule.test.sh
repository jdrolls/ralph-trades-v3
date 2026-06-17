#!/usr/bin/env bash
# coordinator_market_schedule.test.sh — runtime stub-harness regression test
# for scripts/coordinator-market-schedule.sh (issue #621).
#
# Unlike a logic-mirror test, this harness EXECUTES the real script with the
# external binaries it calls (`date`, `systemctl`) replaced by PATH stubs, so
# it exercises the script's actual control flow — not a copy of it. The stubs
# inject the ET wall-clock (HHMM + day-of-week) and the engine's active state,
# and record whether the real script issued `systemctl ... stop` / `start`.
#
# Core assertion (the #621 fix): the discovery coordinator is STOPPED starting
# at 08:00 ET (was 09:00), giving the live executor ~90 min of uncontended
# IBKR feed warmup before the 09:30 RTH open. The 0800 boundary case is the
# regression that proves the fix — pre-#621 it would have been off-hours.
#
# Run from anywhere:
#   bash scripts/__tests__/coordinator_market_schedule.test.sh
#
# Exit 0 on pass, exit 1 on any assertion failure.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="${SCRIPT_DIR}/coordinator-market-schedule.sh"

if [[ ! -f "$SCRIPT" ]]; then
  echo "FAIL: cannot find target script at $SCRIPT"
  exit 1
fi

PASS=0
FAIL=0

# --- Build the stub PATH dir (date + systemctl) ---------------------------
STUBDIR="$(mktemp -d)"
trap 'rm -rf "$STUBDIR"' EXIT

cat > "${STUBDIR}/date" <<'STUB'
#!/usr/bin/env bash
# Inject the ET clock the real script reads. STUB_ET_HHMM / STUB_ET_DOW are
# passed via env; the -u/%FT%TZ timestamp call gets a fixed value.
for a in "$@"; do
  case "$a" in
    +%H%M)   echo "${STUB_ET_HHMM}";   exit 0 ;;
    +%u)     echo "${STUB_ET_DOW}";    exit 0 ;;
    +%FT%TZ) echo "2026-06-17T00:00:00Z"; exit 0 ;;
  esac
done
# Fail loud on an unhandled date format so a future script change that calls
# date differently self-announces instead of silently getting a constant.
echo "STUB date: UNHANDLED arg(s): $*" >&2
exit 2
STUB
chmod +x "${STUBDIR}/date"

cat > "${STUBDIR}/systemctl" <<'STUB'
#!/usr/bin/env bash
# Mimic `systemctl --user is-active|stop|start <unit>`. is-active echoes the
# injected state (real systemctl writes the state to stdout); stop/start append
# the verb to the actions file so the harness can assert what the script did.
verb=""
for a in "$@"; do
  case "$a" in
    is-active|stop|start) verb="$a"; break ;;
  esac
done
case "$verb" in
  is-active)
    echo "${STUB_ENGINE_ACTIVE}"
    [ "${STUB_ENGINE_ACTIVE}" = "active" ] && exit 0 || exit 3
    ;;
  stop)  echo "stop"  >> "${RALPH_TEST_ACTIONS}"; exit "${STUB_STOP_RC:-0}" ;;
  start) echo "start" >> "${RALPH_TEST_ACTIONS}"; exit "${STUB_START_RC:-0}" ;;
esac
exit 0
STUB
chmod +x "${STUBDIR}/systemctl"

# Runs the REAL script under the stubs and echoes the action it took
# ("stop" / "start" / "none"). Fails the test if the script exits non-zero.
run_case() {
  local hhmm="$1" dow="$2" active="$3"
  local actions; actions="$(mktemp)"
  local rc
  PATH="${STUBDIR}:${PATH}" \
    STUB_ET_HHMM="$hhmm" STUB_ET_DOW="$dow" STUB_ENGINE_ACTIVE="$active" \
    RALPH_TEST_ACTIONS="$actions" \
    bash "$SCRIPT" >/dev/null 2>&1
  rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "__SCRIPT_NONZERO_${rc}__"
    rm -f "$actions"
    return
  fi
  if [[ -s "$actions" ]]; then
    tr '\n' ' ' < "$actions" | sed 's/ *$//'
  else
    echo "none"
  fi
  rm -f "$actions"
}

assert_action() {
  local label="$1" hhmm="$2" dow="$3" active="$4" expected="$5"
  local got; got="$(run_case "$hhmm" "$dow" "$active")"
  if [[ "$got" == "$expected" ]]; then
    echo "PASS: $label (ET ${hhmm} dow${dow} active=${active} -> ${got})"
    PASS=$((PASS + 1))
  else
    echo "FAIL: $label (ET ${hhmm} dow${dow} active=${active}) expected '${expected}' got '${got}'"
    FAIL=$((FAIL + 1))
  fi
}

echo "--- coordinator-market-schedule.sh runtime stub-harness (issue #621) ---"

# ===== The #621 fix: 08:00 ET cutover (was 09:00) =========================
# 07:59 is still off-hours -> engine must remain running (no stop).
assert_action "07:59 weekday, active -> stays running"        0759 1 active   none
assert_action "07:59 weekday, inactive -> started"            0759 1 inactive start
# 08:00 is the NEW market-hours boundary -> engine must be stopped. Pre-#621
# (PAUSE_START=900) this was off-hours and the engine kept running through the
# pre-open warmup. THIS is the regression that proves the fix.
assert_action "08:00 weekday, active -> STOPPED (the fix)"     0800 1 active   stop
assert_action "08:00 weekday, inactive -> already stopped"    0800 1 inactive none
assert_action "08:30 weekday, active -> stopped (pre-open)"   0830 1 active   stop
# Pin the WEEKDAY UPPER EDGE: Friday (dow5) is the last market day. The gate is
# `dow>=1 && dow<=5`; without a dow5 case an off-by-one to `dow<5` would slip.
assert_action "08:00 Friday (dow5 upper edge), active -> stop" 0800 5 active   stop

# ===== Unchanged in-session behavior ======================================
assert_action "09:00 weekday, active -> stopped"              0900 1 active   stop
assert_action "09:30 weekday open, active -> stopped"         0930 1 active   stop
assert_action "12:00 weekday midday, active -> stopped"       1200 1 active   stop
assert_action "16:14 weekday, active -> stopped"              1614 1 active   stop

# ===== Close-side boundary (PAUSE_END=1615 exclusive) =====================
assert_action "16:15 weekday, inactive -> resumed (start)"    1615 1 inactive start
assert_action "16:15 weekday, active -> already running"      1615 1 active   none
assert_action "18:00 weekday evening, inactive -> started"    1800 1 inactive start

# ===== Weekend: always off-hours (engine runs for discovery) ==============
assert_action "08:00 Saturday, inactive -> started"           0800 6 inactive start
assert_action "08:00 Saturday, active -> stays running"       0800 6 active   none
assert_action "10:00 Sunday, active -> stays running"         1000 7 active   none

# ===== Money-path: a FAILED stop must emit a loud, greppable ERROR ========
# (silent-failure-hunter MEDIUM) If `systemctl stop` fails under set -uo
# pipefail, the engine keeps running into market hours — the exact starvation
# #621 prevents. Assert the loud ERROR lands on stderr so it is diagnosable.
stop_fail_stderr() {
  local out
  out="$(PATH="${STUBDIR}:${PATH}" \
    STUB_ET_HHMM=0800 STUB_ET_DOW=1 STUB_ENGINE_ACTIVE=active \
    STUB_STOP_RC=1 RALPH_TEST_ACTIONS="$(mktemp)" \
    bash "$SCRIPT" 2>&1 >/dev/null)"
  echo "$out"
}
ERR="$(stop_fail_stderr)"
if echo "$ERR" | grep -q "ERROR: failed to stop"; then
  echo "PASS: failed stop emits loud ERROR to stderr"
  PASS=$((PASS + 1))
else
  echo "FAIL: failed stop did NOT emit 'ERROR: failed to stop' (got: '${ERR}')"
  FAIL=$((FAIL + 1))
fi

echo "---"
echo "PASS=${PASS} FAIL=${FAIL}"

if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
