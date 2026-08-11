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
# Restarts are SCOPED to CME futures trading hours — outside them we alert via
# Telegram but do NOT auto-restart, since the engine may be intentionally
# stopped over the weekend / daily maintenance break and a restart would fight
# the operator.
#
# Window widened to the FULL CME Globex envelope (issue #643 / EPIC #595·P3-C),
# replacing the prior OVERLAP-pilot band (12:00–20:00 UTC, #597). Rationale: a
# strategy cannot promote to a session window the watchdog won't recover, so
# this is the HARD pre-deploy gate for any non-RTH (overnight) seat. The CME
# Globex envelope is the UNION of every session a deployed seat could use —
# GLOBEX ⊇ RTH / OVERLAP / ASIA / LONDON / NY_EXT (see engine session windows)
# — so the watchdog covers whatever session a seat promotes into WITHOUT any
# per-deploy retuning. We chose this superset over a DB-derived "union of the
# currently-deployed seats' sessions" because querying the DB from a 2-min
# watchdog adds a fail-open dependency (DB down → no window → no recovery),
# whereas the CME envelope is computable from `date` alone and permanently
# covers every session.
#
# In-session (auto-restart) iff CME Globex is OPEN, computed in the exchange's
# home timezone (America/Chicago, DST-correct — strictly better than the prior
# EDT-assumed UTC bounds):
#   * Sun:      open from 17:00 CT (Globex weekly open)
#   * Mon–Thu:  open 24h EXCEPT the 16:00–17:00 CT daily maintenance break
#   * Fri:      open until 16:00 CT (Globex weekly close)
#   * Sat:      closed all day
# During the daily maintenance break and the weekend gap CME is not trading, so
# no seat can have a fillable open position — alert-only there is correct.
# Holiday over-cover is harmless and intentionally NOT calendared: on a CME
# holiday the market is closed, so an auto-restart merely reloads an idle
# executor with no open position (same "harmless over-cover" convention the
# prior pre-market band used). The load-bearing non-trading exclusions are the
# weekend gap and the daily maintenance break, both handled above.
#
# Once overnight (non-RTH) seats are live, a stale-heartbeat restart inside the
# overnight session CAN interrupt a live position — an accepted tradeoff: the
# executor reloads open positions on restart, so auto-recovering a wedged
# executor beats leaving it wedged through the session.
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
ENV_FILE="${RALPH_LIVE_HEARTBEAT_ENV_FILE:-$ENGINE_DIR/.env}"

# CrossTrade bridge liveness pager (issue #977).  This is intentionally
# independent of the executor watchdog: it observes the REST bridge and pages
# after two failed reads, but it never restarts NinjaTrader or ralph-live.
CROSSTRADE_API_URL="https://app.crosstrade.io/v1/api/positions"
CROSSTRADE_PROBE_TIMEOUT_SEC=10
CROSSTRADE_STATE_DIR="${RALPH_CROSSTRADE_HEARTBEAT_STATE_DIR:-$ENGINE_DIR/state/ralph-live-heartbeat-crosstrade}"
CROSSTRADE_FAILURE_FILE="$CROSSTRADE_STATE_DIR/consecutive_failures"
CROSSTRADE_ALERTED_FILE="$CROSSTRADE_STATE_DIR/alerted"

# Executor-watchdog pager throttle (issue #1567, surfaced by epic #1309's
# alert_fires ledger).  The CrossTrade pager above has owned per-condition
# dedup since #977 — "a two-minute watchdog cannot repeatedly page an ongoing
# disconnect" — but the executor path below, which pages at CRITICAL, had none.
# On 2026-08-07 a real 8h34m ralph-live crash-loop therefore delivered 233
# identical CRITICAL Telegrams, one per timer tick.
#
# Posture is deliberately fail-OPEN (epic #1309's design note: a dropped alert
# hides a real failure).  We suppress only a REPEAT of a condition already paged
# inside the cooldown; a first occurrence, a condition CHANGE, an undeliverable
# page, an unusable clock, and any state-persistence failure all still page.
PAGER_STATE_DIR="${RALPH_LIVE_HEARTBEAT_PAGER_STATE_DIR:-$ENGINE_DIR/state/ralph-live-heartbeat-pager}"
PAGER_LEDGER="$PAGER_STATE_DIR/last_page_epochs"
PAGE_COOLDOWN_SEC="${RALPH_LIVE_HEARTBEAT_PAGE_COOLDOWN_SEC:-1800}"

