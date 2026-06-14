#!/bin/bash
# Ralph Live Heartbeat Watchdog (V4.1.35 / issue #203)
#
# Independent safety-net for the in-process watchdog.  Detects two failure
# modes the in-process watchdog cannot:
#
#   1. Service is `inactive`/`failed` AND systemd's Restart=on-failure has
#      stopped firing (StartLimit exhausted, segfault past TimeoutStopSec,
#      or — pre-V4.1.35 — clean exit 0 from a watchdog-initiated SIGTERM).
#   2. Service is `active` but the executor's heartbeat (logged every 30s
#      to the journal as `executor_heartbeat: ...`) is older than 5 min,
#      meaning the in-process watchdog itself has stalled.
#
# Restarts are SCOPED to market sessions (12:00–20:00 UTC Mon–Fri) — outside
# those hours we alert via Telegram but do NOT auto-restart, since the engine
# may be intentionally stopped over weekends/holidays.
#
# Window start widened 13:30→12:00 UTC for the OVERLAP-window pilot (#597 /
# EPIC #595·P0.5): OVERLAP seats enter from 08:00 ET (= 12:00 UTC under EDT),
# BEFORE RTH's 09:30 ET open, so a pre-open executor failure must be auto-
# recovered, not merely alerted. This widens BOTH recovery paths below — a
# down/failed service AND an active-but-stale heartbeat — into the 08:00–09:30
# ET band. Pre-pilot, no seat trades before RTH, so a restart in that band has
# no open position to disrupt. ONCE OVERLAP seats are live, a stale-heartbeat
# restart during 08:00–09:30 ET CAN interrupt a live OVERLAP position — an
# accepted tradeoff: the executor reloads open positions on restart, so
# auto-recovering a wedged executor beats leaving it wedged through the window.
# (The UTC bounds assume EDT, matching this script's existing convention; under
# EST 12:00 UTC = 07:00 ET, which only over-covers the pre-market hour and is
# harmless. A DST-correct ET gate — and the pre-existing 20:00-UTC end bound
# that drops the final RTH hour under EST — are out of scope for #597.)
#
# Boot grace (BOOT_GRACE_SEC=900, i.e. 15 min) — the executor's cold-start
# sequence runs IBKR contract qualification + bar loading sequentially across
# all active instruments (~5-15s each), then strategy registration, before
# emitting the first `executor_heartbeat`. Empirically measured 2026-05-22:
# 11 active instruments → 8m48s from systemd ActiveEnterTimestamp to first
# heartbeat. The original 60s grace caused a runaway restart loop that day
# (every 2 min, ~35 min of churn, zero fills until 14:05 UTC) — the watchdog
# kept SIGTERM-ing the executor mid-boot, which guaranteed it never emitted
# a heartbeat and triggered another restart. We now wait 15 min after any
# ActiveEnterTimestamp before evaluating heartbeat staleness.
#
# Pairs with: ralph-live-heartbeat.timer (every 2 min)
# Coupled with: engine/ralph-live.service (V4.1.35 watchdog non-zero exit)
#
# Usage:
#   ralph-live-heartbeat.sh              # silent unless action taken
#   ralph-live-heartbeat.sh --verbose    # log every check

set -uo pipefail

VERBOSE=false
[[ "${1:-}" == "--verbose" ]] && VERBOSE=true

# Boot grace: how long to wait after systemd ActiveEnterTimestamp before
# trusting heartbeat-staleness signals. See header for incident context.
BOOT_GRACE_SEC=900

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"

# Telegram credentials (best-effort — if absent, run silently)
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
        return 0
    fi
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        > /dev/null 2>&1 || true
}

log() {
    if [[ "$VERBOSE" == true ]]; then
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
    fi
}

# In-market check: 12:00–20:00 UTC Mon–Fri (widened from 13:30 for #597, see header).
# DOW: 1=Mon ... 5=Fri ... 7=Sun
# Session bounds in UTC (widened start; see header). Plain constants — NOT env-
# overridable, so production can't silently shift the watchdog's auto-restart window.
MARKET_SESSION_START_UTC=1200
MARKET_SESSION_END_UTC=2000
in_market_session() {
    local dow
    dow=$(date -u +%u)
    if [[ "$dow" -gt 5 ]]; then
        return 1
    fi
    local hhmm
    hhmm=$(date -u +%H%M)
    # Bash arithmetic on hhmm: START ≤ hhmm < END (default 1200 ≤ hhmm < 2000).
    if [[ "$hhmm" -ge "$MARKET_SESSION_START_UTC" && "$hhmm" -lt "$MARKET_SESSION_END_UTC" ]]; then
        return 0
    fi
    return 1
}

# Service state
LIVE_ACTIVE=$(systemctl is-active ralph-live 2>/dev/null || echo "inactive")
LIVE_FAILED=$(systemctl is-failed ralph-live 2>/dev/null || echo "no")

log "ralph-live state: active=$LIVE_ACTIVE failed=$LIVE_FAILED"

