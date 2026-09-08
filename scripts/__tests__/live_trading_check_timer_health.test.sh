#!/usr/bin/env bash
# live_trading_check_timer_health.test.sh — stub-harness regression test for
# issue #806: the Section 9b timer-health check in live-trading-check.sh must
# flag an `enabled & inactive` user timer as a distinct CRITICAL (the
# ralph-nt-reconciler.timer was enabled-but-never-started after the dora→ralph-live
# migration, so fills round-tripped into nt_executions but never reconciled).
#
# Unlike the older gate harnesses that COPY a snippet, this test EXTRACTS the real
# classify_timer_health() AND render_timer_health_alerts() functions from
# live-trading-check.sh and sources them, so the verdict logic AND the operator-
# facing alert strings (remedy verbs `enable --now` vs `start`, the "ENABLED BUT
# INACTIVE" label, the "functionally dead (N)" count) are the production strings —
# a wording change in the script breaks these tests instead of drifting uncaught.
# The per-timer loop tally is reproduced in-test (simple integer counting) but the
# string rendering it feeds is the sourced production function.
#
# Run: bash scripts/__tests__/live_trading_check_timer_health.test.sh
# Exit 0 on pass, 1 on any assertion failure.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${SCRIPT_DIR}/../live-trading-check.sh"

PASS=0
FAIL=0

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
assert_not_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" != *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        unexpected: %s\n        in:         %s\n' "$label" "$needle" "$haystack"; FAIL=$((FAIL + 1))
    fi
}

# ---------------------------------------------------------------------------
# Extract + source the REAL classify_timer_health() from live-trading-check.sh.
# This is the Verifier-Fidelity guarantee: we test the production function, not a
# copy. If the function is renamed/removed, the extraction yields nothing and the
# source fails loudly below.
# ---------------------------------------------------------------------------
[[ -f "$TARGET" ]] || { echo "FATAL: cannot find $TARGET"; exit 1; }
FN_SRC="$(awk '/^classify_timer_health\(\) \{/{c=1} c{print} /^\}/{if(c){c=0; exit}}' "$TARGET")"
if [[ -z "$FN_SRC" ]]; then
    echo "FATAL: classify_timer_health() not found in $TARGET — function renamed/removed?"
    exit 1
fi
eval "$FN_SRC"
if ! declare -F classify_timer_health >/dev/null; then
    echo "FATAL: extracted classify_timer_health did not define the function"
    exit 1
fi

RENDER_SRC="$(awk '/^render_timer_health_alerts\(\) \{/{c=1} c{print} /^\}/{if(c){c=0; exit}}' "$TARGET")"
if [[ -z "$RENDER_SRC" ]]; then
    echo "FATAL: render_timer_health_alerts() not found in $TARGET — function renamed/removed?"
    exit 1
fi
eval "$RENDER_SRC"
if ! declare -F render_timer_health_alerts >/dev/null; then
    echo "FATAL: extracted render_timer_health_alerts did not define the function"
    exit 1
fi

TIMERS_SRC="$(awk '/^CRITICAL_TIMERS=\(/{c=1} c{print} c && /^\)/{exit}' "$TARGET")"
if [[ -z "$TIMERS_SRC" ]]; then
    echo "FATAL: CRITICAL_TIMERS list not found in $TARGET"
    exit 1
fi
eval "$TIMERS_SRC"

# ---------------------------------------------------------------------------
# Test 1 — verdict truth table over the real function.
# ---------------------------------------------------------------------------
printf '\nTest 1 — classify_timer_health verdict truth table\n'
assert_eq "enabled + active           -> OK"               "OK"               "$(classify_timer_health enabled active)"
assert_eq "enabled + inactive (#806)  -> ENABLED_INACTIVE" "ENABLED_INACTIVE" "$(classify_timer_health enabled inactive)"
assert_eq "enabled + failed           -> ENABLED_INACTIVE" "ENABLED_INACTIVE" "$(classify_timer_health enabled failed)"
assert_eq "disabled + active          -> NOT_ENABLED"      "NOT_ENABLED"      "$(classify_timer_health disabled active)"
assert_eq "disabled + inactive        -> NOT_ENABLED"      "NOT_ENABLED"      "$(classify_timer_health disabled inactive)"
assert_eq "missing  + inactive        -> NOT_ENABLED"      "NOT_ENABLED"      "$(classify_timer_health missing inactive)"
# Default-arg safety: a blank is-active (command failure) must not read as active.
assert_eq "enabled + ''(default)      -> ENABLED_INACTIVE" "ENABLED_INACTIVE" "$(classify_timer_health enabled '')"

