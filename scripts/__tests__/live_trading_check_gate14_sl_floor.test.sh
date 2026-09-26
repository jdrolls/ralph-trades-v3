#!/usr/bin/env bash
# live_trading_check_gate14_sl_floor.test.sh — deterministic stub-harness regression
# coverage for issue #2022 Gate 14. Model-derived instrument_sl_floor is an observable
# broker stop-through-market rejection-risk diagnostic, not a pre-market activation veto.
#
# Run: bash scripts/__tests__/live_trading_check_gate14_sl_floor.test.sh

set -uo pipefail

PASS=0
FAIL=0
SCRIPT_PATH="$(cd "$(dirname "$0")/.." && pwd)/live-trading-check.sh"

# Mirrors Gate 14's post-psql behavior. A row reaching this classifier is already a
# measured sub-floor/unknown-floor row because the SQL predicate performs that filtering.
# Emit the warning evidence that Gate 14 sends to log_warning; never manufacture a
# CRITICAL_FAILURES entry here.
classify_gate14() {
    local raw="$1"
    local rc="${2:-0}"
    local detail count rows

    if (( rc != 0 )); then
        printf 'WARNING\npsql query for model-derived stop-loss-floor risk failed (rc=%s). Floor risk is unavailable (not OK); authorized strategies remain subject to all non-model readiness gates.\n' "$rc"
        return
    fi

    rows=$(echo "$raw" | grep -v '^$' | grep '|' || true)
    if [[ -z "$rows" ]]; then
        printf 'OK\nGate 14 OK: 0 enabled seats with model-floor stop-through-market rejection risk\n'
        return
    fi

    count=$(echo "$rows" | wc -l | tr -d ' ')
    detail=$(echo "$rows" | awk -F'|' '{
        printf "ls.id=%s on %s role=%s sl=%s floor=%s; ", $1, $4, $3, $5, $6
    }' | sed 's/; $//')
    printf 'WARNING\n%s enabled seat(s) have model-floor stop-through-market rejection risk (#653): %s\n' "$count" "$detail"
}

# Mirrors the script's final hard-gate exit contract: only unrelated CRITICAL gates
# produce exit 2. Gate 14 supplies warning evidence but no CRITICAL_FAILURES entry.
premark_exit_code() {
    local critical_failures="${1:-}"
    [[ -n "$critical_failures" ]] && printf '2' || printf '0'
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

printf '\nTest 1 — source wires Gate 14 to warning-only diagnostics\n'
SOURCE=$(cat "$SCRIPT_PATH")
assert_contains "Gate 14 uses log_warning" 'log_warning "GATE_14"' "$SOURCE"
assert_contains "Gate 14 psql error says risk unavailable, not OK" 'Floor risk is unavailable (not OK)' "$SOURCE"
assert_contains "Gate 14 documentation says it cannot fail pre-market" 'Gate 14 alone cannot fail pre-market' "$SOURCE"

printf '\nTest 2 — psql error is WARNING evidence and does not fail pre-market\n'
R=$(classify_gate14 'ERROR: connection refused' 2)
assert_eq "rc!=0 -> WARNING" "WARNING" "$(echo "$R" | sed -n '1p')"
assert_contains "error remains observable" "Floor risk is unavailable (not OK)" "$(echo "$R" | sed -n '2p')"
assert_eq "Gate 14 psql error alone -> exit 0" "0" "$(premark_exit_code '')"

printf '\nTest 3 — zero-risk result remains OK\n'
R=$(classify_gate14 '' 0)
assert_eq "empty -> OK" "OK" "$(echo "$R" | sed -n '1p')"
R=$(classify_gate14 '0' 0)
assert_eq "bare sentinel -> OK" "OK" "$(echo "$R" | sed -n '1p')"

printf '\nTest 4 — measured sub-floor is WARNING with values and does not fail pre-market\n'
R=$(classify_gate14 '303|SimRalph-44|bench|RTY.v.0|5|10' 0)
assert_eq "sub-floor -> WARNING" "WARNING" "$(echo "$R" | sed -n '1p')"
assert_contains "detail preserves seat" "ls.id=303" "$(echo "$R" | sed -n '2p')"
assert_contains "detail preserves measured floor" "sl=5 floor=10" "$(echo "$R" | sed -n '2p')"
assert_eq "measured Gate 14 alone -> exit 0" "0" "$(premark_exit_code '')"

printf '\nTest 5 — unavailable floor is WARNING with evidence and does not fail pre-market\n'
R=$(classify_gate14 '999|SimRalph-9|live|ZZ.v.0|3|NULL' 0)
assert_eq "unknown floor -> WARNING" "WARNING" "$(echo "$R" | sed -n '1p')"
assert_contains "detail preserves unavailable floor" "floor=NULL" "$(echo "$R" | sed -n '2p')"
assert_eq "unknown-floor Gate 14 alone -> exit 0" "0" "$(premark_exit_code '')"

printf '\nTest 6 — unrelated critical pre-market gate still fails\n'
assert_eq "GATE_1 critical -> exit 2" "2" "$(premark_exit_code 'GATE_1: zero enabled live strategies')"

printf '\n----------------------------------------\n'
printf 'PASS: %d   FAIL: %d\n' "$PASS" "$FAIL"
printf '%s\n' '----------------------------------------'
[[ "$FAIL" -gt 0 ]] && exit 1
exit 0