# Failure mode 1: service is not active.
if [[ "$LIVE_ACTIVE" != "active" ]]; then
    if in_market_session; then
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] ralph-live ${LIVE_ACTIVE}/${LIVE_FAILED} during market session — restarting"
        if systemctl restart ralph-live 2>&1; then
            send_telegram "⚠️ <b>ralph-live restarted</b>%0Aprior state: ${LIVE_ACTIVE}/${LIVE_FAILED}%0Asource: heartbeat watchdog (issue #203 safety net)"
            exit 0
        else
            send_telegram "🚨 <b>ralph-live restart FAILED</b>%0Astate: ${LIVE_ACTIVE}/${LIVE_FAILED}%0Aneeds manual intervention"
            exit 1
        fi
    else
        # Out of session — alert only.  Could be intentional weekend stop.
        send_telegram "ℹ️ ralph-live ${LIVE_ACTIVE} outside market hours — not auto-restarting (watchdog out of session)"
        exit 0
    fi
fi

# Failure mode 2: service is active, but heartbeat is stale.
# `executor_heartbeat: strategies=N loop_age=Ms` is logged every 30s by the
# in-process watchdog.  If the most recent line is older than 5 min, the
# watchdog itself is stalled.
LAST_HEARTBEAT=$(journalctl -u ralph-live --since "10 minutes ago" --no-pager 2>/dev/null \
    | grep -E "executor_heartbeat" \
    | tail -1 \
    | awk '{print $1, $2, $3}')

if [[ -z "$LAST_HEARTBEAT" ]]; then
    # No heartbeat in last 10 min — definitely stale (or freshly started).
    # Check uptime — if service started <BOOT_GRACE_SEC ago, give the cold-start
    # sequence (IBKR contract qual + bar load + strategy registration) time to
    # finish before declaring the heartbeat stalled. See header for the
    # 2026-05-22 runaway-loop incident that motivates this grace window.
    START_TS=$(systemctl show ralph-live --property=ActiveEnterTimestamp --value 2>/dev/null || echo "")
    if [[ -n "$START_TS" ]]; then
        START_EPOCH=$(date -d "$START_TS" +%s 2>/dev/null || echo 0)
        NOW_EPOCH=$(date +%s)
        UPTIME=$((NOW_EPOCH - START_EPOCH))
        if [[ "$UPTIME" -lt "$BOOT_GRACE_SEC" ]]; then
            log "ralph-live within boot grace (${UPTIME}s < ${BOOT_GRACE_SEC}s) — no heartbeat yet is expected, skipping restart"
            exit 0
        fi
    fi
    if in_market_session; then
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] ralph-live active but NO heartbeat in last 10 min — restarting"
        if systemctl restart ralph-live 2>&1; then
            send_telegram "⚠️ <b>ralph-live restarted</b>%0Areason: no heartbeat in 10 min%0Asource: heartbeat watchdog (issue #203 safety net)"
        else
            send_telegram "🚨 <b>ralph-live restart FAILED</b>%0Areason: no heartbeat, restart command failed"
        fi
        exit 0
    else
        log "no recent heartbeat but outside market session — no action"
        exit 0
    fi
fi

# Heartbeat exists — compute age.
HEARTBEAT_EPOCH=$(date -d "$LAST_HEARTBEAT" +%s 2>/dev/null || echo 0)
NOW_EPOCH=$(date +%s)
HEARTBEAT_AGE=$((NOW_EPOCH - HEARTBEAT_EPOCH))

log "last heartbeat: ${LAST_HEARTBEAT} (age=${HEARTBEAT_AGE}s)"

# Boot-grace short-circuit (BEFORE the staleness check): an old heartbeat
# line from a prior PID can linger in `journalctl --since "10 minutes ago"`
# after a fresh restart, which would falsely trigger a stale-heartbeat
# restart during cold-start. If the service has been up less than
# BOOT_GRACE_SEC, trust ActiveEnterTimestamp over any heartbeat we found.
START_TS=$(systemctl show ralph-live --property=ActiveEnterTimestamp --value 2>/dev/null || echo "")
if [[ -n "$START_TS" ]]; then
    START_EPOCH=$(date -d "$START_TS" +%s 2>/dev/null || echo 0)
    NOW_EPOCH=$(date +%s)
    UPTIME=$((NOW_EPOCH - START_EPOCH))
    if [[ "$UPTIME" -lt "$BOOT_GRACE_SEC" ]]; then
        log "ralph-live within boot grace (${UPTIME}s < ${BOOT_GRACE_SEC}s) — ignoring stale heartbeat (age=${HEARTBEAT_AGE}s) from prior PID, skipping restart"
        exit 0
    fi
fi

if [[ "$HEARTBEAT_AGE" -gt 300 ]]; then
    if in_market_session; then
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] ralph-live heartbeat ${HEARTBEAT_AGE}s old (>5min) — restarting"
        if systemctl restart ralph-live 2>&1; then
            send_telegram "⚠️ <b>ralph-live restarted</b>%0Areason: heartbeat ${HEARTBEAT_AGE}s old%0Asource: heartbeat watchdog (issue #203 safety net)"
        else
            send_telegram "🚨 <b>ralph-live restart FAILED</b>%0Areason: stale heartbeat, restart command failed"
        fi
    else
        log "stale heartbeat outside market session — no action"
    fi
fi

exit 0
