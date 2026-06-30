#!/usr/bin/env bash
# live_trading_check_timer_health.test.sh — stub-harness regression test for
# issue #806: the Section 9b timer-health check in live-trading-check.sh must
# flag an `enabled & inactive` user timer as a distinct CRITICAL (the
# ralph-nt-reconciler.timer was enabled-but-never-started after the dora→ralph-live
# migration, so fills round-tripped into nt_executions but never reconciled).
#
# Unlike the older gate harnesses that COPY a snippet, this test EXTRACTS the real
# classify_timer_health() function from live-trading-check.sh and sources it, so it
# exercises the production logic itself — it cannot silently drift from the script.
# It also drives the full per-timer loop with a stubbed user_systemctl to prove the
# two distinct alert classes (NOT_ENABLED vs ENABLED_INACTIVE) render with the right
# remedy verbs (`enable --now` vs `start`).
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
    local CRITICAL_TIMERS=(
        "ralph-daily-ibkr-backfill.timer"
        "ralph-sunday-ibkr-backfill.timer"
        "ralph-live-eval.timer"
        "ralph-winner-reeval.timer"
        "ralph-nt-reconciler.timer"
        "ralph-fill-parity-check.timer"
    )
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
                TIMER_DEAD_DETAIL="${TIMER_DEAD_DETAIL}  ${T}: enabled but ${T_ACTIVE} (never started — fires nothing)\n"
                TIMER_DEAD_BAD=$((TIMER_DEAD_BAD + 1)) ;;
        esac
    done
    if [[ "$TIMER_NOTENABLED_BAD" -gt 0 ]]; then
        ALERTS="${ALERTS}Critical user-systemd timers not enabled (${TIMER_NOTENABLED_BAD}):\n${TIMER_NOTENABLED_DETAIL}Fix: ssh <executor-host>; systemctl --user enable --now <timer-name>\n"
        ALL_OK=false
    fi
    if [[ "$TIMER_DEAD_BAD" -gt 0 ]]; then
        ALERTS="${ALERTS}CRITICAL: user-systemd timers ENABLED BUT INACTIVE — enabled at boot yet never started, functionally dead (${TIMER_DEAD_BAD}):\n${TIMER_DEAD_DETAIL}Fix: ssh <executor-host>; systemctl --user start <timer-name>\n"
        ALL_OK=false
    fi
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
printf '\n=========================================\n'
printf 'RESULTS: %d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]] && { echo "ALL TESTS PASSED"; exit 0; } || { echo "TESTS FAILED"; exit 1; }