# Telegram credentials (best-effort — if absent, run silently)
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
CROSSTRADE_SECRET_KEY=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    CROSSTRADE_SECRET_KEY=$(grep '^CROSSTRADE_SECRET_KEY=' "$ENV_FILE" | cut -d= -f2- || true)
fi

# Returns 0 (page) / 1 (suppress this repeat).  EVERY failure path returns 0:
# an unreadable clock, an uncreatable state dir, a corrupt ledger, or a clock
# that moved backwards must all page rather than silently swallow an alert.
should_page() {
    local key="$1" now last cooldown
    cooldown="$PAGE_COOLDOWN_SEC"
    [[ "$cooldown" =~ ^[0-9]+$ ]] || return 0
    now=$(date +%s 2>/dev/null) || return 0
    [[ "$now" =~ ^[0-9]+$ ]] || return 0
    (umask 077; mkdir -p "$PAGER_STATE_DIR") 2>/dev/null || return 0
    [[ -f "$PAGER_LEDGER" ]] || return 0
    last=$(awk -F'\t' -v k="$key" '$1 == k { v = $2 } END { printf "%d", v + 0 }' \
        "$PAGER_LEDGER" 2>/dev/null) || return 0
    [[ "$last" =~ ^[0-9]+$ ]] || return 0
    # last > now means the clock moved backwards — treat the entry as unusable.
    if [[ "$last" -gt 0 && "$now" -ge "$last" && $((now - last)) -lt "$cooldown" ]]; then
        log "page suppressed: condition '$key' already paged $((now - last))s ago (cooldown ${cooldown}s)"
        return 1
    fi
    return 0
}

# Record a DELIVERED page so its repeats are throttled.  Never called for a page
# that failed to send, so the next watchdog tick retries it — the same rule the
# CrossTrade pager above is already tested for.
record_page() {
    local key="$1" now tmp
    now=$(date +%s 2>/dev/null) || return 0
    [[ "$now" =~ ^[0-9]+$ ]] || return 0
    (umask 077; mkdir -p "$PAGER_STATE_DIR") 2>/dev/null || return 0
    tmp="${PAGER_LEDGER}.$$"
    if (umask 077
        { [[ -f "$PAGER_LEDGER" ]] && awk -F'\t' -v k="$key" '$1 != k' "$PAGER_LEDGER"
          printf '%s\t%s\n' "$key" "$now"; } > "$tmp") 2>/dev/null; then
        mv -f "$tmp" "$PAGER_LEDGER" 2>/dev/null || {
            rm -f "$tmp" 2>/dev/null
            log "page ledger not persisted for '$key' — next occurrence will page again"
        }
    else
        rm -f "$tmp" 2>/dev/null
        log "page ledger not written for '$key' — next occurrence will page again"
    fi
}

# $1 is a stable CONDITION key, not the message: the messages embed varying ages
# ("heartbeat 372s old"), so hashing the text would dedup nothing.  Keying on the
# condition is what makes a state change (restarted -> restart FAILED) page
# immediately while a stuck condition throttles.
send_telegram() {
    local key="$1" msg="$2" rc=0
    if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
        return 0
    fi
    should_page "$key" || return 0
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type ralph_live_heartbeat_alert --subject ralph_live --severity CRITICAL \
        --source scripts/ralph-live-heartbeat.sh --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds \
        > /dev/null 2>&1 || rc=$?
    # Delivery failures stay best-effort for the CALLER (still return 0), but they
    # must not consume the dedup slot — an undelivered page was never seen.
    if [[ "$rc" -eq 0 ]]; then
        record_page "$key"
    else
        log "page delivery failed for '$key' (exit=$rc) — dedup state not consumed, will retry"
    fi
    return 0
}

# The existing watchdog notifications deliberately remain best-effort: their
# callers must not change behavior just because Telegram is unavailable.  The
# CrossTrade pager is different: it owns persistent dedup/recovery state, so
# it needs a delivery result before consuming that state transition.
send_telegram_checked() {
    local msg="$1"

    [[ -n "$TELEGRAM_BOT_TOKEN" && -n "$TELEGRAM_CHAT_ID" ]] || return 1

    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type ralph_crosstrade_bridge_liveness --subject crosstrade_bridge --severity CRITICAL \
        --source scripts/ralph-live-heartbeat.sh --message "$msg" \
        --parse-mode HTML --timeout 30
}

