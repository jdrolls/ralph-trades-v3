#!/usr/bin/env bash
# live_trading_check_gate13_nonrth.test.sh — stub-harness regression test for
# issue #599 (EPIC #595 P2) Gate 13: non-RTH live-seat canary in
# live-trading-check.sh.
#
# Gate 13 fail-closed-blocks any enabled non-bench (role!='bench') live seat that
# carries a NON-RTH session window UNLESS it has a passing per-session slippage
# record for its exact window. Gate C (#635) is now that record source: the query
# joins `session_slippage_records` via NOT EXISTS, so a CERTIFIED seat is excluded
# at the SQL layer and never reaches this classifier (it appears as an absent row
# -> the "0 rows -> OK" path). This harness reproduces the EXACT post-psql
# classification + tiering + fail-closed logic against synthetic psql payloads (the
# SQL-level NOT EXISTS filtering is verified separately against a real DB). KEEP IN
# SYNC with the Gate 13 block in live-trading-check.sh.
#
# Run: bash scripts/__tests__/live_trading_check_gate13_nonrth.test.sh
# Exit 0 on pass, 1 on any assertion failure.

set -uo pipefail

PASS=0
FAIL=0

# The classification snippet under test, lifted from the Gate 13 block. Emits two
# lines: a verdict token (CRITICAL|OK) and a detail/summary string.
classify_gate13() {
    local RAW="$1"
    local RC="${2:-0}"
    local verdict detail count nonrth

    if (( RC != 0 )); then
        printf 'CRITICAL\npsql query for non-RTH live seats failed (rc=%s). Cannot verify session-deploy state — refusing to pass.\n' "$RC"
        return
    fi

    # Require a pipe to count a real row (filters the bare "0" sentinel).
    nonrth=$(echo "$RAW" | grep -v '^$' | grep '|' || true)
    if [[ -z "$nonrth" ]]; then
        printf 'OK\nGate 13 OK: 0 enabled non-bench live seats running a non-RTH session\n'
        return
    fi

    count=$(echo "$nonrth" | wc -l | tr -d ' ')
    detail=$(echo "$nonrth" | awk -F'|' '{
        printf "ls.id=%s on %s role=%s window=%s-%s; ", $1, $2, $3, $4, $5
    }' | sed 's/; $//')
    printf 'CRITICAL\n%s non-bench live seat(s) run a NON-RTH session: %s\n' "$count" "$detail"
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
R=$(classify_gate13 "ERROR: connection refused" 2)
assert_eq "rc!=0 -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "message names refusing-to-pass" "refusing to pass" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 2 — no non-RTH live seats (empty result) -> OK, no critical.
# ---------------------------------------------------------------------------
printf '\nTest 2 — zero non-RTH live seats -> OK\n'
R=$(classify_gate13 "" 0)
assert_eq "empty -> OK" "OK" "$(echo "$R" | sed -n '1p')"

# ---------------------------------------------------------------------------
# Test 3 — bare "0" sentinel from a stub (no pipe) -> treated as OK.
# ---------------------------------------------------------------------------
printf '\nTest 3 — bare 0 sentinel (no pipe) -> OK\n'
R=$(classify_gate13 "0" 0)
assert_eq "sentinel '0' -> OK" "OK" "$(echo "$R" | sed -n '1p')"

# ---------------------------------------------------------------------------
# Test 4 — one non-RTH live seat (ASIA wrap) -> CRITICAL, count=1, window shown.
# ---------------------------------------------------------------------------
printf '\nTest 4 — one non-RTH live seat -> CRITICAL\n'
R=$(classify_gate13 "243|SimCT-Apex-3|live|19:00:00|04:00:00" 0)
assert_eq "one row -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "count is 1" "1 non-bench" "$(echo "$R" | sed -n '2p')"
assert_contains "detail shows seat id" "ls.id=243" "$(echo "$R" | sed -n '2p')"
assert_contains "detail shows the non-RTH window" "window=19:00:00-04:00:00" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 5 — multiple non-RTH live seats -> count reflects all rows.
# ---------------------------------------------------------------------------
printf '\nTest 5 — multiple non-RTH live seats -> count=2\n'
R=$(classify_gate13 "243|SimCT-Apex-3|live|19:00:00|04:00:00
250|SimCT-Bulenox-1|test|08:00:00|11:30:00" 0)
assert_eq "two rows -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "count is 2" "2 non-bench" "$(echo "$R" | sed -n '2p')"

# ---------------------------------------------------------------------------
# Test 6 — Gate C (#635): a CERTIFIED non-RTH seat is excluded by the query's
# NOT EXISTS join, so it never reaches the classifier — modeled as an absent row.
# An UNcertified non-RTH seat in the same fleet still CRITICALs. (The SQL-level
# filtering itself is verified against a real DB, not in this stub harness.)
# ---------------------------------------------------------------------------
printf '\nTest 6 — certified seat excluded upstream; only the uncertified one flags\n'
# 243 has a passing record -> filtered out by SQL -> only 250 reaches the classifier.
R=$(classify_gate13 "250|SimCT-Bulenox-1|live|08:00:00|11:30:00" 0)
assert_eq "uncertified seat -> CRITICAL" "CRITICAL" "$(echo "$R" | sed -n '1p')"
assert_contains "count is 1 (certified 243 excluded)" "1 non-bench" "$(echo "$R" | sed -n '2p')"
assert_contains "only the uncertified seat shown" "ls.id=250" "$(echo "$R" | sed -n '2p')"

echo
echo "----------------------------------------"
printf 'PASS: %d   FAIL: %d\n' "$PASS" "$FAIL"
echo "----------------------------------------"
[[ "$FAIL" -gt 0 ]] && exit 1
exit 0