# ---------------------------------------------------------------------------
# Test 2 — end-to-end loop with a stubbed user_systemctl: the enabled-but-dead
# reconciler must produce the distinct ENABLED_INACTIVE alert with `start` remedy,
# and NOT the `enable --now` (not-enabled) alert.
# ---------------------------------------------------------------------------
printf '\nTest 2 — enabled-but-inactive reconciler renders the distinct CRITICAL\n'

# Stub: reconciler is enabled-but-inactive (#806); everything else healthy.
user_systemctl() {
    local verb="$1" unit="$2"
    if [[ "$unit" == "ralph-nt-reconciler.timer" ]]; then
        case "$verb" in
            is-enabled) echo "enabled" ;;
            is-active)  echo "inactive" ;;
        esac
        return 0
    fi
    case "$verb" in
        is-enabled) echo "enabled" ;;
        is-active)  echo "active" ;;
    esac
    return 0
}

run_loop() {
    local TIMER_NOTENABLED_DETAIL="" TIMER_NOTENABLED_BAD=0
    local TIMER_DEAD_DETAIL="" TIMER_DEAD_BAD=0 ALERTS="" ALL_OK=true T
    for T in "${CRITICAL_TIMERS[@]}"; do
        local T_ENABLED T_ACTIVE
        T_ENABLED=$(user_systemctl is-enabled "$T" 2>/dev/null || echo "missing")
        T_ENABLED="${T_ENABLED:-missing}"
        T_ACTIVE=$(user_systemctl is-active "$T" 2>/dev/null || echo "inactive")
        T_ACTIVE="${T_ACTIVE:-inactive}"
        case "$(classify_timer_health "$T_ENABLED" "$T_ACTIVE")" in
            NOT_ENABLED)
                TIMER_NOTENABLED_DETAIL="${TIMER_NOTENABLED_DETAIL}  ${T}: ${T_ENABLED}\n"
                TIMER_NOTENABLED_BAD=$((TIMER_NOTENABLED_BAD + 1)) ;;
            ENABLED_INACTIVE)
                TIMER_DEAD_DETAIL="${TIMER_DEAD_DETAIL}  ${T}: enabled but ${T_ACTIVE} (never started or crashed — fires nothing)\n"
                TIMER_DEAD_BAD=$((TIMER_DEAD_BAD + 1)) ;;
        esac
    done
    # Render via the SOURCED production function — the alert strings under test
    # are the script's own, not a copy.
    local FRAG
    FRAG="$(render_timer_health_alerts "$TIMER_NOTENABLED_BAD" "$TIMER_NOTENABLED_DETAIL" "$TIMER_DEAD_BAD" "$TIMER_DEAD_DETAIL")"
    if [[ -n "$FRAG" ]]; then ALERTS="${ALERTS}${FRAG}"; ALL_OK=false; fi
    printf '%s\n---ALLOK=%s\n' "$ALERTS" "$ALL_OK"
}

OUT="$(run_loop)"
assert_contains   "names the dead reconciler"            "ralph-nt-reconciler.timer: enabled but inactive" "$OUT"
assert_contains   "labels it ENABLED BUT INACTIVE"       "ENABLED BUT INACTIVE"                             "$OUT"
assert_contains   "remedy uses 'systemctl --user start'" "systemctl --user start <timer-name>"              "$OUT"
assert_contains   "count is exactly 1 dead timer"        "functionally dead (1)"                            "$OUT"
assert_not_contains "no false not-enabled alert fired"   "timers not enabled"                               "$OUT"
assert_contains   "ALL_OK flipped false"                 "ALLOK=false"                                       "$OUT"