log() {
    if [[ "$VERBOSE" == true ]]; then
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
    fi
}

read_crosstrade_failure_count() {
    local count="0"
    if [[ -f "$CROSSTRADE_FAILURE_FILE" ]]; then
        count=$(<"$CROSSTRADE_FAILURE_FILE")
    fi
    [[ "$count" =~ ^[0-9]+$ ]] || count="0"
    printf '%s\n' "$count"
}

write_crosstrade_state() {
    local path="$1"
    local value="$2"
    local tmp="${path}.$$"

    (umask 077; printf '%s\n' "$value" > "$tmp") && mv -f "$tmp" "$path"
}

escape_telegram_html() {
    sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'
}

check_crosstrade_bridge_liveness() {
    local response status detail failure_count

    # A missing key is a configuration condition, not evidence that the bridge
    # is down. Leave any existing pager state intact and keep heartbeat behavior
    # unchanged; --verbose makes the deterministic skip visible to operators.
    if [[ -z "$CROSSTRADE_SECRET_KEY" ]]; then
        log "CrossTrade bridge liveness skipped — CROSSTRADE_SECRET_KEY missing from $ENV_FILE"
        return 0
    fi

    if ! (umask 077; mkdir -p "$CROSSTRADE_STATE_DIR") 2>/dev/null; then
        log "CrossTrade bridge liveness skipped — cannot create state directory $CROSSTRADE_STATE_DIR"
        return 0
    fi

    # Keep curl's body and HTTP status together so the alert gives the operator
    # the bridge's actual failure detail (for example, NT disconnected / HTTP 408).
    response=$(curl -sS --max-time "$CROSSTRADE_PROBE_TIMEOUT_SEC" \
        -w $'\n%{http_code}' \
        -H "Authorization: Bearer ${CROSSTRADE_SECRET_KEY}" \
        "$CROSSTRADE_API_URL" 2>&1 || true)
    status="${response##*$'\n'}"
    detail="${response%$'\n'*}"
    [[ "$status" =~ ^[0-9]{3}$ ]] || status="000"

    if [[ "$status" =~ ^2[0-9]{2}$ ]]; then
        if [[ -f "$CROSSTRADE_ALERTED_FILE" ]]; then
            if send_telegram_checked "✅ <b>CrossTrade broker bridge recovered</b>%0Apositions probe: HTTP ${status}%0AThe alert-only pager cleared its failure state."; then
                rm -f "$CROSSTRADE_FAILURE_FILE" "$CROSSTRADE_ALERTED_FILE"
            else
                log "CrossTrade bridge recovered but recovery Telegram was not delivered; pager state retained for retry"
            fi
        else
            rm -f "$CROSSTRADE_FAILURE_FILE"
        fi
        log "CrossTrade bridge positions probe: HTTP ${status}"
        return 0
    fi

    detail=$(printf '%s' "$detail" | tr '\r\n' ' ' | cut -c1-300)
    [[ -n "$detail" ]] || detail="no response body"
    detail=$(printf '%s' "$detail" | escape_telegram_html)
    failure_count=$(read_crosstrade_failure_count)
    failure_count=$((failure_count + 1))
    write_crosstrade_state "$CROSSTRADE_FAILURE_FILE" "$failure_count" || {
        log "CrossTrade bridge liveness skipped — cannot persist failure state in $CROSSTRADE_STATE_DIR"
        return 0
    }

    log "CrossTrade bridge positions probe failed: HTTP ${status} (consecutive failures=${failure_count}; detail=${detail})"

    # Ignore one transient failure.  Once the threshold is crossed, persist the
    # alert marker so a two-minute watchdog cannot repeatedly page an ongoing
    # NinjaTrader/CrossTrade disconnect.
    if [[ "$failure_count" -ge 2 && ! -f "$CROSSTRADE_ALERTED_FILE" ]]; then
        if send_telegram_checked "🚨 <b>URGENT: CrossTrade broker bridge unavailable</b>%0Apositions probe: HTTP ${status}%0Adetail: ${detail}%0ANo auto-restart was attempted; this pager is alert-only."; then
            write_crosstrade_state "$CROSSTRADE_ALERTED_FILE" "1" || \
                log "CrossTrade bridge alert delivered but could not persist dedup state in $CROSSTRADE_STATE_DIR"
        else
            log "CrossTrade bridge alert Telegram was not delivered; pager remains eligible to retry"
        fi
    fi
}

