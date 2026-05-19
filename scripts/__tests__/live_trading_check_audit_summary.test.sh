#!/usr/bin/env bash
# live_trading_check_audit_summary.test.sh — stub-harness regression test for
# issue #302 (PR adding tri-state result + verdict-line summary capture in
# live-trading-check.sh).
#
# This test exercises the exact `AUDIT_SUMMARY` and `AUDIT_RESULT` parsing
# logic from live-trading-check.sh (lines ~988-1003 post-fix) against
# synthetic AUDIT_OUT payloads. We don't run the real audit; we reproduce the
# extraction snippet here and verify it on three fixtures:
#   1. Output ending in === separator with an EXECUTION-LOGIC BUG line earlier
#   2. Output containing AUDIT_VERDICT=PARTIAL (--skip-nt-csv would have set this)
#   3. Empty AUDIT_OUT (fallback path)
#
# Run from anywhere:
#   bash scripts/__tests__/live_trading_check_audit_summary.test.sh
#
# Exit 0 on pass, exit 1 on any assertion failure.

set -uo pipefail

PASS=0
FAIL=0

# The extraction snippet under test. KEEP THIS IN SYNC with live-trading-check.sh
# lines around 988-1003.
extract_audit_summary_and_result() {
    local AUDIT_OUT="$1"
    local AUDIT_RC="${2:-0}"
    local AUDIT_RESULT AUDIT_SUMMARY

    if [[ "$AUDIT_RC" -eq 0 ]]; then
        if echo "$AUDIT_OUT" | grep -q '^AUDIT_VERDICT=PARTIAL'; then
            AUDIT_RESULT="partial"
        else
            AUDIT_RESULT="pass"
        fi
        AUDIT_SUMMARY=$(echo "$AUDIT_OUT" | grep -E 'AUDIT_VERDICT|EXECUTION-LOGIC BUGS|execution.bug|bug\(s\) filed|No actionable issues|Total live trades|FAIL —|PASS —' | tail -1 | head -c 200)
        if [[ -z "$AUDIT_SUMMARY" ]]; then
            AUDIT_SUMMARY=$(echo "$AUDIT_OUT" | grep -v '^[[:space:]]*$' | grep -v '^=*$' | tail -1 | head -c 200)
        fi
    else
        AUDIT_RESULT="fail"
        AUDIT_SUMMARY=""
    fi

    printf '%s\n%s\n' "$AUDIT_RESULT" "$AUDIT_SUMMARY"
}

assert_eq() {
    local label="$1" expected="$2" actual="$3"
    if [[ "$expected" == "$actual" ]]; then
        printf '  PASS  %s\n' "$label"
        PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        expected: %s\n        actual:   %s\n' "$label" "$expected" "$actual"
        FAIL=$((FAIL + 1))
    fi
}

assert_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" == *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"
        PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        needle: %s\n        in:     %s\n' "$label" "$needle" "$haystack"
        FAIL=$((FAIL + 1))
    fi
}

assert_not_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" != *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"
        PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        needle (should be absent): %s\n        in: %s\n' "$label" "$needle" "$haystack"
        FAIL=$((FAIL + 1))
    fi
}

# ----------------------------------------------------------------------------
# Fixture 1: realistic output ending in separator with a real verdict earlier
# (this is the regression case — pre-fix `tail -1` captured the `===` line).
# ----------------------------------------------------------------------------
printf '\nTest 1 — verdict-line capture (regression: pre-fix grabbed === separator)\n'
FIXTURE1=$(cat <<'EOF'
================================================================================
POST-MARKET AUDIT — 2026-05-18  [LOG-BASED (fast)]
================================================================================

SESSION SUMMARY
  Enabled strategies: 25
  Strategies with trades: 18
  Total live trades: 79
  Total live P&L: $1,234.56

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_EXTRA_TRADES] Strategy 96 (orb on NQ.v.0, SimCT-Bulenox-1)

RECOMMENDATIONS
  1. SYSTEM: Investigate Category F bugs in executor code

================================================================================
EOF
)
RESULT1=$(extract_audit_summary_and_result "$FIXTURE1" 0)
T1_RESULT=$(echo "$RESULT1" | sed -n '1p')
T1_SUMMARY=$(echo "$RESULT1" | sed -n '2p')

