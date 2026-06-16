#!/usr/bin/env bash
# Stub-harness for ralph-live-heartbeat.sh `in_market_session()` — #643 watchdog
# widen to the full CME Globex envelope (EPIC #595·P3-C).
#
# The auto-restart window was widened from the #597 OVERLAP-pilot band
# (12:00–20:00 UTC) to the FULL CME Globex trading envelope, computed in the
# exchange's home timezone (America/Chicago, DST-correct). The envelope is the
# UNION of every session a deployed seat could use (GLOBEX ⊇ RTH / OVERLAP /
# ASIA / LONDON / NY_EXT), so it is the permanent pre-deploy gate for any
# non-RTH seat. This harness extracts the SHIPPED function from the real script
# (not a copy) and exercises it with a stubbed `date`, proving:
#   * the full overnight session now returns IN (the new behavior),
#   * the Mon–Thu 16:00–17:00 CT daily maintenance break returns OUT,
#   * the weekly open (Sun 17:00 CT) / close (Fri 16:00 CT) boundaries,
#   * weekends are never in-session,
#   * a full CME maintenance cycle (in → break → out → reopen → in),
#   * leading-zero hours (08xx/09xx) don't trip bash octal arithmetic,
#   * a broken/empty `date` fails safe to OUT (alert-only, no auto-restart).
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

# Extract the CME_* constants + the in_market_session() body from the REAL
# script so we test what ships, not a hand-copied duplicate.
FUNC_SRC="$(sed -n '/^CME_DAILY_REOPEN_HHMM_CT=/,/^}/p' "$SCRIPT")"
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
    # Stub only the two `date` invocations in_market_session() makes. The
    # `TZ="America/Chicago"` prefix is consumed by the shell as a temp env var,
    # so the stub still sees just the format arg in "$*".
    date() { case "$*" in "+%u") echo "$STUB_DOW";; "+%H%M") echo "$STUB_HHMM";; *) command date "$@";; esac; }
    if in_market_session; then got=IN; else got=OUT; fi
    unset -f date
    if [ "$got" = "$expect" ]; then
        PASS=$((PASS + 1)); echo "  ok   [$desc] dow=$STUB_DOW hhmm=$STUB_HHMM -> $got"
    else
        FAIL=$((FAIL + 1)); echo "  FAIL [$desc] dow=$STUB_DOW hhmm=$STUB_HHMM -> $got (expected $expect)"
    fi
}

echo "== in_market_session() — #643 full CME Globex envelope (America/Chicago) =="

# --- Weekly open (Sunday 17:00 CT) ---
check 7 1659 OUT "Sun 16:59 CT — one minute before weekly open"
check 7 1700 IN  "Sun 17:00 CT — weekly Globex open (inclusive)"
check 7 2300 IN  "Sun 23:00 CT — Sunday-night session"
check 7 0900 OUT "Sun 09:00 CT — weekend (before open)"

# --- Overnight / 24h sessions now IN (the new behavior, OUT pre-#643) ---
check 1 0000 IN  "Mon 00:00 CT — overnight (continued from Sun open)"
check 1 0830 IN  "Mon 08:30 CT — leading-zero hour (octal trap guard)"
check 1 0930 IN  "Mon 09:30 CT — leading-zero hour (octal trap guard)"
check 3 0300 IN  "Wed 03:00 CT — deep overnight (was OUT pre-#643)"
check 2 2200 IN  "Tue 22:00 CT — overnight"

# --- Mon–Thu daily maintenance break (16:00–17:00 CT) — a FULL maintenance cycle ---
check 1 1559 IN  "Mon 15:59 CT — pre-maintenance (in session)"
check 1 1600 OUT "Mon 16:00 CT — maintenance break start (closed)"
check 1 1630 OUT "Mon 16:30 CT — inside maintenance break"
check 1 1659 OUT "Mon 16:59 CT — last minute of maintenance break"
check 1 1700 IN  "Mon 17:00 CT — daily reopen (inclusive)"
check 4 1630 OUT "Thu 16:30 CT — maintenance break"
check 4 1700 IN  "Thu 17:00 CT — daily reopen"

# --- Weekly close (Friday 16:00 CT) + weekend gap ---
check 5 1559 IN  "Fri 15:59 CT — pre-close (in session)"
check 5 1600 OUT "Fri 16:00 CT — weekly close (exclusive) — weekend begins"
check 5 1700 OUT "Fri 17:00 CT — after close (weekend)"
check 5 2300 OUT "Fri 23:00 CT — weekend"

# --- Saturday never in-session ---
check 6 0900 OUT "Sat 09:00 CT — weekend"
check 6 1700 OUT "Sat 17:00 CT — weekend (time inside band, but Sat)"
check 6 2300 OUT "Sat 23:00 CT — weekend"

# --- Fail-safe: broken/empty date → OUT (alert-only, no auto-restart) ---
check ""  1200    OUT "empty dow — fail-safe to OUT"
check 1   ""      OUT "empty hhmm — fail-safe to OUT"
check 1   "garbage" OUT "non-numeric hhmm — fail-safe to OUT"
check 9   1200    OUT "out-of-range dow — fail-safe to OUT"

echo "---"
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
