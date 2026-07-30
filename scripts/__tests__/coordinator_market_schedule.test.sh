#!/usr/bin/env bash
# coordinator_market_schedule.test.sh — runtime stub-harness regression test
# for scripts/coordinator-market-schedule.sh (issues #621, #1046).
#
# Unlike a logic-mirror test, this harness EXECUTES the real script with the
# external binaries it calls (`date`, `systemctl`) replaced by PATH stubs, so
# it exercises the script's actual control flow — not a copy of it. The stubs
# inject the ET wall-clock (HHMM + day-of-week) and the engine's active state,
# and record whether the real script issued `systemctl ... stop` / `start`.
#
# Covers both modes. Issue #1046 (2026-07-13) defaults to keeping discovery
# running 24/7, while RALPH_COORDINATOR_MARKET_PAUSE=true restores issue
# #621's 08:00 ET pause (was 09:00) for legacy shared-box deployments.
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
  if [[ "${TEST_PAUSE_ENABLED+x}" = "x" ]]; then
    PATH="${STUBDIR}:${PATH}" \
      STUB_ET_HHMM="$hhmm" STUB_ET_DOW="$dow" STUB_ENGINE_ACTIVE="$active" \
      RALPH_TEST_ACTIONS="$actions" \
      RALPH_COORDINATOR_MARKET_PAUSE="$TEST_PAUSE_ENABLED" \
      bash "$SCRIPT" >/dev/null 2>&1
  else
    PATH="${STUBDIR}:${PATH}" \
      STUB_ET_HHMM="$hhmm" STUB_ET_DOW="$dow" STUB_ENGINE_ACTIVE="$active" \
      RALPH_TEST_ACTIONS="$actions" \
      bash "$SCRIPT" >/dev/null 2>&1
  fi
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

echo "--- coordinator-market-schedule.sh runtime stub-harness (issues #621, #1046) ---"

# ===== #1046 (2026-07-13): reconcile the engine RUNNING 24/7 ==============
# With no opt-in flag, former market hours must use the real script's
# ensure-RUNNING branch. A weekend start case proves off-hours parity.
unset TEST_PAUSE_ENABLED
assert_action "08:00 weekday, active -> stays running by default"  0800 1 active   none
assert_action "08:00 weekday, inactive -> starts by default"       0800 1 inactive start
assert_action "12:00 weekday, active -> stays running by default"  1200 1 active   none
assert_action "09:30 weekday, inactive -> starts by default"       0930 1 inactive start
assert_action "08:00 Saturday, inactive -> starts by default"      0800 6 inactive start
# Only the exact string "true" enables the legacy pause.
TEST_PAUSE_ENABLED=TRUE
assert_action "08:00 weekday, active -> stays running for nontrue flag" 0800 1 active none

# ===== The #621 fix: 08:00 ET cutover (was 09:00) =========================
# The legacy assertions remain intact, but now explicitly opt into the pause.
TEST_PAUSE_ENABLED=true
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
  if [[ "${TEST_PAUSE_ENABLED+x}" = "x" ]]; then
    out="$(PATH="${STUBDIR}:${PATH}" \
      STUB_ET_HHMM=0800 STUB_ET_DOW=1 STUB_ENGINE_ACTIVE=active \
      STUB_STOP_RC=1 RALPH_TEST_ACTIONS="$(mktemp)" \
      RALPH_COORDINATOR_MARKET_PAUSE="$TEST_PAUSE_ENABLED" \
      bash "$SCRIPT" 2>&1 >/dev/null)"
  else
    out="$(PATH="${STUBDIR}:${PATH}" \
      STUB_ET_HHMM=0800 STUB_ET_DOW=1 STUB_ENGINE_ACTIVE=active \
      STUB_STOP_RC=1 RALPH_TEST_ACTIONS="$(mktemp)" \
      bash "$SCRIPT" 2>&1 >/dev/null)"
  fi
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


# ===== #1343: sweep-lock deferral guard ====================================
# The keep-alive start branch must defer while the daily winner sweep holds
# its lock (the #810 resurrection class), and must behave normally when the
# lock is free or the lock file does not exist yet. flock is stubbed so the
# harness stays hermetic and OS-independent.
cat > "${STUBDIR}/flock" <<'STUB'
#!/usr/bin/env bash
# STUB_SWEEP_LOCKED=1 -> pretend another process holds the lock (flock -n fails).
[ "${STUB_SWEEP_LOCKED:-0}" = "1" ] && exit 1
exit 0
STUB
chmod +x "${STUBDIR}/flock"

sweep_case() {
  local present="$1" locked="$2" actions lockdir lock rc
  actions="$(mktemp)"; lockdir="$(mktemp -d)"; lock="${lockdir}/sweep.lock"
  [ "$present" = "1" ] && touch "$lock"
  PATH="${STUBDIR}:${PATH}" \
    STUB_ET_HHMM=2100 STUB_ET_DOW=1 STUB_ENGINE_ACTIVE=inactive \
    STUB_SWEEP_LOCKED="$locked" WEEKEND_REFRESH_LOCK="$lock" \
    RALPH_TEST_ACTIONS="$actions" \
    bash "$SCRIPT" >/dev/null 2>&1
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "__SCRIPT_NONZERO_${rc}__"
  elif [ -s "$actions" ]; then
    tr '\n' ' ' < "$actions" | sed 's/ *$//'
  else
    echo "none"
  fi
  rm -f "$actions" "$lock"
  rmdir "$lockdir" 2>/dev/null
}

assert_sweep() {
  local label="$1" present="$2" locked="$3" expected="$4"
  local got; got="$(sweep_case "$present" "$locked")"
  if [ "$got" = "$expected" ]; then
    echo "PASS: $label -> ${got}"
    PASS=$((PASS + 1))
  else
    echo "FAIL: $label expected '${expected}' got '${got}'"
    FAIL=$((FAIL + 1))
  fi
}

assert_sweep "sweep lock held -> engine start deferred"        1 1 none
assert_sweep "sweep lock present but free -> engine starts"    1 0 start
assert_sweep "sweep lock file absent -> engine starts"         0 1 start

echo "---"
echo "PASS=${PASS} FAIL=${FAIL}"

if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
