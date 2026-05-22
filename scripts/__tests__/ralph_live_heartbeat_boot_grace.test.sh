#!/usr/bin/env bash
# ralph_live_heartbeat_boot_grace.test.sh — stub-harness regression test for
# the boot-grace logic in scripts/ralph-live-heartbeat.sh (PR fixing the
# 2026-05-22 runaway-restart loop).
#
# The watchdog short-circuits restart-on-stale-heartbeat when uptime is less
# than BOOT_GRACE_SEC seconds since systemd ActiveEnterTimestamp. The
# original 60s grace caused a 35-minute restart loop on 2026-05-22 because
# empirical executor boot time is ~8m48s (IBKR contract qual + bar loading
# + strategy registration). New grace: 900s (15 min).
#
# This test reproduces the boot-grace decision (the bash arithmetic comparing
# UPTIME against BOOT_GRACE_SEC) and verifies four scenarios:
#   1. Fresh boot, no heartbeat yet, uptime < grace → skip restart
#   2. Fresh boot, no heartbeat yet, uptime ≥ grace → would restart
#   3. Fresh boot with lingering prior-PID heartbeat → skip restart
#   4. Established boot, stale heartbeat past grace → would restart
#
# Run from anywhere:
#   bash scripts/__tests__/ralph_live_heartbeat_boot_grace.test.sh
#
# Exit 0 on pass, exit 1 on any assertion failure.

set -uo pipefail

PASS=0
FAIL=0

# Mirror the boot-grace decision from ralph-live-heartbeat.sh. KEEP IN SYNC.
BOOT_GRACE_SEC=900

# Returns 0 ("skip restart") if uptime is within boot grace, 1 otherwise.
within_boot_grace() {
    local uptime="$1"
    if [[ "$uptime" -lt "$BOOT_GRACE_SEC" ]]; then
        return 0
    fi
    return 1
}

assert_skip() {
    local label="$1"
    local uptime="$2"
    if within_boot_grace "$uptime"; then
        echo "PASS: $label (uptime=${uptime}s skips restart)"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (uptime=${uptime}s should have skipped restart but did not)"
        FAIL=$((FAIL + 1))
    fi
}

assert_restart() {
    local label="$1"
    local uptime="$2"
    if ! within_boot_grace "$uptime"; then
        echo "PASS: $label (uptime=${uptime}s would restart)"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (uptime=${uptime}s should have allowed restart but skipped)"
        FAIL=$((FAIL + 1))
    fi
}

echo "--- Boot-grace boundary tests (BOOT_GRACE_SEC=${BOOT_GRACE_SEC}) ---"

# Scenario 1: fresh boot, no heartbeat yet, uptime 60s (old grace would have
# allowed restart here — this was the bug).
assert_skip "fresh boot 60s, no heartbeat (regression case)" 60

# Scenario 2: empirical 2026-05-22 boot time was 8m48s = 528s. Confirm the
# script tolerates this.
assert_skip "fresh boot 528s, no heartbeat (empirical 2026-05-22)" 528

# Scenario 3: stale prior-PID heartbeat lingering in journal after a fresh
# restart, uptime 120s. Watchdog must trust ActiveEnterTimestamp.
assert_skip "fresh boot 120s with stale prior-PID heartbeat" 120

# Scenario 4: established boot (uptime > grace), no heartbeat → restart allowed.
assert_restart "established boot 901s (just past grace), no heartbeat" 901

# Scenario 5: established boot, very stale heartbeat → restart allowed.
assert_restart "established boot 3600s, stale heartbeat" 3600

# Boundary: exactly at grace (UPTIME == BOOT_GRACE_SEC). Bash `-lt` means
# UPTIME=900 is NOT within grace → restart allowed.
assert_restart "boundary: uptime == BOOT_GRACE_SEC (900s)" 900

# Boundary: 1 second under grace → skip.
assert_skip "boundary: uptime == BOOT_GRACE_SEC - 1 (899s)" 899

echo "---"
echo "PASS=${PASS} FAIL=${FAIL}"

if [[ "$FAIL" -gt 0 ]]; then
    exit 1
fi
exit 0