# ---------------------------------------------------------------------------
# Test 3 — all-healthy host: no alert, ALL_OK stays true.
# ---------------------------------------------------------------------------
printf '\nTest 3 — all timers enabled+active -> no alert\n'
user_systemctl() {
    case "$1" in is-enabled) echo "enabled" ;; is-active) echo "active" ;; esac
    return 0
}
OUT="$(run_loop)"
assert_not_contains "no not-enabled alert"     "timers not enabled"  "$OUT"
assert_not_contains "no enabled-inactive alert" "ENABLED BUT INACTIVE" "$OUT"
assert_contains     "ALL_OK stays true"        "ALLOK=true"          "$OUT"

# ---------------------------------------------------------------------------
# Test 4 — a disabled timer still alerts as NOT_ENABLED (regression: original
# behavior preserved) and routes to the `enable --now` remedy, not `start`.
# ---------------------------------------------------------------------------
printf '\nTest 4 — disabled timer keeps the not-enabled alert (enable --now)\n'
user_systemctl() {
    local verb="$1" unit="$2"
    if [[ "$unit" == "ralph-winner-reeval.timer" ]]; then
        case "$verb" in is-enabled) echo "disabled" ;; is-active) echo "inactive" ;; esac
        return 0
    fi
    case "$verb" in is-enabled) echo "enabled" ;; is-active) echo "active" ;; esac
    return 0
}
OUT="$(run_loop)"
assert_contains     "names the disabled timer"          "ralph-winner-reeval.timer: disabled" "$OUT"
assert_contains     "not-enabled remedy is enable --now" "systemctl --user enable --now"      "$OUT"
assert_not_contains "no spurious enabled-inactive alert" "ENABLED BUT INACTIVE"               "$OUT"

# ---------------------------------------------------------------------------
# Test 5 — direct assertions on the SOURCED render_timer_health_alerts(): pins the
# production remedy verbs + labels so a wording change in the script breaks here.
# ---------------------------------------------------------------------------
printf '\nTest 5 — sourced renderer pins production alert wording\n'
DEAD_OUT="$(render_timer_health_alerts 0 "" 2 "  ralph-nt-reconciler.timer: enabled but inactive\n")"
assert_contains "dead-class label is production string"   "ENABLED BUT INACTIVE"               "$DEAD_OUT"
assert_contains "dead-class remedy verb is 'start'"        "systemctl --user start <timer-name>" "$DEAD_OUT"
assert_contains "dead-class count interpolates"            "functionally dead (2)"               "$DEAD_OUT"
NE_OUT="$(render_timer_health_alerts 1 "  ralph-live-eval.timer: disabled\n" 0 "")"
assert_contains "not-enabled remedy verb is 'enable --now'" "systemctl --user enable --now"      "$NE_OUT"
assert_not_contains "not-enabled frag has no start remedy"  "user start"                          "$NE_OUT"
EMPTY_OUT="$(render_timer_health_alerts 0 "" 0 "")"
assert_eq "all-healthy renders empty fragment"             ""                                    "$EMPTY_OUT"

printf '\nTest 6 — #1676: missing ralph-nt-csv-pull.timer alerts NOT_ENABLED\n'
user_systemctl() {
    local verb="$1" unit="$2"
    if [[ "$unit" == "ralph-nt-csv-pull.timer" ]]; then
        case "$verb" in
            is-enabled) echo "missing" ;;
            is-active)  echo "inactive" ;;
        esac
        return 0
    fi
    case "$verb" in
        is-enabled) echo "enabled" ;;
        is-active)  echo "active" ;;
    esac
    return 0
}
assert_contains     "production list includes the pull timer" "ralph-nt-csv-pull.timer" "${CRITICAL_TIMERS[*]}"
OUT="$(run_loop)"
assert_contains     "names the missing pull timer"          "ralph-nt-csv-pull.timer: missing" "$OUT"
assert_contains     "not-enabled remedy is enable --now"     "systemctl --user enable --now"    "$OUT"
assert_not_contains "no spurious enabled-inactive alert"     "ENABLED BUT INACTIVE"             "$OUT"
assert_contains     "count is exactly 1 not-enabled timer"   "timers not enabled (1)"           "$OUT"
assert_contains     "ALL_OK flipped false"                   "ALLOK=false"                       "$OUT"

printf '\n=========================================\n'
printf 'RESULTS: %d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]] && { echo "ALL TESTS PASSED"; exit 0; } || { echo "TESTS FAILED"; exit 1; }