# In-market check: full CME Globex trading envelope (issue #643, see header).
# Computed in the exchange's home timezone (America/Chicago) so DST is handled
# correctly. Plain constants in CT — NOT env-overridable, and TZ is hardcoded
# inline below, so production can't silently shift the auto-restart window.
# DOW (America/Chicago): 1=Mon ... 5=Fri 6=Sat 7=Sun.
CME_DAILY_REOPEN_HHMM_CT=1700   # Sun weekly open & Mon–Thu daily reopen (5:00 PM CT)
CME_DAILY_CLOSE_HHMM_CT=1600    # Fri weekly close & Mon–Thu maintenance start (4:00 PM CT)
in_market_session() {
    local dow hhmm hhmm_n
    # Hardcode TZ inline (cannot be silently overridden by the service env).
    dow=$(TZ="America/Chicago" date +%u 2>/dev/null) || return 1
    hhmm=$(TZ="America/Chicago" date +%H%M 2>/dev/null) || return 1
    # Fail-safe: a broken/empty `date` → treat as OUT (alert-only, no auto-
    # restart) — the conservative default, matching prior behavior.
    [[ "$dow" =~ ^[1-7]$ ]] || return 1
    [[ "$hhmm" =~ ^[0-9]{4}$ ]] || return 1
    # Force base-10: a leading-zero hour (e.g. "0830","0930") is invalid octal
    # and would otherwise error under bash arithmetic. 10# parses as decimal.
    hhmm_n=$((10#$hhmm))
    case "$dow" in
        6)  # Saturday — CME closed all day.
            return 1 ;;
        7)  # Sunday — open from the weekly Globex open (17:00 CT).
            [[ "$hhmm_n" -ge "$CME_DAILY_REOPEN_HHMM_CT" ]] && return 0
            return 1 ;;
        5)  # Friday — open until the weekly close (16:00 CT).
            [[ "$hhmm_n" -lt "$CME_DAILY_CLOSE_HHMM_CT" ]] && return 0
            return 1 ;;
        *)  # Mon–Thu — open 24h EXCEPT the 16:00–17:00 CT daily maintenance break.
            if [[ "$hhmm_n" -ge "$CME_DAILY_CLOSE_HHMM_CT" && "$hhmm_n" -lt "$CME_DAILY_REOPEN_HHMM_CT" ]]; then
                return 1
            fi
            return 0 ;;
    esac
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
            send_telegram "inactive-restarted" "⚠️ <b>ralph-live restarted</b>%0Aprior state: ${LIVE_ACTIVE}/${LIVE_FAILED}%0Asource: heartbeat watchdog (issue #203 safety net)"
            exit 0
        else
            send_telegram "inactive-restart-failed" "🚨 <b>ralph-live restart FAILED</b>%0Astate: ${LIVE_ACTIVE}/${LIVE_FAILED}%0Aneeds manual intervention"
            exit 1
        fi
    else
        # Out of session — alert only.  Could be intentional weekend stop.
        send_telegram "inactive-out-of-session" "ℹ️ ralph-live ${LIVE_ACTIVE} outside market hours — not auto-restarting (watchdog out of session)"
        exit 0
    fi
fi

# Issue #977: check the cloud-to-NinjaTrader bridge separately from the local
# executor heartbeat. This function is alert-only and cannot restart either
# process; the existing heartbeat behavior below remains authoritative.
check_crosstrade_bridge_liveness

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
            send_telegram "no-heartbeat-restarted" "⚠️ <b>ralph-live restarted</b>%0Areason: no heartbeat in 10 min%0Asource: heartbeat watchdog (issue #203 safety net)"
        else
            send_telegram "no-heartbeat-restart-failed" "🚨 <b>ralph-live restart FAILED</b>%0Areason: no heartbeat, restart command failed"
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
            send_telegram "stale-heartbeat-restarted" "⚠️ <b>ralph-live restarted</b>%0Areason: heartbeat ${HEARTBEAT_AGE}s old%0Asource: heartbeat watchdog (issue #203 safety net)"
        else
            send_telegram "stale-heartbeat-restart-failed" "🚨 <b>ralph-live restart FAILED</b>%0Areason: stale heartbeat, restart command failed"
        fi
    else
        log "stale heartbeat outside market session — no action"
    fi
fi

exit 0
