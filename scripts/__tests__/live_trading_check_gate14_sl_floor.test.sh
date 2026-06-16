#!/usr/bin/env bash
# live_trading_check_gate14_sl_floor.test.sh — stub-harness regression test for
# issue #653 (Component 1) Gate 14: sub-floor stop-loss canary in
# live-trading-check.sh.
#
# Gate 14 CRITICALs any ENABLED seat (live OR bench) whose winner sl_ticks is below its
# per-instrument floor (instrument_sl_floor view), OR whose sl_ticks/floor is unknown
# (fail-closed). This harness reproduces the EXACT post-psql classification + fail-closed
# logic against synthetic psql payloads (the psql query itself already filters to flagged
# rows server-side, so a row reaching the canary IS a sub-floor/unknown seat). KEEP IN
# SYNC with the Gate 14 block in live-trading-check.sh.
#
# Run: bash scripts/__tests__/live_trading_check_gate14_sl_floor.test.sh
# Exit 0 on pass, 1 on any assertion failure.

set -uo pipefail

PASS=0
FAIL=0

# The classification snippet under test, lifted from the Gate 14 block. Emits two
# lines: a verdict token (CRITICAL|OK) and a detail/summary string.
classify_gate14() {
    local RAW="$1"
    local RC="${2:-0}"
    local verdict detail count subfloor

    if (( RC != 0 )); then
        printf 'CRITICAL\npsql query for sub-floor stop-loss seats failed (rc=%s). Cannot verify per-instrument stop-loss floor — refusing to pass.\n' "$RC"
        return
    fi

    # Require a pipe to count a real row (filters the bare "0" sentinel).
    subfloor=$(echo "$RAW" | grep -v '^$' | grep '|' || true)
    if [[ -z "$subfloor" ]]; then
        printf 'OK\nGate 14 OK: 0 enabled seats below their per-instrument stop-loss floor\n'
        return
    fi

    count=$(echo "$subfloor" | wc -l | tr -d ' ')
    detail=$(echo "$subfloor" | awk -F'|' '{
        printf "ls.id=%s on %s role=%s sl=%s floor=%s; ", $1, $4, $3, $5, $6
    }' | sed 's/; $//')
    printf 'CRITICAL\n%s enabled seat(s) below their per-instrument stop-loss floor (#653): %s\n' "$count" "$detail"
}

assert_eq() {
    local label="$1" expected="$2" actual="$3"
    if [[ "$expected" == "$actual" ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        expected: %s\n        actual:   %s\n' "$label" "$expected" "$actual"; FAIL=$((FAIL + 1))
    fi
}
assert_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" == *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        needle: %s\n        in:     %s\n' "$label" "$needle" "$haystack"; FAIL=$((FAIL + 1))
    fi
}

# ---------------------------------------------------------------------------
# Test 1 — fail-closed: psql error (rc!=0) must be CRITICAL, not silent-pass.
# ---------------------------------------------------------------------------
printf '\nTest 1 — psql error fails closed (CRITICAL)\n'
R=$(classify_gate14 "ERROR: connection refused" 2)
assert_eq "rc!=0 -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "message names refusing-to-pass" "refusing to pass" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 2 — no sub-floor seats (empty result) -> OK, no critical.
# ---------------------------------------------------------------------------
printf '\nTest 2 — zero sub-floor seats -> OK\n'
R=$(classify_gate14 "" 0)
assert_eq "empty -> OK" "OK" "$(echo "$R" | sed -n '1p')"

# ---------------------------------------------------------------------------
# Test 3 — bare "0" sentinel from a stub (no pipe) -> treated as OK.
# ---------------------------------------------------------------------------
printf '\nTest 3 — bare 0 sentinel (no pipe) -> OK\n'
R=$(classify_gate14 "0" 0)
assert_eq "sentinel '0' -> OK" "OK" "$(echo "$R" | sed -n '1p')"

# ---------------------------------------------------------------------------
# Test 4 — one sub-floor bench seat (RTY 5-tick vs floor 10) -> CRITICAL.
# ---------------------------------------------------------------------------
printf '\nTest 4 — one sub-floor seat -> CRITICAL\n'
R=$(classify_gate14 "303|SimRalph-44|bench|RTY.v.0|5|10" 0)
assert_eq "one row -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "count is 1" "1 enabled seat" "$(echo "$R" | sed -n '2p')"
assert_contains "detail shows seat id" "ls.id=303" "$(echo "$R" | sed -n '2p')"
assert_contains "detail shows sl and floor" "sl=5 floor=10" "$(echo "$R" | sed -n '2p')"
assert_contains "detail shows instrument" "on RTY.v.0" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 5 — fail-closed: unknown floor (NULL) is flagged exactly like sub-floor.
# ---------------------------------------------------------------------------
printf '\nTest 5 — unknown floor (NULL) -> CRITICAL\n'
R=$(classify_gate14 "999|SimRalph-9|live|ZZ.v.0|3|NULL" 0)
assert_eq "unknown floor -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "detail shows floor=NULL" "floor=NULL" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 6 — multiple sub-floor seats (live + bench) -> count reflects all rows.
# ---------------------------------------------------------------------------
printf '\nTest 6 — multiple sub-floor seats -> count=3\n'
R=$(classify_gate14 "285|SimRalph-1|bench|YM.v.0|5|8
303|SimRalph-44|bench|RTY.v.0|5|10
190|SimCT-X|live|SI.v.0|4|10" 0)
assert_eq "three rows -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "count is 3" "3 enabled seat" "$(echo "$R" | sed -n '2p')"
assert_contains "shows the live seat too" "ls.id=190" "$(echo "$R" | sed -n '2p')"

echo
echo "----------------------------------------"
printf 'PASS: %d   FAIL: %d\n' "$PASS" "$FAIL"
echo "----------------------------------------"
[[ "$FAIL" -gt 0 ]] && exit 1
exit 0