assert_eq "result is 'pass' (no AUDIT_VERDICT=PARTIAL line)" "pass" "$T1_RESULT"
assert_not_contains "summary does NOT contain '====' separator" "====" "$T1_SUMMARY"
# Last verdict-pattern match wins. For this fixture, that's the
# EXECUTION-LOGIC BUGS header. Verify the summary is meaningful, not blank.
if [[ -n "$T1_SUMMARY" ]] && [[ "$T1_SUMMARY" =~ (EXECUTION-LOGIC|Total live trades|FAIL|PASS|AUDIT_VERDICT|bug) ]]; then
    printf '  PASS  summary contains a meaningful verdict token\n'
    PASS=$((PASS + 1))
else
    printf '  FAIL  summary lacks any verdict token\n        actual: %s\n' "$T1_SUMMARY"
    FAIL=$((FAIL + 1))
fi

# ----------------------------------------------------------------------------
# Fixture 2: output with AUDIT_VERDICT=PARTIAL — must classify as `partial`.
# ----------------------------------------------------------------------------
printf '\nTest 2 — PARTIAL verdict classification (gotcha #11 tri-state)\n'
FIXTURE2=$(cat <<'EOF'
================================================================================
POST-MARKET AUDIT — 2026-05-18  [LOG-BASED (fast)]
================================================================================

AUDIT DEGRADED — BACKTEST SIGNAL-FIDELITY LAYER BLOCKED
  ❌ BLOCKED   G_DATA_QUALITY           7 strategies (28% of enabled)
AUDIT_DATA_DEGRADED=true
AUDIT_VERDICT=PARTIAL
AUDIT_DEGRADED_REASON=G_DATA_QUALITY blocked 7/25 enabled strategies

SESSION SUMMARY
  Total live trades: 79

================================================================================
EOF
)
RESULT2=$(extract_audit_summary_and_result "$FIXTURE2" 0)
T2_RESULT=$(echo "$RESULT2" | sed -n '1p')
T2_SUMMARY=$(echo "$RESULT2" | sed -n '2p')

assert_eq "result is 'partial' when AUDIT_VERDICT=PARTIAL present" "partial" "$T2_RESULT"
assert_not_contains "summary does NOT contain '====' separator" "====" "$T2_SUMMARY"
# Last verdict-pattern match wins. For this fixture, that's the
# "Total live trades" line (appears AFTER AUDIT_VERDICT). The classification
# already captured PARTIAL via the dedicated grep above.
if [[ -n "$T2_SUMMARY" ]]; then
    printf '  PASS  summary is non-empty under PARTIAL\n'
    PASS=$((PASS + 1))
else
    printf '  FAIL  summary is empty under PARTIAL\n'
    FAIL=$((FAIL + 1))
fi

# ----------------------------------------------------------------------------
# Fixture 3: empty AUDIT_OUT — fallback path must produce a non-empty summary
# (or empty if truly nothing — but must not crash).
# ----------------------------------------------------------------------------
printf '\nTest 3 — empty AUDIT_OUT fallback\n'
FIXTURE3=""
RESULT3=$(extract_audit_summary_and_result "$FIXTURE3" 0)
T3_RESULT=$(echo "$RESULT3" | sed -n '1p')
T3_SUMMARY=$(echo "$RESULT3" | sed -n '2p')

assert_eq "result is 'pass' on empty output with rc=0" "pass" "$T3_RESULT"
# T3_SUMMARY may be empty; the JSONL writer falls back to "ok". We just
# assert the function returned cleanly.

# ----------------------------------------------------------------------------
# Fixture 4: output with only the separator (no real content) — fallback path
# must not return the `===` line either.
# ----------------------------------------------------------------------------
printf '\nTest 4 — only separators in fallback path\n'
FIXTURE4=$(cat <<'EOF'
================================================================================

================================================================================

EOF
)
RESULT4=$(extract_audit_summary_and_result "$FIXTURE4" 0)
T4_SUMMARY=$(echo "$RESULT4" | sed -n '2p')
assert_not_contains "fallback skips ====-only lines" "====" "$T4_SUMMARY"

# ----------------------------------------------------------------------------
# Fixture 5: AUDIT_RC != 0 — result must be 'fail'.
# ----------------------------------------------------------------------------
printf '\nTest 5 — non-zero exit code maps to fail\n'
RESULT5=$(extract_audit_summary_and_result "boom" 2)
T5_RESULT=$(echo "$RESULT5" | sed -n '1p')
assert_eq "result is 'fail' on non-zero rc" "fail" "$T5_RESULT"

# ----------------------------------------------------------------------------
# Summary
# ----------------------------------------------------------------------------
echo
echo "----------------------------------------"
printf 'PASS: %d   FAIL: %d\n' "$PASS" "$FAIL"
echo "----------------------------------------"

if [[ "$FAIL" -gt 0 ]]; then
    exit 1
fi
exit 0
