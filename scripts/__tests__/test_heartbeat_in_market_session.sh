#!/usr/bin/env bash
# Stub-harness for ralph-live-heartbeat.sh `in_market_session()` — #597 watchdog widen.
#
# The window-start was widened 13:30→12:00 UTC so the OVERLAP-window pilot's
# 08:00 ET (12:00 UTC EDT) pre-open hours are inside the watchdog's auto-restart
# scope. This harness extracts the SHIPPED function from the real script (not a
# copy) and exercises it with a stubbed `date`, proving:
#   * the widened 12:00–13:30 UTC band now returns IN (the new behavior),
#   * the unchanged 13:30–20:00 RTH band still returns IN,
#   * pre-12:00 and post-20:00 still return OUT,
#   * weekends are never in-session.
#
# Run: bash scripts/__tests__/test_heartbeat_in_market_session.sh
# Exit 0 = all cases pass; non-zero = at least one failed.
#
# NB: the harness itself runs WITHOUT `set -u`. The shipped script keeps its own
# `set -uo pipefail`; here, stubbing `date` and re-entering in_market_session()'s
# own `local dow`/`local hhmm` under dynamic scoping creates a transient
# unset-variable window that `set -u` would abort on. The assertions below are
# what gate correctness, not the harness's own nounset posture.
set -o pipefail

SCRIPT="$(cd "$(dirname "$0")/.." && pwd)/ralph-live-heartbeat.sh"
[ -f "$SCRIPT" ] || { echo "FAIL: $SCRIPT not found"; exit 1; }

# Extract the MARKET_SESSION_* defaults + the in_market_session() body from the
# REAL script so we test what ships, not a hand-copied duplicate.
FUNC_SRC="$(sed -n '/^MARKET_SESSION_START_UTC=/,/^}/p' "$SCRIPT")"
if [ -z "$FUNC_SRC" ] || ! grep -q 'in_market_session()' <<<"$FUNC_SRC"; then
    echo "FAIL: could not extract in_market_session() from $SCRIPT"
    exit 1
fi
# shellcheck disable=SC2086
eval "$FUNC_SRC"

PASS=0
FAIL=0
check() {
    # NB: distinct names from in_market_session()'s own `local dow`/`local hhmm`
    # — under bash dynamic scoping a same-named stub var resolves to the callee's
    # (unset, mid-assignment) local and trips `set -u`.
    local STUB_DOW="$1" STUB_HHMM="$2" expect="$3" desc="$4" got
    # Stub only the two `date` invocations in_market_session() makes.
    date() { case "$*" in "-u +%u") echo "$STUB_DOW";; "-u +%H%M") echo "$STUB_HHMM";; *) command date "$@";; esac; }
    if in_market_session; then got=IN; else got=OUT; fi
    unset -f date
    if [ "$got" = "$expect" ]; then
        PASS=$((PASS + 1)); echo "  ok   [$desc] dow=$STUB_DOW hhmm=$STUB_HHMM -> $got"
    else
        FAIL=$((FAIL + 1)); echo "  FAIL [$desc] dow=$STUB_DOW hhmm=$STUB_HHMM -> $got (expected $expect)"
    fi
}

echo "== in_market_session() — #597 widened watchdog window =="
# Widened band (the new behavior — these were OUT before #597):
check 1 1200 IN  "Mon 08:00 ET — exact widened start boundary"
check 1 1230 IN  "Mon 08:30 ET — inside OVERLAP pre-open"
check 3 1300 IN  "Wed 09:00 ET — widened band (was OUT pre-#597)"
# Unchanged RTH band still IN:
check 1 1330 IN  "Mon 09:30 ET — RTH open"
check 5 1959 IN  "Fri 15:59 ET — pre-close"
# Boundaries OUT:
check 1 1159 OUT "Mon 07:59 ET — one minute before widened start"
check 1 2000 OUT "Mon 16:00 ET — end boundary (exclusive)"
check 1 2030 OUT "Mon 16:30 ET — after end"
# Weekends never in-session, even inside the time band:
check 6 1230 OUT "Sat 08:30 ET — weekend"
check 7 1500 OUT "Sun 11:00 ET — weekend"

echo "---"
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
