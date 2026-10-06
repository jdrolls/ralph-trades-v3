#!/bin/bash
# Ralph Live Trading System Health Check (V4.1)
# Monitors: IB Gateway, ralph-live executor, CrossTrade API, engine,
#           NinjaTrader data subscriptions, per-strategy signals, IBKR bars
# Auto-fixes common issues, alerts via Telegram if intervention needed.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
ENV_FILE="$ENGINE_DIR/.env"

# ============================================================
# 0. Decommissioned-host gate (issue #809) — defense-in-depth
# ============================================================
# After a host migration (dora → ralph-live/ralph-discovery), the OLD box must
# never restart the executor again. This script's Section 2 runs
# `sudo systemctl restart ralph-live`, so a stray/resurrected cron line on a
# decommissioned host re-creates the 2026-06-29 split-brain (the old dora
# executor flattened ralph-live's real trades as "orphans"). `systemctl disable`
# does NOT block an explicit `restart`, so disabling the unit is not enough.
#
# A per-host sentinel file at the repo root marks the box dead. When present we
# log ONE breadcrumb and no-op (exit 0) BEFORE any service action or Telegram
# send — so nothing here can resurrect the stack. The sentinel is gitignored and
# per-host, so a LIVE host (the Mac reverse-check writer, ralph-live) is never
# gated. Override the path in tests via RALPH_DECOMMISSION_SENTINEL.
DECOMMISSION_SENTINEL="${RALPH_DECOMMISSION_SENTINEL:-$REPO_ROOT/.ralph-decommissioned}"
if [[ -f "$DECOMMISSION_SENTINEL" ]]; then
    printf '[%s] DECOMMISSIONED host — live-trading-check.sh no-op, skipping all checks and service actions (sentinel: %s, issue #809)\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$DECOMMISSION_SENTINEL"
    exit 0
fi

# Load credentials
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
    CROSSTRADE_SECRET_KEY=$(grep '^CROSSTRADE_SECRET_KEY=' "$ENV_FILE" | cut -d= -f2-)
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "ERROR: Telegram credentials not found in $ENV_FILE"
    exit 1
fi

export PGPASSWORD=ralph
DB_ARGS="-h localhost -U ralph -d ralph -t -A"

run_query() {
    psql $DB_ARGS -c "$1" 2>/dev/null | head -1 | tr -d ' '
}

run_query_full() {
    psql $DB_ARGS -c "$1" 2>/dev/null
}

send_telegram() {
    local msg="$1"
    local type="live_trading_alert"
    local severity="WARNING"

    if [[ "$msg" =~ Ralph\ CRITICAL\ —\ (GATE_[[:alnum:]_]+) ]]; then
        type="live_trading_${BASH_REMATCH[1],,}"
        severity="CRITICAL"
    elif [[ "$msg" == *"All Systems OK"* ]]; then
        type="live_trading_report"
        severity="INFO"
    fi

    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$type" --subject "ralph_live" \
        --severity "$severity" --source "scripts/live-trading-check.sh" \
        --message "$msg" --parse-mode HTML --timeout 15 \
        > /dev/null 2>&1
}

# User-level systemctl — works from cron/sudo by targeting administrator's session
ADMIN_UID=1000
user_systemctl() {
    # Try direct first (works when running as administrator)
    systemctl --user "$@" 2>/dev/null && return
    # Fall back to targeting via XDG_RUNTIME_DIR (works from sudo/cron)
    XDG_RUNTIME_DIR="/run/user/${ADMIN_UID}" systemctl --user "$@" 2>/dev/null && return
    # Last resort: use machinectl/loginctl
    sudo -u administrator XDG_RUNTIME_DIR="/run/user/${ADMIN_UID}" systemctl --user "$@" 2>/dev/null
}

ALERTS=""
FIXES=""
ALL_OK=true
# CRITICAL_FAILURES: pre-market / post-market hard-gate failures (issues #202, #204).
# When non-empty, the script exits non-zero so cron wrappers can refuse to enable trading.
# The general ALERTS / ALL_OK path covers existing soft alerts (still Telegram + log) but
# does not change the script's exit code, preserving back-compat for existing callers.
CRITICAL_FAILURES=""
LOG_FILE="$ENGINE_DIR/live-executor.log"

# Persistent operations log (separate from cron's stdout). Used by hard gates so
# CRITICAL events stay searchable even when cron's /tmp/ralph-health.log rotates.
HEALTH_LOG="${RALPH_HEALTH_LOG:-/tmp/ralph-health.log}"

# Audit log helper — appends a row to logs/audit-runs.jsonl. Available since #182.
AUDIT_LOG_HELPER="$SCRIPT_DIR/log_audit_run.sh"

# Phase detection (issues #202, #204):
#   pre_market  — 12:30 UTC weekday invocation (cron: "30 12 * * 1-5")
#   post_market — 22:00 UTC weekday invocation (cron: "0 22 * * 1-5")
#   other       — any other invocation (every-30-min checks, --report, manual)
INVOCATION_HOUR=$(date -u +%H)
INVOCATION_MIN=$(date -u +%M)
INVOCATION_DOW=$(date -u +%u)   # 1=Mon..7=Sun
TODAY_UTC=$(date -u +%F)

INVOCATION_PHASE="other"
if [[ "$INVOCATION_DOW" -ge 1 && "$INVOCATION_DOW" -le 5 ]]; then
    if [[ "$INVOCATION_HOUR" == "12" && "$INVOCATION_MIN" -ge 30 ]]; then
        INVOCATION_PHASE="pre_market"
    elif [[ "$INVOCATION_HOUR" == "22" ]]; then
        INVOCATION_PHASE="post_market"
    fi
fi
# Override via env for simulation tests (test_live_trading_check.sh).
INVOCATION_PHASE="${RALPH_INVOCATION_PHASE_OVERRIDE:-$INVOCATION_PHASE}"

# log_critical: Write a CRITICAL line to HEALTH_LOG, append to CRITICAL_FAILURES,
# send a Telegram alert, and write a row to audit-runs.jsonl marked result=fail.
# Args: <gate_id> <human-readable summary>
log_critical() {
    local gate_id="$1"
    local summary="$2"
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf '[%s] CRITICAL %s — %s\n' "$ts" "$gate_id" "$summary" >> "$HEALTH_LOG" 2>/dev/null || true
    CRITICAL_FAILURES="${CRITICAL_FAILURES}${gate_id}: ${summary}\n"
    ALL_OK=false
    send_telegram "<b>🚨 Ralph CRITICAL — ${gate_id}</b>%0A${summary}" || true
    # Cutover 2026-05-20 (issue #328): live-trading-check.sh is the Mac-side
    # reverse-check writer (per issue #204). Its audit-runs.jsonl rows MUST
    # use the *_reverse_check check_type so the real PostMarketCheck audit
    # dedup (Step -1) does not see them as a real audit run. The canonical
    # writers for check_type=post_market remain post_market_audit_pipeline.sh
    # and any in-skill direct log_audit_run.sh call.
    if [[ -x "$AUDIT_LOG_HELPER" ]] && \
       [[ "$INVOCATION_PHASE" == "pre_market" || "$INVOCATION_PHASE" == "post_market" ]]; then
        "$AUDIT_LOG_HELPER" "${INVOCATION_PHASE}_reverse_check" cron fail "${gate_id}: ${summary}" "" "" "" \
            >/dev/null 2>&1 || true
    fi
}

# log_warning: strong, durable diagnostic that intentionally does NOT append to
# CRITICAL_FAILURES. Used where an observable model risk needs an immediate alert
# but must not refuse activation of an otherwise authorized strategy.
log_warning() {
    local gate_id="$1"
    local summary="$2"
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf '[%s] WARNING %s — %s\n' "$ts" "$gate_id" "$summary" >> "$HEALTH_LOG" 2>/dev/null || true
    ALERTS="${ALERTS}${gate_id} WARNING: ${summary}\n"
    ALL_OK=false
    send_telegram "<b>⚠️ Ralph WARNING — ${gate_id}</b>%0A${summary}" || true
}

# Timestamp for "last 30 min" log filtering
THIRTY_MIN_AGO=$(date -u -d '30 minutes ago' '+%Y-%m-%d %H:%M' 2>/dev/null || date -u -v-30M '+%Y-%m-%d %H:%M' 2>/dev/null || echo "")

# ============================================================
# 1. IB Gateway (market data source)
# ============================================================
IB_PORT_UP=$(ss -tlnp | grep ':4001 ' | grep -v socat | wc -l)
IB_CONTAINER=$(docker ps --filter "name=ib-gateway" --filter "status=running" --format "{{.Status}}" 2>/dev/null)

if [[ -z "$IB_CONTAINER" ]]; then
    ALERTS="${ALERTS}IB Gateway container NOT running\n"
    ALL_OK=false
    docker start ib-gateway 2>/dev/null && FIXES="${FIXES}Started ib-gateway container\n" || true
elif [[ "$IB_PORT_UP" -lt 1 ]]; then
    ALERTS="${ALERTS}IB Gateway port 4001 NOT listening (container up but API down)\n"
    ALL_OK=false
    docker restart ib-gateway 2>/dev/null && FIXES="${FIXES}Restarted ib-gateway (port 4001 was down)\n" || true
fi

IB_RECENT_TOTP=$(docker logs ib-gateway --since 30m 2>&1 | grep -c "TOTP OK clicked" || echo "0")

# ============================================================
# 2. ralph-live executor service
# ============================================================
LIVE_ACTIVE=$(sudo systemctl is-active ralph-live 2>/dev/null || echo "inactive")
LIVE_PID=$(sudo systemctl show ralph-live --property=MainPID --value 2>/dev/null || echo "0")

if [[ "$LIVE_ACTIVE" != "active" ]]; then
    ALERTS="${ALERTS}ralph-live service is ${LIVE_ACTIVE}\n"
    ALL_OK=false
    sudo systemctl restart ralph-live 2>/dev/null && FIXES="${FIXES}Restarted ralph-live service\n" || true
fi

# ============================================================
# 3. IBKR bars loaded per instrument
# ============================================================
BARS_LOADED=0
BARS_DETAIL=""
if [[ -f "$LOG_FILE" ]]; then
    # Get per-instrument bar status from most recent startup (anchored to
    # executor_starting, not tail -N which scrolls out after a few hours of
    # heartbeat logs — caused false "NO bars loaded" alerts on 2026-04-13).
    LAST_START_LINE=$(grep -n "executor_starting" "$LOG_FILE" | tail -1 | cut -d: -f1)
    if [[ -n "$LAST_START_LINE" ]]; then
        BARS_DETAIL=$(tail -n +"$LAST_START_LINE" "$LOG_FILE" | grep "ibkr_bars_loaded" | sed 's/.*instrument=\([^ ]*\) bars=\([0-9]*\)/\1: \2 bars/' | sort -u)
        BARS_LOADED=$(tail -n +"$LAST_START_LINE" "$LOG_FILE" | grep -c "ibkr_bars_loaded" 2>/dev/null || true)
    else
        BARS_LOADED=$(grep -c "ibkr_bars_loaded" "$LOG_FILE" 2>/dev/null || true)
    fi
    BARS_LOADED="${BARS_LOADED//[^0-9]/}"
    BARS_LOADED="${BARS_LOADED:-0}"

    # Get expected instruments from executor startup
    EXPECTED_INSTRUMENTS=$(tail -n +"${LAST_START_LINE:-1}" "$LOG_FILE" | grep "executor_starting" | tail -1 | grep -oP "instruments=\[.*?\]" || echo "")

    if [[ "$BARS_LOADED" -eq 0 && "$LIVE_ACTIVE" == "active" ]]; then
        ALERTS="${ALERTS}Executor running but NO bars loaded — check IB Gateway\n"
        ALL_OK=false
    fi

    # Check for IBKR connection errors in last 30 min.
    # Broadened 2026-04-10 to cover all three observed failure modes:
    #   - ibkr_connection_refused  (gateway process down / port closed)
    #   - ibkr_connection_timeout  (TCP ok but API handshake times out)
    #   - "clientId N already in use" (wedged slot inside gateway — see incident
    #     2026-04-10 where 211 of these went undetected for 22 hours because
    #     only "refused" was checked)
    IBKR_ERR_PATTERN='ibkr_connection_refused|ibkr_connection_timeout|clientId [0-9]+ already in use'
    if [[ -n "$THIRTY_MIN_AGO" ]]; then
        IBKR_CONN_ERRORS=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -cE "$IBKR_ERR_PATTERN" 2>/dev/null || true)
    else
        IBKR_CONN_ERRORS=$(tail -200 "$LOG_FILE" | grep -cE "$IBKR_ERR_PATTERN" 2>/dev/null || true)
    fi
    IBKR_CONN_ERRORS="${IBKR_CONN_ERRORS//[^0-9]/}"
    IBKR_CONN_ERRORS="${IBKR_CONN_ERRORS:-0}"

    if [[ "$IBKR_CONN_ERRORS" -gt 10 ]]; then
        ALERTS="${ALERTS}IBKR connection errors ${IBKR_CONN_ERRORS}x (last 30min) — feed may be stuck, check gateway\n"
        ALL_OK=false
    fi

    # Stuck-reconnect detector: if the most recent ibkr_connected is older than
    # 2 hours AND there's been a recent ibkr_reconnecting, the executor is blind.
    # Skip during the IBKR maintenance window (23:45-00:15 ET) where brief
    # disconnects are expected.
    NOW_ET_HOUR=$(TZ='America/New_York' date +%H)
    NOW_ET_MIN=$(TZ='America/New_York' date +%M)
    IN_MAINT_WINDOW=false
    if [[ "$NOW_ET_HOUR" == "23" && "$NOW_ET_MIN" -ge 45 ]]; then IN_MAINT_WINDOW=true; fi
    if [[ "$NOW_ET_HOUR" == "00" && "$NOW_ET_MIN" -le 15 ]]; then IN_MAINT_WINDOW=true; fi

    if [[ "$IN_MAINT_WINDOW" == false ]]; then
        LAST_CONNECTED_EPOCH=$(grep "ibkr_connected:" "$LOG_FILE" 2>/dev/null | tail -1 | awk '{print $1" "$2}' | xargs -I{} date -u -d "{}" +%s 2>/dev/null || echo 0)
        RECENT_RECONNECTING=$(tail -200 "$LOG_FILE" 2>/dev/null | grep -c "ibkr_reconnecting" || true)
        RECENT_RECONNECTING="${RECENT_RECONNECTING//[^0-9]/}"
        RECENT_RECONNECTING="${RECENT_RECONNECTING:-0}"

        if [[ "${LAST_CONNECTED_EPOCH:-0}" -gt 0 && "$RECENT_RECONNECTING" -gt 0 ]]; then
            NOW_EPOCH=$(date -u +%s)
            AGE_SECONDS=$(( NOW_EPOCH - LAST_CONNECTED_EPOCH ))
            if (( AGE_SECONDS > 7200 )); then
                AGE_HOURS=$(( AGE_SECONDS / 3600 ))
                ALERTS="${ALERTS}IBKR feed STUCK — last connected ${AGE_HOURS}h ago, ${RECENT_RECONNECTING} reconnecting attempts in log. Executor is blind. Fix: docker restart ib-gateway\n"
                ALL_OK=false
            fi
        fi
    fi
else
    ALERTS="${ALERTS}Executor log file missing: ${LOG_FILE}\n"
    ALL_OK=false
fi

# ============================================================
# 4. CrossTrade API connectivity
# ============================================================
CT_STATUS="unknown"
if [[ -n "${CROSSTRADE_SECRET_KEY:-}" ]]; then
    CT_RESPONSE=$(curl -s -o /dev/null -w '%{http_code}' \
        'https://app.crosstrade.io/v1/api/positions' \
        -H "Authorization: Bearer ${CROSSTRADE_SECRET_KEY}" \
        --max-time 10 2>/dev/null || echo "000")
    if [[ "$CT_RESPONSE" == "200" ]]; then
        CT_STATUS="ok"
    else
        CT_STATUS="fail (HTTP ${CT_RESPONSE})"
        ALERTS="${ALERTS}CrossTrade API unreachable (HTTP ${CT_RESPONSE})\n"
        ALL_OK=false
    fi
else
    CT_STATUS="no key"
    ALERTS="${ALERTS}CROSSTRADE_SECRET_KEY not set in .env\n"
    ALL_OK=false
fi

# ============================================================
# 5. NinjaTrader market data rejections (per strategy)
# ============================================================
REJECTION_DETAIL=""
NT_DATA_ALERT=false
if [[ -f "$LOG_FILE" && -n "$THIRTY_MIN_AGO" ]]; then
    # Count "Market data unavailable" rejections per strategy in last 30 min
    RECENT_REJECTIONS=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep "order_rejected.*Market data unavailable" || true)
    if [[ -n "$RECENT_REJECTIONS" ]]; then
        NT_DATA_ALERT=true
        ALL_OK=false
        # Extract per-strategy counts
        REJECTION_DETAIL=$(echo "$RECENT_REJECTIONS" | grep -oP "strategy_id=\d+ error=Market data unavailable for '\K[^']*" | sort | uniq -c | sort -rn | while read cnt instr; do
            echo "  ${instr}: ${cnt} rejections"
        done)
        ALERTS="${ALERTS}NinjaTrader data unavailable — orders rejected:\n${REJECTION_DETAIL}\nFix: Open charts in NinjaTrader for these instruments\n"
    fi
fi

# Also check for high rejection rate (any type) in last 30 min
if [[ -f "$LOG_FILE" && -n "$THIRTY_MIN_AGO" ]]; then
    TOTAL_REJECTIONS_30M=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -c "order_rejected" || echo "0")
    TOTAL_REJECTIONS_30M="${TOTAL_REJECTIONS_30M//[^0-9]/}"
    TOTAL_REJECTIONS_30M="${TOTAL_REJECTIONS_30M:-0}"
    TOTAL_SIGNALS_30M=$(awk -v cutoff="$THIRTY_MIN_AGO" '$0 >= cutoff' "$LOG_FILE" | grep -c "executing_signal" || echo "0")
    TOTAL_SIGNALS_30M="${TOTAL_SIGNALS_30M//[^0-9]/}"
    TOTAL_SIGNALS_30M="${TOTAL_SIGNALS_30M:-0}"
    if [[ "$TOTAL_REJECTIONS_30M" -gt 10 ]]; then
        ALERTS="${ALERTS}High rejection rate: ${TOTAL_REJECTIONS_30M} rejections / ${TOTAL_SIGNALS_30M} signals (last 30min)\n"
        ALL_OK=false
    fi
fi

# ============================================================
# 6. Database — live strategies and positions
# ============================================================
ENABLED_COUNT=$(run_query "SELECT COUNT(*) FROM live_strategies WHERE is_enabled = TRUE")
OPEN_POSITIONS=$(run_query "SELECT COUNT(*) FROM live_positions WHERE closed_at IS NULL")

# Per-strategy status formatted for Telegram
STRATEGY_STATUS=$(psql $DB_ARGS -c "
SELECT '#' || ls.id || ' ' || st.name || ' ' || w.instrument_id
       || ' | ' || sa.name
       || ' | pos=' || COALESCE(ls.current_position, 0)
       || ' | day=$' || ROUND(ls.daily_pnl::numeric, 0)
       || ' | tot=$' || ROUND(ls.total_pnl::numeric, 0)
FROM live_strategies ls
JOIN winners w ON w.id = ls.winner_id
JOIN strategy_types st ON st.id = w.strategy_type_id
JOIN sim_accounts sa ON sa.id = ls.sim_account_id
WHERE ls.is_enabled = true
ORDER BY ls.id;
" 2>/dev/null | grep -v '^$' | head -20)

if [[ "${ENABLED_COUNT:-0}" -eq 0 ]]; then
    ALERTS="${ALERTS}No live strategies enabled!\n"
    ALL_OK=false
fi


# ============================================================
# 6b. Pre-market hard gates (issue #202)
# ============================================================
# These run only on the 12:30 UTC weekday invocation. Each FAIL is a CRITICAL
# event: writes to HEALTH_LOG, sends Telegram, appends result=fail to
# audit-runs.jsonl, and forces a non-zero script exit so a paired wrapper can
# refuse to enable trading until the operator clears it.
if [[ "$INVOCATION_PHASE" == "pre_market" ]]; then

    # ---- Gate 1: enabled live_strategies count > 0 ----
    # FAIL if 0; WARN if dropped >50% since prior session (compared to the last
    # row in audit-runs.jsonl that recorded a strategy count, if any).
    if [[ "${ENABLED_COUNT:-0}" -eq 0 ]]; then
        log_critical "GATE_1" "Zero enabled live_strategies — trading day cannot start with empty deployment"
    else
        # Best-effort prior-session comparison. Look at the last row tagged with a
        # numeric "<N> strategies" pattern in summary. Soft warning only.
        LAST_COUNT=""
        AUDIT_LOG_FILE="${RALPH_AUDIT_LOG:-$HOME/live/ralph-trades-v3/logs/audit-runs.jsonl}"
        if [[ -f "$AUDIT_LOG_FILE" ]] && command -v jq >/dev/null 2>&1; then
            LAST_COUNT=$(tail -200 "$AUDIT_LOG_FILE" 2>/dev/null \
                | jq -r 'select(.summary | test("[0-9]+ strategies")) | .summary' 2>/dev/null \
                | tail -1 | grep -oE '[0-9]+ strategies' | grep -oE '[0-9]+' | head -1)
        fi
        if [[ -n "$LAST_COUNT" ]] && [[ "$LAST_COUNT" -gt 0 ]]; then
            HALF=$((LAST_COUNT / 2))
            if [[ "$ENABLED_COUNT" -lt "$HALF" ]]; then
                ALERTS="${ALERTS}Gate 1 WARN: enabled strategies dropped from ${LAST_COUNT} to ${ENABLED_COUNT} (>50% reduction)\n"
                ALL_OK=false
            fi
        fi
    fi

    # ---- Gate 2: session-window completeness ----
    # V4.1.30: NULL session_start/session_end is not a hard executor blocker.
    # executor.py and session.py coerce NULL to the RTH default (09:30-16:00 ET),
    # so the old CRITICAL message ("session gate will never open") was false.
    # Keep this as an operator warning because instrument-specific sessions may
    # still be more appropriate for CL/GC/ZF/6B, but do not block pre-market.
    NULL_SESSION_COUNT=$(run_query "SELECT COUNT(*) FROM live_strategies WHERE is_enabled = TRUE AND (session_start IS NULL OR session_end IS NULL)")
    NULL_SESSION_COUNT="${NULL_SESSION_COUNT:-0}"
    if [[ "$NULL_SESSION_COUNT" -gt 0 ]]; then
        echo "Gate 2 NOTE: ${NULL_SESSION_COUNT} enabled strategies have NULL session_start/session_end; executor will use default RTH 09:30-16:00 ET"
    fi

    # ---- Gate 3: recent strategy activity (WARN, not FAIL) ----
    # All-NULL/old last_signal_time across enabled strategies is the bulk-redeploy
    # pattern that left Friday 2026-05-08 uncovered. WARN-only because a fresh
    # winner with no signals yet is not by itself a deployment bug.
    STALE_SIGNAL_COUNT=$(run_query "SELECT COUNT(*) FROM live_strategies WHERE is_enabled = TRUE AND (last_signal_time IS NULL OR last_signal_time < NOW() - INTERVAL '7 days')")
    STALE_SIGNAL_COUNT="${STALE_SIGNAL_COUNT:-0}"
    RECENT_ORDER_COUNT=$(run_query "SELECT COUNT(*) FROM live_orders WHERE created_at > NOW() - INTERVAL '7 days'")
    RECENT_ORDER_COUNT="${RECENT_ORDER_COUNT:-0}"
    if [[ "${ENABLED_COUNT:-0}" -gt 0 && "$STALE_SIGNAL_COUNT" -ge "${ENABLED_COUNT}" && "$RECENT_ORDER_COUNT" -eq 0 ]]; then
        ALERTS="${ALERTS}Gate 3 WARN: all ${ENABLED_COUNT} enabled strategies have NULL or >7d-old last_signal_time and no live_orders in 7d — bulk redeploy without warmup is suspicious\n"
        ALL_OK=false
    fi

    # ---- Gate 4: prior-session daily-bar export present ----
    # Look for *_<YYYYMMDD>.parquet in engine/data/daily_bars/ where YYYYMMDD is
    # the previous business day (in compact form, no dashes). FAIL if zero on a
    # market day where the prior session either had non-zero live_orders, or had
    # zero live_orders + a service-restart event in the prior 24h (the silent-
    # zombie pattern from 2026-05-08).
    DAILY_BARS_DIR="$ENGINE_DIR/data/daily_bars"
    PREV_DOW="$(($(date -u -d 'yesterday' +%u 2>/dev/null || date -u -v-1d +%u 2>/dev/null || echo 0)))"
    if [[ "$PREV_DOW" == "0" ]]; then PREV_DOW=7; fi
    case "$PREV_DOW" in
        6) PREV_BIZ_DAY=$(date -u -d '2 days ago' +%Y%m%d 2>/dev/null || date -u -v-2d +%Y%m%d 2>/dev/null) ;;
        7) PREV_BIZ_DAY=$(date -u -d '3 days ago' +%Y%m%d 2>/dev/null || date -u -v-3d +%Y%m%d 2>/dev/null) ;;
        *) PREV_BIZ_DAY=$(date -u -d 'yesterday'  +%Y%m%d 2>/dev/null || date -u -v-1d +%Y%m%d 2>/dev/null) ;;
    esac
    PRIOR_BARS_COUNT=0
    if [[ -d "$DAILY_BARS_DIR" && -n "${PREV_BIZ_DAY:-}" ]]; then
        PRIOR_BARS_COUNT=$(ls -1 "$DAILY_BARS_DIR" 2>/dev/null | grep -c "^${PREV_BIZ_DAY}_" || true)
        PRIOR_BARS_COUNT="${PRIOR_BARS_COUNT//[^0-9]/}"
        PRIOR_BARS_COUNT="${PRIOR_BARS_COUNT:-0}"
    fi
    if [[ "$PRIOR_BARS_COUNT" -eq 0 ]]; then
        # Did prior session have any orders?
        PRIOR_ORDERS=$(run_query "SELECT COUNT(*) FROM live_orders WHERE created_at::date = (CURRENT_DATE - INTERVAL '1 day')::date" 2>/dev/null || echo "0")
        PRIOR_ORDERS="${PRIOR_ORDERS:-0}"
        # Was there a service restart during the prior business day?
        # V4.1.30: do not grep the legacy live-executor.log without a date bound;
        # it has been stale since April and caused every Monday to inherit old
        # executor_starting lines as a fake "recent restart" signature.
        RESTART_RECENT=0
        PREV_BIZ_DAY_ISO="${PREV_BIZ_DAY:0:4}-${PREV_BIZ_DAY:4:2}-${PREV_BIZ_DAY:6:2}"
        if [[ -n "$PREV_BIZ_DAY_ISO" ]] && command -v journalctl >/dev/null 2>&1; then
            RESTART_RECENT=$(journalctl -u ralph-live --since "${PREV_BIZ_DAY_ISO} 00:00:00" --until "${PREV_BIZ_DAY_ISO} 23:59:59" --no-pager 2>/dev/null \
                | grep -cE "executor_starting|ralph_live_executor_starting|Started Ralph|Starting Ralph" || true)
        elif [[ -f "$LOG_FILE" ]]; then
            RESTART_RECENT=$(grep "${PREV_BIZ_DAY_ISO}" "$LOG_FILE" 2>/dev/null | grep -c "executor_starting" || true)
        fi
        RESTART_RECENT="${RESTART_RECENT//[^0-9]/}"
        RESTART_RECENT="${RESTART_RECENT:-0}"
        NEWER_BARS_COUNT=0
        if [[ -d "$DAILY_BARS_DIR" && -n "${PREV_BIZ_DAY:-}" ]]; then
            NEWER_BARS_COUNT=$(ls -1 "$DAILY_BARS_DIR" 2>/dev/null | grep -E '^[0-9]{8}_' | awk -v d="$PREV_BIZ_DAY" 'substr($0,1,8)>d{c++} END{print c+0}')
            NEWER_BARS_COUNT="${NEWER_BARS_COUNT//[^0-9]/}"
            NEWER_BARS_COUNT="${NEWER_BARS_COUNT:-0}"
        fi
        if [[ "$PRIOR_ORDERS" -gt 0 ]]; then
            log_critical "GATE_4" "No daily-bar export from prior session (${PREV_BIZ_DAY}) despite ${PRIOR_ORDERS} live_orders — export pipeline likely broke"
        elif [[ "$RESTART_RECENT" -gt 0 && "$NEWER_BARS_COUNT" -eq 0 ]]; then
            log_critical "GATE_4" "No daily-bar export from prior session (${PREV_BIZ_DAY}); zero prior-day live_orders and prior-day executor restart — silent-zombie signature"
        elif [[ "$RESTART_RECENT" -gt 0 ]]; then
            echo "Gate 4 NOTE: no daily-bar export from ${PREV_BIZ_DAY}, but newer daily-bars exist (${NEWER_BARS_COUNT}); prior silent day already recorded"
        fi
        # If neither orders nor restart, it's a true holiday/weekend — silent OK.
    fi

    # ========== Gate 6: Follower account connectivity ==========
    # Issue #216 — on 2026-05-12, Apex APEX2573690000054 was not signed in on
    # NinjaTrader. Strategy s56 fired at session open, sim filled, but the
    # follower never populated — divergence alert fired at 13:37 UTC. Missed
    # trade. This gate cross-references CT /accounts (currently-connected NT
    # accounts) against prop_farm_accounts JOIN live_strategies for active
    # followers. FAIL with the missing account names so the operator can sign
    # in before 13:30 UTC session open.
    #
    # Pre-conditions: CT API reachable (Gate 4 already validated), jq available,
    # CROSSTRADE_SECRET_KEY present. Any of those missing → NOTE-only, not FAIL.
    # We do not want to block trading because jq is missing on a host.
    if [[ "$CT_STATUS" != "ok" ]]; then
        echo "Gate 6 NOTE: skipping follower-account check — CrossTrade API status=${CT_STATUS}"
    elif ! command -v jq >/dev/null 2>&1; then
        echo "Gate 6 NOTE: skipping follower-account check — jq not installed"
    else
        # Query DB for active followers on enabled strategies.
        # Active lifecycle statuses (prop_farm_accounts.status CHECK constraint):
        #   eval, eval_passed, pa_pending, pa_active, funded
        # Excluded: blown, payout_received, closed.
        ACTIVE_FOLLOWERS=$(run_query_full "
            SELECT DISTINCT pa.account_name
            FROM prop_farm_accounts pa
            JOIN live_strategies ls ON ls.sim_account_id = pa.sim_account_id
            WHERE pa.status IN ('eval','eval_passed','pa_pending','pa_active','funded')
              AND ls.is_enabled = TRUE
              AND pa.account_name IS NOT NULL
              AND pa.account_name <> ''
            ORDER BY pa.account_name;
        " 2>/dev/null | grep -v '^$' || true)

        if [[ -z "$ACTIVE_FOLLOWERS" ]]; then
            echo "Gate 6 NOTE: no active follower accounts on enabled strategies — skipping connectivity check"
        else
            # Fetch currently-connected accounts from CT API.
            CT_ACCOUNTS_RAW=$(curl -s --max-time 10 \
                -H "Authorization: Bearer ${CROSSTRADE_SECRET_KEY}" \
                'https://app.crosstrade.io/v1/api/accounts' 2>/dev/null || echo "")

            # Extract account name list. CT returns {"accounts":[{"name":"X",...}],"success":true}.
            # jq guards against malformed/empty JSON with the `// empty` default.
            CT_CONNECTED_NAMES=$(echo "$CT_ACCOUNTS_RAW" \
                | jq -r '.accounts[]?.name // empty' 2>/dev/null || echo "")

            if [[ -z "$CT_CONNECTED_NAMES" ]]; then
                # CT call returned nothing usable — surface as a soft alert. We do
                # NOT escalate to GATE_6 CRITICAL here because the upstream CT
                # status check would catch a hard outage; this branch is the
                # "transient empty response" case.
                ALERTS="${ALERTS}Gate 6 WARN: CrossTrade /accounts returned empty response — could not verify follower connectivity\n"
                ALL_OK=false
            else
                # Compare. Missing = in ACTIVE_FOLLOWERS but not in CT_CONNECTED_NAMES.
                # `comm -23 <sorted_followers> <sorted_ct>` yields followers absent from CT.
                MISSING_FOLLOWERS=$(comm -23 \
                    <(printf '%s\n' "$ACTIVE_FOLLOWERS" | sort -u) \
                    <(printf '%s\n' "$CT_CONNECTED_NAMES" | sort -u) \
                    | grep -v '^$' || true)

                if [[ -n "$MISSING_FOLLOWERS" ]]; then
                    MISSING_COUNT=$(printf '%s\n' "$MISSING_FOLLOWERS" | wc -l | tr -d ' ')
                    MISSING_LIST=$(printf '%s\n' "$MISSING_FOLLOWERS" | paste -sd ',' -)
                    log_critical "GATE_6" "${MISSING_COUNT} follower accounts not signed in on NT/CT: ${MISSING_LIST}. Sign in before session open."
                fi
            fi
        fi
    fi
    # ========== End Gate 6 ==========

    # ========== Gate 7: Parquet cache freshness (issue #223) ==========
    # On 2026-05-13 the IBKR backfill pipeline had been silent for 25 days. Every
    # post-market audit since ~2026-04-18 ran on stale parquet data — chronic
    # G_DATA_QUALITY_DEGRADED. The post-market signal-comparison gracefully
    # degraded (V4.1.36) so live execution kept running, but the audit was blind.
    #
    # This gate makes that condition a HARD pre-market FAIL so the operator
    # cannot open session with stale historical data. Section 7b (further below)
    # is the always-on staleness ALERT (Telegram, soft). Gate 7 is the
    # pre-market HARD GATE (log_critical → CRITICAL_FAILURES → exit 2,
    # matching the Gate 6 pattern).
    #
    # Threshold: 7 days. Section 7b uses 3 days as a soft warn-threshold; we
    # set the hard-block threshold higher so a normal weekend-skipped backfill
    # (Friday-Sunday gap) does not refuse trading on Monday. 7 days catches the
    # real failure mode (cron silent for a week+) without false-positive on
    # holidays. Mirrors the issue #223 acceptance criterion.
    STALE_PARQUET_NAMES=""
    STALE_PARQUET_COUNT=0
    GATE7_THRESHOLD_DAYS=7
    GATE7_CACHE_DIR="$ENGINE_DIR/data/nt_exports/cache"
    MISSING_PARQUET_NAMES=""
    MISSING_PARQUET_COUNT=0
    if [[ ! -d "$GATE7_CACHE_DIR" ]]; then
        log_critical "GATE_7" \
            "Parquet cache dir missing: $GATE7_CACHE_DIR. Recovery: python3 scripts/ibkr_backfill.py --days 90"
    else
        # PR #229 review HIGH #1: psql failure MUST fail-CLOSED. A monitoring
        # gate that returns "all clear" on its own DB outage is the same
        # anti-pattern that caused #223 (silent backfill failure masked by
        # downstream "expected degraded" handling).
        PSQL_RC=0
        ACTIVE_SYMS_RAW=$(psql $DB_ARGS -c \
            "SELECT UPPER(SPLIT_PART(id, '.', 1)) FROM instruments WHERE active = true" \
            2>&1) || PSQL_RC=$?
        ACTIVE_SYMS=$(echo "$ACTIVE_SYMS_RAW" | grep -v '^$' || true)
        if (( PSQL_RC != 0 )); then
            log_critical "GATE_7" \
                "psql query for active instruments failed (rc=$PSQL_RC). Cannot verify parquet freshness — refusing to pass."
        elif [[ -z "$ACTIVE_SYMS" ]]; then
            log_critical "GATE_7" \
                "Zero active instruments returned from DB — likely query or schema failure. Refusing to pass."
        else
            NOW_EPOCH_GATE7=$(date +%s)
            STALE_EPOCH_GATE7=$((NOW_EPOCH_GATE7 - GATE7_THRESHOLD_DAYS * 86400))
            while IFS= read -r SYM; do
                [[ -z "$SYM" ]] && continue
                # Parquet naming drops ".v.0" suffix (refresh_parquet_cache.py).
                PARQUET_PATH="$GATE7_CACHE_DIR/${SYM}_stitched.parquet"
                if [[ ! -f "$PARQUET_PATH" ]]; then
                    # PR #229 review MEDIUM #3: missing parquet on an active
                    # instrument is WORSE than stale (we never backfilled it
                    # at all). Don't silently skip.
                    MISSING_PARQUET_NAMES="${MISSING_PARQUET_NAMES}${MISSING_PARQUET_NAMES:+,}${SYM}"
                    MISSING_PARQUET_COUNT=$((MISSING_PARQUET_COUNT + 1))
                    continue
                fi
                FILE_MTIME=$(stat -c %Y "$PARQUET_PATH" 2>/dev/null || stat -f %m "$PARQUET_PATH" 2>/dev/null || echo "0")
                FILE_MTIME="${FILE_MTIME:-0}"
                if (( FILE_MTIME < STALE_EPOCH_GATE7 )); then
                    AGE_DAYS_GATE7=$(( (NOW_EPOCH_GATE7 - FILE_MTIME) / 86400 ))
                    STALE_PARQUET_NAMES="${STALE_PARQUET_NAMES}${STALE_PARQUET_NAMES:+,}${SYM}(${AGE_DAYS_GATE7}d)"
                    STALE_PARQUET_COUNT=$((STALE_PARQUET_COUNT + 1))
                fi
            done <<< "$ACTIVE_SYMS"
            TOTAL_BAD=$((STALE_PARQUET_COUNT + MISSING_PARQUET_COUNT))
            if (( TOTAL_BAD > 0 )); then
                GATE7_MSG="${STALE_PARQUET_COUNT} stale (>${GATE7_THRESHOLD_DAYS}d): ${STALE_PARQUET_NAMES:-none}; ${MISSING_PARQUET_COUNT} missing: ${MISSING_PARQUET_NAMES:-none}"
                log_critical "GATE_7" \
                    "${TOTAL_BAD} active-instrument parquet(s) bad — ${GATE7_MSG}. Recovery: python3 scripts/ibkr_backfill.py --days 90"
            else
                echo "Gate 7 OK: 0 active-instrument parquets > ${GATE7_THRESHOLD_DAYS}d stale, 0 missing"
            fi
        fi
    fi
    # ========== End Gate 7 ==========

    # ========== Gate 8: Silent-strategy detection (issues #222, #1429) ==========
    # PROBLEM: A live_strategy can be is_enabled=true but never produce a
    # signal — last_signal_time stays NULL forever. Root cause for issue #222:
    # the IBKR market-data subscription for the strategy's instrument silently
    # failed (or was never attempted) and the executor's signal generator
    # short-circuits every tick on `md_feed.is_ready() == False`. The
    # strategy looks "live" in the dashboard but has been paying its
    # account-rent in silence for 12-15 days (strategy 93 on SimCT-Tradeify-1
    # was the canary; the Tradeify eval paid for 12 days of zero activity).
    #
    # Issue #1429: last_signal_time advances only after a SUCCESSFUL order send
    # (executor.py ~3883), so it misses rejected sends (strategy 756 receipt).
    # Measure GREATEST(last_signal_time, newest live_orders.created_at) instead.
    # cause=no_signal routes to the subscription recovery tree; any non-Filled
    # newest order is cause=order_send_failed and routes to broker/webhook recovery.
    #
    # GATE: every is_enabled=true strategy that's been enabled for >3 days
    # must have signaled within the last 5 days. Anything older is
    # silent-since-deployment and blocks session-open as a HARD CRITICAL.
    #
    # The `ls.created_at < NOW() - INTERVAL '3 days'` clause excludes
    # strategies that were just enabled and haven't had time to signal —
    # those are caught by Gate 3's "redeploy without warmup" WARN.
    #
    # Fail-closed on psql error (same anti-pattern guard as Gate 7): a
    # monitoring gate that returns "all clear" on DB outage is exactly the
    # silent-failure class we're trying to surface.
    GATE8_PSQL_RC=0
    # GREATEST in Postgres ignores NULL arguments, so a strategy with orders but a NULL
    # last_signal_time still resolves to its newest order time; only a row with neither
    # yields NULL → 'NEVER'.
    # The days_since_create alias MUST stay — the stub harness's psql router keys Gate 8
    # on that substring (scripts/test_live_trading_check.sh, *"days_since_create"*).
    # The regexp_replace collapses | and whitespace/newlines in error_message so the
    # -F'|' field split cannot be corrupted by an error string.
    SILENT_STRATEGIES_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id,
                sa.name,
                w.instrument_id,
                w.strategy_type_id,
                COALESCE((EXTRACT(EPOCH FROM (NOW() - eff.last_signal_attempt))::int / 86400)::text, 'NEVER') AS days_silent,
                (EXTRACT(EPOCH FROM (NOW() - ls.created_at))::int / 86400) AS days_since_create,
                ls.role,
                COALESCE(lo.status, 'NONE') AS last_order_status,
                COALESCE(to_char(lo.created_at, 'YYYY-MM-DD'), '-') AS last_order_date,
                COALESCE(regexp_replace(left(lo.error_message, 120), '[|[:space:]]+', ' ', 'g'), '') AS last_order_error
         FROM live_strategies ls
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         JOIN winners w ON w.id = ls.winner_id
         LEFT JOIN LATERAL (
             SELECT o.status, o.created_at, o.error_message
             FROM live_orders o
             WHERE o.live_strategy_id = ls.id
             ORDER BY o.created_at DESC
             LIMIT 1
         ) lo ON TRUE
         CROSS JOIN LATERAL (
             SELECT GREATEST(ls.last_signal_time, lo.created_at) AS last_signal_attempt
         ) eff
         WHERE ls.is_enabled = TRUE
           AND sa.is_active = TRUE
           AND (eff.last_signal_attempt IS NULL
                OR eff.last_signal_attempt < NOW() - INTERVAL '5 days')
           AND ls.created_at < NOW() - INTERVAL '3 days'
         ORDER BY ls.id" 2>&1) || GATE8_PSQL_RC=$?

    if (( GATE8_PSQL_RC != 0 )); then
        log_critical "GATE_8" \
            "psql query for silent strategies failed (rc=$GATE8_PSQL_RC). Cannot verify strategy signal liveness — refusing to pass."
    else
        SILENT_STRATEGIES=$(echo "$SILENT_STRATEGIES_RAW" | grep -v '^$' || true)
        if [[ -n "$SILENT_STRATEGIES" ]]; then
            # Role-tier (issue #446): role='bench' forward-test sims churn by
            # design (no real money) — silence on a low-frequency bench setup is
            # not a regression worth a hard block. Downgrade bench to a soft
            # WARNING so it does not drown a genuine CRITICAL on a real eval or
            # the funded PA. Fail-safe: ONLY an explicit 'bench' role downgrades;
            # 'live', 'test', and any unknown role route to CRITICAL — a
            # money-path gate must err loud (column 7 = ls.role).
            # Cause classification (issue #1429) — the SINGLE point where the
            # branch is decided. Field 11 is appended here and every downstream
            # filter and formatter reads it, so the predicate cannot drift
            # between the partition and the operator-facing line.
            #   cause=no_signal        — no live_orders row at all (NONE/empty),
            #                            or the newest one Filled. The send path
            #                            demonstrably worked, so the silence is
            #                            signal-side → subscription recovery.
            #   cause=order_send_failed — the newest live_orders row is any other
            #                            status (Rejected, Discarded, Failed,
            #                            Sent, Expired, Cancelled, or a future
            #                            literal). The strategy DID signal — the
            #                            dispatch never filled → broker/webhook
            #                            recovery. The raw status is always
            #                            printed so an unrecognized literal is
            #                            visible rather than silently bucketed.
            SILENT_CLASSIFIED=$(echo "$SILENT_STRATEGIES" | awk -F'|' -v OFS='|' '{
                print $0, (($8 == "NONE" || $8 == "" || $8 == "Filled") ? "no_signal" : "order_send_failed")
            }')

            SILENT_LIVE_NOSIG=$(echo "$SILENT_CLASSIFIED" | awk -F'|' '$7 != "bench" && $11 == "no_signal"')
            SILENT_LIVE_SENDFAIL=$(echo "$SILENT_CLASSIFIED" | awk -F'|' '$7 != "bench" && $11 == "order_send_failed"')
            SILENT_BENCH_NOSIG=$(echo "$SILENT_CLASSIFIED" | awk -F'|' '$7 == "bench" && $11 == "no_signal"')
            SILENT_BENCH_SENDFAIL=$(echo "$SILENT_CLASSIFIED" | awk -F'|' '$7 == "bench" && $11 == "order_send_failed"')

            # Render classified rows into the operator detail string.
            #   $1 = classified rows (field 11 = cause)
            #   $2 = "1" to include the role= token (live/non-bench lines only —
            #        the bench WARN line has never carried it)
            gate8_detail() {
                echo "$1" | awk -F'|' -v with_role="$2" '{
                    days = ($5 == "NEVER") ? "NEVER" : $5"d"
                    role_tok = (with_role == "1") ? " role=" $7 : ""
                    suffix = ($8 != "NONE" && $8 != "") ? " last_order=" $8 "@" $9 : ""
                    if ($11 == "order_send_failed" && $10 != "") suffix = suffix " err=\"" $10 "\""
                    printf "id=%s sim=%s %s/%s%s silent=%s cause=%s%s; ", $1, $2, $3, $4, role_tok, days, $11, suffix
                }' | sed 's/; $//'
            }

            if [[ -n "$SILENT_LIVE_NOSIG" ]]; then
                SILENT_LIVE_NOSIG_COUNT=$(echo "$SILENT_LIVE_NOSIG" | wc -l | tr -d ' ')
                SILENT_LIVE_DETAIL=$(gate8_detail "$SILENT_LIVE_NOSIG" 1)
                log_critical "GATE_8" \
                    "${SILENT_LIVE_NOSIG_COUNT} enabled live/non-bench live_strategies have last_signal_time NULL or >5 days old (created >3 days ago) — silent-since-deployment regression: ${SILENT_LIVE_DETAIL}. Recovery: check executor logs for ensure_subscriptions_gap_detected; restart ralph-live; if persistent, disable the rows or replace with a known-firing winner."
            fi

            if [[ -n "$SILENT_LIVE_SENDFAIL" ]]; then
                SILENT_LIVE_SENDFAIL_COUNT=$(echo "$SILENT_LIVE_SENDFAIL" | wc -l | tr -d ' ')
                SILENT_LIVE_DETAIL=$(gate8_detail "$SILENT_LIVE_SENDFAIL" 1)
                log_critical "GATE_8" \
                    "${SILENT_LIVE_SENDFAIL_COUNT} enabled live/non-bench live_strategies have no signal in >5 days (created >3 days ago) — silent-since-deployment regression: ${SILENT_LIVE_DETAIL}. The signal was GENERATED but the order send FAILED (cause=order_send_failed / err=) — this is a broker/webhook fault, NOT a dead market-data subscription. Recovery: check CrossTrade/NT webhook reachability and the executor's order_rejected log lines for this strategy; do NOT disable or replace the strategy on this branch — the live_orders row proves the signal path is alive."
            fi

            if [[ -n "$SILENT_BENCH_NOSIG" ]]; then
                SILENT_BENCH_NOSIG_COUNT=$(echo "$SILENT_BENCH_NOSIG" | wc -l | tr -d ' ')
                SILENT_BENCH_DETAIL=$(gate8_detail "$SILENT_BENCH_NOSIG" 0)
                ALERTS="${ALERTS}Gate 8 WARN: ${SILENT_BENCH_NOSIG_COUNT} enabled bench (forward-test) strategies silent-since-deployment (no real money, churn-by-design): ${SILENT_BENCH_DETAIL}. Recovery: check executor logs for ensure_subscriptions_gap_detected; restart ralph-live; if persistent, disable the rows or replace with a known-firing winner.\n"
                ALL_OK=false
            fi

            if [[ -n "$SILENT_BENCH_SENDFAIL" ]]; then
                SILENT_BENCH_SENDFAIL_COUNT=$(echo "$SILENT_BENCH_SENDFAIL" | wc -l | tr -d ' ')
                SILENT_BENCH_DETAIL=$(gate8_detail "$SILENT_BENCH_SENDFAIL" 0)
                ALERTS="${ALERTS}Gate 8 WARN: ${SILENT_BENCH_SENDFAIL_COUNT} enabled bench (forward-test) strategies silent-since-deployment (no real money, churn-by-design): ${SILENT_BENCH_DETAIL}. The signal was GENERATED but the order send FAILED (cause=order_send_failed / err=) — broker/webhook fault, not a dead subscription; check CrossTrade/NT webhook reachability before touching the strategy.\n"
                ALL_OK=false
            fi
        else
            echo "Gate 8 OK: 0 silent-since-deployment strategies"
        fi
    fi
    # ========== End Gate 8 ==========

    # ========== Gate 9: max_drawdown headroom (issue #235) ==========
    # PROBLEM: On 2026-05-14, the pre-market check passed at 12:30 UTC and again
    # at 13:27 UTC, then at 13:30:21 UTC the executor's position-reconciliation
    # step auto-disabled four strategies (79, 81, 82, 83) via the max_drawdown
    # circuit breaker. All four total_pnl values were already at/past the cliff
    # at pre-market time but no gate looked at it. Effective capacity went from
    # 16 → 7 enabled strategies in one tick.
    #
    # MECHANISM: risk.py disables the strategy in-memory the moment
    # `total_pnl <= -max_drawdown`. The DB column live_strategies.is_enabled
    # stays TRUE until the next executor restart (disable_strategy() only adds
    # to a runtime set; it does not UPDATE the DB). So a cliff strategy looks
    # healthy in dashboard queries — pre-market gate-blind.
    #
    # STORAGE: live_strategies.max_drawdown is stored as a POSITIVE dollar
    # amount (e.g. 2000). Cliff: total_pnl <= -max_drawdown. Headroom in dollars
    # is total_pnl + max_drawdown. The disable-log line prints
    # `max_drawdown=-2000.0` for readability but the column is positive.
    #
    # GATE: refuse session open if any is_enabled=TRUE strategy is at or past
    # the cliff. WARNING within 25% of cliff is surfaced as a soft Telegram
    # alert but does not block trading.
    #
    # TIERING (the trap to avoid — same false-CRITICAL family as #236 Gate 8):
    #   CRITICAL = is_enabled=TRUE AND total_pnl <= -max_drawdown
    #              → exits 2, blocks pre-market
    #   WARNING  = is_enabled=TRUE AND total_pnl > -max_drawdown
    #              AND total_pnl <= -0.75 * max_drawdown
    #              → soft Telegram, allows trading
    # Strategies that are already is_enabled=FALSE are EXCLUDED — re-alerting
    # on them is pure noise (the operator already knows).
    #
    # Fail-closed on psql error (same anti-pattern guard as Gates 7 and 8): a
    # monitoring gate that returns "all clear" on DB outage is exactly the
    # silent-failure class we are trying to surface.
    GATE9_PSQL_RC=0
    GATE9_CLIFF_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id,
                sa.name,
                w.instrument_id,
                w.strategy_type_id,
                ls.total_pnl,
                ls.max_drawdown,
                (ls.total_pnl + ls.max_drawdown) AS headroom,
                CASE
                  WHEN ls.total_pnl <= -ls.max_drawdown THEN 'CRITICAL'
                  WHEN ls.total_pnl <= -0.75 * ls.max_drawdown THEN 'WARNING'
                  ELSE 'ok'
                END AS tier,
                ls.role
         FROM live_strategies ls
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         JOIN winners w ON w.id = ls.winner_id
         WHERE ls.is_enabled = TRUE
           AND ls.total_pnl <= -0.75 * ls.max_drawdown
         ORDER BY headroom" 2>&1) || GATE9_PSQL_RC=$?

    if (( GATE9_PSQL_RC != 0 )); then
        log_critical "GATE_9" \
            "psql query for max_drawdown headroom failed (rc=$GATE9_PSQL_RC). Cannot verify cliff-strategy state — refusing to pass."
    else
        GATE9_ROWS=$(echo "$GATE9_CLIFF_RAW" | grep -v '^$' || true)
        if [[ -z "$GATE9_ROWS" ]]; then
            echo "Gate 9 OK: 0 enabled strategies within 25% of max_drawdown cliff"
        else
            # Split by cliff-tier (col 8) AND role (col 9) — issue #446. A
            # cliff-tier (CRITICAL) row on a role='bench' forward-test sim is
            # churn-by-design (the sim blows, the system auto-disables it, no
            # real money) — downgrade it to a soft WARNING. Only non-bench cliff
            # rows (role='live'/'test'/unknown) stay a hard CRITICAL that blocks
            # session-open. Fail-safe: only an explicit 'bench' role downgrades;
            # a money-path gate must err loud. The WARNING tier (within 25% of
            # cliff) stays soft regardless of role — its existing behavior.
            GATE9_CRITICAL_LIVE_ROWS=$(echo "$GATE9_ROWS"  | awk -F'|' '$8 == "CRITICAL" && $9 != "bench"')
            GATE9_CRITICAL_BENCH_ROWS=$(echo "$GATE9_ROWS" | awk -F'|' '$8 == "CRITICAL" && $9 == "bench"')
            GATE9_WARNING_ROWS=$(echo "$GATE9_ROWS"        | awk -F'|' '$8 == "WARNING"')
            GATE9_CRITICAL_LIVE_COUNT=0
            GATE9_CRITICAL_BENCH_COUNT=0
            GATE9_WARNING_COUNT=0
            [[ -n "$GATE9_CRITICAL_LIVE_ROWS"  ]] && GATE9_CRITICAL_LIVE_COUNT=$(echo "$GATE9_CRITICAL_LIVE_ROWS"  | wc -l | tr -d ' ')
            [[ -n "$GATE9_CRITICAL_BENCH_ROWS" ]] && GATE9_CRITICAL_BENCH_COUNT=$(echo "$GATE9_CRITICAL_BENCH_ROWS" | wc -l | tr -d ' ')
            [[ -n "$GATE9_WARNING_ROWS"        ]] && GATE9_WARNING_COUNT=$(echo "$GATE9_WARNING_ROWS"        | wc -l | tr -d ' ')

            if (( GATE9_CRITICAL_LIVE_COUNT > 0 )); then
                # Format: "id=235 sim=SimCT-Bulenox-1 MCL.v.0/bb_fade role=live pnl=-2045 dd=2000 headroom=-45; ..."
                GATE9_CRITICAL_LIVE_DETAIL=$(echo "$GATE9_CRITICAL_LIVE_ROWS" | awk -F'|' '{
                    printf "id=%s sim=%s %s/%s role=%s pnl=%s dd=%s headroom=%s; ", $1, $2, $3, $4, $9, $5, $6, $7
                }' | sed 's/; $//')
                log_critical "GATE_9" \
                    "${GATE9_CRITICAL_LIVE_COUNT} enabled live/non-bench live_strategies are at or past max_drawdown cliff (will be auto-disabled at next position-reconciliation): ${GATE9_CRITICAL_LIVE_DETAIL}. Recovery: disable manually in dashboard, replace with a known-firing winner, or accept-as-lost and proceed with reduced capacity."
            fi

            if (( GATE9_CRITICAL_BENCH_COUNT > 0 )); then
                # Bench cliff = forward-test sim blowing as designed → soft WARN.
                GATE9_CRITICAL_BENCH_DETAIL=$(echo "$GATE9_CRITICAL_BENCH_ROWS" | awk -F'|' '{
                    printf "id=%s sim=%s %s/%s pnl=%s dd=%s headroom=%s; ", $1, $2, $3, $4, $5, $6, $7
                }' | sed 's/; $//')
                ALERTS="${ALERTS}Gate 9 WARN: ${GATE9_CRITICAL_BENCH_COUNT} enabled bench (forward-test) strategies at/past max_drawdown cliff (blowing as designed, auto-disabled): ${GATE9_CRITICAL_BENCH_DETAIL}\n"
                ALL_OK=false
            fi

            if (( GATE9_WARNING_COUNT > 0 )); then
                # WARNING tier — soft Telegram alert, does NOT block trading.
                GATE9_WARNING_DETAIL=$(echo "$GATE9_WARNING_ROWS" | awk -F'|' '{
                    printf "id=%s sim=%s %s/%s pnl=%s dd=%s headroom=%s; ", $1, $2, $3, $4, $5, $6, $7
                }' | sed 's/; $//')
                ALERTS="${ALERTS}Gate 9 WARN: ${GATE9_WARNING_COUNT} enabled strategies within 25% of max_drawdown cliff: ${GATE9_WARNING_DETAIL}\n"
                ALL_OK=false
            fi

            if (( GATE9_CRITICAL_LIVE_COUNT == 0 && GATE9_CRITICAL_BENCH_COUNT == 0 && GATE9_WARNING_COUNT == 0 )); then
                # Defensive — shouldn't reach here since the WHERE clause filters
                # by the -0.75 threshold, but guard against psql output drift.
                echo "Gate 9 OK: rows returned but no tier matched (output drift?) — investigate"
            fi
        fi
    fi

    # ========== Gate 9b: disabled maxDD breaker on a real seat (issue #565) ==========
    # #565 made NULL/<=0 max_drawdown mean "per-seat breaker disabled" — correct
    # and BY DESIGN for bench seats (and live seats with no prop account, e.g. a
    # SimRalph live seat). But an enabled NON-bench seat that is linked to a
    # prop_farm_accounts row should always carry a maxDD: NULL there means the
    # real-account breaker threshold is missing → the seat trades with the
    # #476/#550 breaker DISARMED. The Gate 9 cliff SQL above silently DROPS such
    # rows (NULL comparisons exclude them), so this dedicated check exists.
    # Tiering: seat with ANY prop_farm_accounts row → CRITICAL (real money, even
    # evals cost real fees); seat with no PFA row at all → soft WARNING (NULL is
    # the designed value, surface for awareness only).
    GATE9B_PSQL_RC=0
    GATE9B_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id,
                sa.name,
                ls.role,
                COALESCE(ls.max_drawdown::text, 'NULL'),
                CASE WHEN EXISTS (
                    SELECT 1 FROM prop_farm_accounts p
                    WHERE p.sim_account_id = ls.sim_account_id
                ) THEN 'has_pfa' ELSE 'no_pfa' END AS pfa_link
         FROM live_strategies ls
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         WHERE ls.is_enabled = TRUE
           AND ls.role <> 'bench'
           AND (ls.max_drawdown IS NULL OR ls.max_drawdown <= 0)
         ORDER BY ls.id" 2>&1) || GATE9B_PSQL_RC=$?

    if (( GATE9B_PSQL_RC != 0 )); then
        log_critical "GATE_9" \
            "psql query for disabled-maxDD real seats failed (rc=$GATE9B_PSQL_RC). Cannot verify breaker coverage — refusing to pass."
    else
        GATE9B_ROWS=$(echo "$GATE9B_RAW" | grep -v '^$' || true)
        GATE9B_REAL_ROWS=$(echo "$GATE9B_ROWS" | awk -F'|' '$5 == "has_pfa"')
        GATE9B_NOPFA_ROWS=$(echo "$GATE9B_ROWS" | awk -F'|' '$5 == "no_pfa"')
        GATE9B_REAL_COUNT=0
        GATE9B_NOPFA_COUNT=0
        [[ -n "$GATE9B_REAL_ROWS"  ]] && GATE9B_REAL_COUNT=$(echo "$GATE9B_REAL_ROWS"  | wc -l | tr -d ' ')
        [[ -n "$GATE9B_NOPFA_ROWS" ]] && GATE9B_NOPFA_COUNT=$(echo "$GATE9B_NOPFA_ROWS" | wc -l | tr -d ' ')

        if (( GATE9B_REAL_COUNT > 0 )); then
            GATE9B_REAL_DETAIL=$(echo "$GATE9B_REAL_ROWS" | awk -F'|' '{
                printf "id=%s sim=%s role=%s maxdd=%s; ", $1, $2, $3, $4
            }' | sed 's/; $//')
            log_critical "GATE_9" \
                "${GATE9B_REAL_COUNT} enabled non-bench seat(s) linked to a prop account have NULL/0 max_drawdown — real-account breaker DISARMED: ${GATE9B_REAL_DETAIL}. Set a firm-derived max_drawdown before trading."
        fi
        if (( GATE9B_NOPFA_COUNT > 0 )); then
            GATE9B_NOPFA_DETAIL=$(echo "$GATE9B_NOPFA_ROWS" | awk -F'|' '{
                printf "id=%s sim=%s role=%s maxdd=%s; ", $1, $2, $3, $4
            }' | sed 's/; $//')
            ALERTS="${ALERTS}Gate 9b WARN: ${GATE9B_NOPFA_COUNT} enabled non-bench seat(s) with NO prop account run with maxDD disabled (by design for paper seats): ${GATE9B_NOPFA_DETAIL}\n"
            ALL_OK=false
        fi
        if (( GATE9B_REAL_COUNT == 0 && GATE9B_NOPFA_COUNT == 0 )); then
            echo "Gate 9b OK: every enabled non-bench prop-linked seat carries a max_drawdown"
        fi
    fi
    # ========== End Gate 9 ==========

    # ========== Gate 10: NT Grid CSV auto-export drift (issue #242) ==========
    # PROBLEM: On 2026-05-13 and 2026-05-14, the post-market audit shipped as
    # PARTIAL because no NT Grid CSV landed in ~/live/ninjatrader/backtests/
    # for the target session. Source code path fix to write to C:\backtests
    # shipped in PR #225 (commit 5f46c84), but the Windows DLL hadn't been
    # recompiled yet — so the running addon was still writing the auto-export
    # to the un-synced %USERPROFILE%\live\ninjatrader\backtests\ folder on
    # the Windows NT host.
    #
    # The PostMarketCheck skill auto-files an audit-degraded issue the next
    # afternoon (e.g. #219, #242), but by then trading has already happened
    # without a second-layer reconciliation. This gate catches the DLL drift
    # ONE SESSION EARLIER, at pre-market time, so the operator can reload the
    # Windows addon before today's trades fire.
    #
    # MECHANISM: at session close (16:05 ET = 20:05 UTC weekdays), the addon
    # writes "NinjaTrader Grid YYYY-MM-DD HH-MM AM/PM.csv" to C:\backtests on
    # the Windows host. Syncthing replicates to ~/live/ninjatrader/backtests/
    # on dora (this host). On a holiday or no-trade day the addon still writes
    # a header-only CSV (per gotcha #80). The complete absence of a CSV dated
    # for the previous business day means the Windows DLL is stale.
    #
    # TIERING:
    #   CRITICAL = no CSV for PREV_BIZ_DAY AND prior session had live_orders
    #              → exits 2, blocks pre-market. Operator must reload the
    #                Windows DLL (see docs/deploy/WINDOWS_DEPLOY_220.md)
    #                before today's session.
    #   WARNING  = no CSV for PREV_BIZ_DAY AND zero live_orders
    #              → soft Telegram, allows trading. Holiday / no-trade day:
    #                addon SHOULD have written a header-only CSV, so absence
    #                still indicates drift but no live orders were missed.
    #   ok       = CSV present for PREV_BIZ_DAY (any export time)
    #
    # PATH: ~/live/ninjatrader/backtests/ on this host (Syncthing-watched).
    NT_BACKTESTS_DIR="$HOME/live/ninjatrader/backtests"

    # Reuse Gate 4's PREV_BIZ_DAY computation. Gate 4 stores it in compact
    # YYYYMMDD form for daily-bar filename matching; Gate 10 needs the
    # hyphenated YYYY-MM-DD form because that is the literal substring in the
    # Grid CSV filenames. Convert here rather than re-compute, so any future
    # holiday-aware refinement applies to both gates.
    GATE10_PREV_BIZ_DAY_ISO="${PREV_BIZ_DAY:0:4}-${PREV_BIZ_DAY:4:2}-${PREV_BIZ_DAY:6:2}"

    if [[ ! -d "$NT_BACKTESTS_DIR" ]]; then
        # Directory missing entirely is itself a CRITICAL: it means Syncthing
        # is not replicating the folder at all, or the folder was renamed.
        log_critical "GATE_10" \
            "NT backtests dir ${NT_BACKTESTS_DIR} does not exist — Syncthing replication broken. Recovery: verify Syncthing peer 'ninjatrader-jdr' is connected and folder 'wagcf-wil4y' (Ninjatrader Backtests) is shared."
    elif [[ -z "${GATE10_PREV_BIZ_DAY_ISO:-}" || "${GATE10_PREV_BIZ_DAY_ISO}" == "--" ]]; then
        # Defensive — Gate 4 always sets PREV_BIZ_DAY when reached, but guard
        # against the case where this gate runs in a phase Gate 4 skipped.
        echo "Gate 10 NOTE: skipping — PREV_BIZ_DAY not computed"
    else
        # Look for any "NinjaTrader Grid YYYY-MM-DD" file for the prior
        # business day. Time-of-day and AM/PM suffix vary (16:05 ET auto-export
        # vs manual exports), so match the date prefix only.
        # Use ls + grep -F (literal) to avoid regex metachar surprises.
        GATE10_CSV_COUNT=$(ls -1 "$NT_BACKTESTS_DIR" 2>/dev/null \
            | grep -F "NinjaTrader Grid ${GATE10_PREV_BIZ_DAY_ISO}" \
            | grep -F ".csv" \
            | wc -l | tr -d ' ')
        GATE10_CSV_COUNT="${GATE10_CSV_COUNT//[^0-9]/}"
        GATE10_CSV_COUNT="${GATE10_CSV_COUNT:-0}"

        if [[ "$GATE10_CSV_COUNT" -gt 0 ]]; then
            echo "Gate 10 OK: NT Grid CSV present for ${GATE10_PREV_BIZ_DAY_ISO} (count=${GATE10_CSV_COUNT})"
        else
            # No CSV for prior business day. Tier based on whether prior
            # session actually traded. Reuse PRIOR_ORDERS if Gate 4 already
            # computed it; otherwise query fresh so Gate 10 is independent.
            if [[ -z "${PRIOR_ORDERS:-}" ]]; then
                GATE10_PRIOR_ORDERS=$(run_query \
                    "SELECT COUNT(*) FROM live_orders WHERE created_at::date = (CURRENT_DATE - INTERVAL '1 day')::date" \
                    2>/dev/null || echo "0")
                GATE10_PRIOR_ORDERS="${GATE10_PRIOR_ORDERS:-0}"
            else
                GATE10_PRIOR_ORDERS="$PRIOR_ORDERS"
            fi
            GATE10_PRIOR_ORDERS="${GATE10_PRIOR_ORDERS//[^0-9]/}"
            GATE10_PRIOR_ORDERS="${GATE10_PRIOR_ORDERS:-0}"

            if [[ "$GATE10_PRIOR_ORDERS" -gt 0 ]]; then
                log_critical "GATE_10" \
                    "No NT Grid CSV for ${GATE10_PREV_BIZ_DAY_ISO} in ${NT_BACKTESTS_DIR} despite ${GATE10_PRIOR_ORDERS} live_orders — Windows DLL likely stale (still writing to %USERPROFILE%\\live\\ninjatrader\\backtests\\). Recovery: follow docs/deploy/WINDOWS_DEPLOY_220.md to recompile RalphFillsExporter and reload the addon on the NT host."
            else
                ALERTS="${ALERTS}Gate 10 WARN: no NT Grid CSV for ${GATE10_PREV_BIZ_DAY_ISO} in ${NT_BACKTESTS_DIR} (zero prior live_orders — holiday/no-trade). Addon SHOULD have written a header-only CSV. Verify NT addon is loaded.\n"
                ALL_OK=false
            fi
        fi
    fi
    # ========== End Gate 10 ==========

    # ========== Gate 11: Orphan Prop Sim Leader Detection (issue #377) ==========
    # PROBLEM: On Sunday 2026-05-25 → Monday 2026-05-26, all 6 active prop
    # accounts (5 evals + 1 funded PA across Apex, Bulenox, Tradeify, Goat) had
    # their sim leaders' strategies disabled. The Monday-midnight bench refresh
    # only repopulated SimRalph-* (forward-test sims), not the SimCT-* prop sim
    # leaders. The dashboard showed "no copytraded accounts" — the operator
    # only noticed by visual inspection. No gate fired. No Telegram alert.
    #
    # GATE: any prop_farm_accounts row with status in
    # (eval, eval_passed, pa_pending, pa_active, funded) MUST have at least one
    # is_enabled=true live_strategies row on its sim_account_id. Otherwise the
    # account is paying rent (or burning eval time) with zero deployed
    # strategies — guaranteed silent day.
    #
    # Distinct from Gate 6 (follower NOT signed in on CT) and Gate 8
    # (strategy enabled but never signals). Gate 11 catches the structural
    # zero-deployment case: the strategy row literally does not exist or is
    # disabled. Mass strategy-disable + missed redeploy is the canary.
    #
    # Fail-closed on psql error (same anti-pattern guard as Gates 7, 8, 9):
    # a monitoring gate that returns "all clear" on DB outage is the silent-
    # failure class we are trying to surface.
    GATE11_PSQL_RC=0
    # The GROUP BY sim_account_id substring is intentional — it lets the test
    # stub harness route this query independently of Gate 6's query.
    GATE11_ORPHANS_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT pa.account_name, pa.status, sa.name AS sim_leader, pa.sim_account_id
         FROM prop_farm_accounts pa
         JOIN sim_accounts sa ON sa.id = pa.sim_account_id
         LEFT JOIN (
           SELECT sim_account_id, COUNT(*) AS enabled_count
           FROM live_strategies
           WHERE is_enabled = true
           GROUP BY sim_account_id
         ) ls ON ls.sim_account_id = pa.sim_account_id
         WHERE pa.status IN ('eval','eval_passed','pa_pending','pa_active','funded')
           AND COALESCE(ls.enabled_count, 0) = 0
         ORDER BY pa.account_name" 2>&1) || GATE11_PSQL_RC=$?

    if (( GATE11_PSQL_RC != 0 )); then
        log_critical "GATE_11" \
            "psql query for orphan prop sim leaders failed (rc=$GATE11_PSQL_RC). Cannot verify prop-account deployment state — refusing to pass."
    else
        # Pipe-delimited rows: account_name|status|sim_leader|sim_account_id.
        # Require at least one pipe delimiter to count as a real orphan row —
        # filters out bare "0" sentinel responses from test stubs and any
        # incidental whitespace lines.
        GATE11_ORPHANS=$(echo "$GATE11_ORPHANS_RAW" | grep -v '^$' | grep '|' || true)
        if [[ -z "$GATE11_ORPHANS" ]]; then
            echo "Gate 11 OK: 0 active prop accounts with zero enabled strategies on their sim leader"
        else
            GATE11_COUNT=$(echo "$GATE11_ORPHANS" | wc -l | tr -d ' ')
            # Format: "APEX2573690000054 (eval) on SimCT-Apex-1; BX-M103090050562 (pa_active) on SimCT-Bulenox-2; ..."
            GATE11_DETAIL=$(echo "$GATE11_ORPHANS" | awk -F'|' '{
                printf "%s (%s) on %s; ", $1, $2, $3
            }' | sed 's/; $//')
            log_critical "GATE_11" \
                "${GATE11_COUNT} active prop accounts have zero enabled strategies on their sim leader: ${GATE11_DETAIL}. Recovery: invoke /FindStrategy or manually deploy via deploy_prop_winners.sql template."
        fi
    fi
    # ========== End Gate 11 ==========

    # ========== Gate 12: Unverified Real-Seat Canary (issue #488) ==========
    # FT-pipeline P5 cutover (PRD §8.3, red-team risk S2). Once the executor
    # enforces the real-seat predicate — a role='live' seat may trade only when
    # execution_status IN ('execution_verified','grandfathered') — any enabled
    # role='live' row whose execution_status is something else (pending /
    # verifying / exec_failed / quarantined / NULL) is a strategy the executor
    # SILENTLY REFUSES to trade. That is a structural silent-day the operator
    # must hear about immediately.
    #
    # Sibling of Gate 11: Gate 11 = "active prop account has NO enabled row";
    # Gate 12 = "row present + enabled but un-tradeable post-cutover". Together
    # they close S2 (an execution_status the executor reads but ops can't see).
    #
    # Fail-closed on psql error (same anti-pattern guard as Gates 7-9, 11): a
    # monitoring gate that returns "all clear" on a DB outage is the exact
    # silent-failure class we are surfacing. The distinctive
    # NOT IN ('execution_verified','grandfathered') substring lets the stub
    # harness route this query independently.
    GATE12_PSQL_RC=0
    GATE12_UNVERIFIED_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id, COALESCE(sa.name,'?') AS sim_leader, ls.execution_status
         FROM live_strategies ls
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         WHERE ls.role = 'live'
           AND ls.is_enabled = true
           AND (ls.execution_status IS NULL
                OR ls.execution_status NOT IN ('execution_verified','grandfathered'))
         ORDER BY ls.id" 2>&1) || GATE12_PSQL_RC=$?

    if (( GATE12_PSQL_RC != 0 )); then
        log_critical "GATE_12" \
            "psql query for unverified real seats failed (rc=$GATE12_PSQL_RC). Cannot verify real-seat execution-verification state — refusing to pass."
    else
        # Pipe-delimited rows: id|sim_leader|execution_status. Require a pipe to
        # count a real row (filters the bare "0" sentinel from test stubs).
        GATE12_UNVERIFIED=$(echo "$GATE12_UNVERIFIED_RAW" | grep -v '^$' | grep '|' || true)
        if [[ -z "$GATE12_UNVERIFIED" ]]; then
            echo "Gate 12 OK: 0 enabled role='live' seats with a non-verified/non-grandfathered execution_status"
        else
            GATE12_COUNT=$(echo "$GATE12_UNVERIFIED" | wc -l | tr -d ' ')
            # Format: "ls.id=243 on SimCT-Apex-3 (execution_status=pending); ..."
            GATE12_DETAIL=$(echo "$GATE12_UNVERIFIED" | awk -F'|' '{
                printf "ls.id=%s on %s (execution_status=%s); ", $1, $2, $3
            }' | sed 's/; $//')
            log_critical "GATE_12" \
                "${GATE12_COUNT} enabled role='live' seats are NOT execution-verified/grandfathered: ${GATE12_DETAIL}. Post-cutover the executor refuses to trade these. Recovery: run scripts/execution_verify.py until each reaches execution_verified, or investigate why a live seat regressed out of grandfathered."
        fi
    fi
    # ========== End Gate 12 ==========

    # ========== Gate 13: Non-RTH live-seat canary (issue #599 — EPIC #595 P2) ==========
    # FT-pipeline P2 deployment safety. A funded (role != 'bench') live seat may run a
    # NON-RTH session only after it clears the FULL deploy-gate set: per-session slippage
    # (Gate C, #635) + per-firm legality (Gate A) + tight-stop (D) + gap (E) + the
    # overnight chain proven through a CME cycle. Gate C (the slippage RECORD producer,
    # scripts/session_slippage_record.py) now exists, but the OTHER legs are deferred
    # (D/E -> #636/#637; the overnight-chain proof is not yet done). Per the hard
    # invariant, a slippage record alone is NECESSARY-BUT-NOT-SUFFICIENT, so the runtime
    # canary stays FAIL-CLOSED: ANY enabled non-bench live seat carrying a non-RTH session
    # window is a HARD CRITICAL until a unified all-gates certification exists. The
    # slippage record IS consumed at the DEPLOY-DECISION layer (refresh_bench held_rth_only
    # + evaluate_nonrth_deploy_gate, which also enforce legality + edge), NOT here — the
    # canary deliberately does not soften on the slippage leg alone (Forge CRITICAL: an
    # illegal-overnight-but-slippage-passing seat must not be allowed by the canary).
    # FOLLOW-UP: once Gates D/E + the #600 cutover land, wire this canary to a single
    # all-gates attestation so a fully-certified non-RTH seat can be allowed here.
    #
    # This gate catches an EXPLICIT non-RTH window written to live_strategies
    # (session_start NOT NULL and != 09:30-16:00): OVERLAP, NY_EXT, LONDON, ASIA,
    # or any partial/odd window. NULL session_start/end is the safe RTH baseline
    # and is NOT flagged — verified safe: the executor resolves NULL -> RTH
    # 09:30/16:00 (executor.py load_strategies default), and promote_live_strategy
    # never writes the session columns, so a GLOBEX 24/5 "no-filter" deploy is not
    # reachable on a live seat via the promotion path. (Do NOT "fix" this query to
    # flag NULLs — that would false-CRITICAL every normal RTH seat.) Bench seats
    # are EXCLUDED by design — forward-test is exactly where a non-RTH window is
    # meant to be sim-deployed first (Gate C sequencing), so a non-RTH bench seat
    # is expected and never blocks.
    #
    # Fail-closed on psql error (same anti-pattern guard as Gates 7-9, 11, 12).
    # The distinctive `session_start IS NOT NULL` substring lets the stub harness
    # route this query independently.
    GATE13_PSQL_RC=0
    GATE13_NONRTH_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id,
                COALESCE(sa.name,'?') AS sim_leader,
                ls.role,
                COALESCE(ls.session_start::text,'NULL') AS sess_start,
                COALESCE(ls.session_end::text,'NULL')   AS sess_end
         FROM live_strategies ls
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         WHERE ls.role <> 'bench'
           AND ls.is_enabled = true
           AND ls.session_start IS NOT NULL
           AND (ls.session_start <> TIME '09:30'
                OR ls.session_end IS DISTINCT FROM TIME '16:00')
         ORDER BY ls.id" 2>&1) || GATE13_PSQL_RC=$?

    if (( GATE13_PSQL_RC != 0 )); then
        log_critical "GATE_13" \
            "psql query for non-RTH live seats failed (rc=$GATE13_PSQL_RC). Cannot verify session-deploy state — refusing to pass."
    else
        # Pipe-delimited rows: id|sim_leader|role|sess_start|sess_end. Require a
        # pipe to count a real row (filters the bare "0" sentinel from test stubs).
        GATE13_NONRTH=$(echo "$GATE13_NONRTH_RAW" | grep -v '^$' | grep '|' || true)
        if [[ -z "$GATE13_NONRTH" ]]; then
            echo "Gate 13 OK: 0 enabled non-bench live seats running a non-RTH session"
        else
            GATE13_COUNT=$(echo "$GATE13_NONRTH" | wc -l | tr -d ' ')
            # Format: "ls.id=243 on SimCT-Apex-3 role=live window=19:00:00-04:00:00; ..."
            GATE13_DETAIL=$(echo "$GATE13_NONRTH" | awk -F'|' '{
                printf "ls.id=%s on %s role=%s window=%s-%s; ", $1, $2, $3, $4, $5
            }' | sed 's/; $//')
            log_critical "GATE_13" \
                "${GATE13_COUNT} enabled non-bench live seat(s) run a NON-RTH session before the full deploy-gate set is satisfied (#599 P2; Gate C slippage record exists but legality/tight-stop/gap + overnight-chain proof are deferred): ${GATE13_DETAIL}. Fail-closed: a non-RTH funded session must clear ALL deploy gates first. Recovery: hold the seat RTH-only (clear session_start/session_end, or set 09:30-16:00). To prepare a window: sim/bench-deploy it and run scripts/session_slippage_record.py to accumulate a passing slippage record (the slippage leg), but the canary stays blocked until the unified all-gates certification lands."
        fi
    fi
    # ========== End Gate 13 ==========

    # ========== Gate 14: Sub-floor stop-loss canary (issue #653 — Component 1) ==========
    # A too-tight stop on a fast instrument (e.g. a 5-tick RTY/YM ORB) + the ~3.5s order
    # round-trip latency means the market can move more than the stop distance adverse
    # between the entry fill and the protective-stop acceptance, so the resolved stop
    # lands on the WRONG side of the market and NinjaTrader rejects it as
    # stop-through-market — leaving the position naked until reconcile (root cause of
    # #574). refresh_bench records fresh #653 floor evidence during enrollment/promotion;
    # this runtime canary emits a strong WARNING for any ENABLED seat (live OR bench) whose
    # winner sl_ticks is below its per-instrument floor (instrument_sl_floor view). The floor
    # is a model-derived broker stop-through-market rejection-risk diagnostic, NOT a refusal
    # to activate an otherwise authorized configured strategy.
    #
    # Unknown sl_ticks/floor and SQL-read failure remain observable WARNING diagnostics (never
    # false OK), with the measured values preserved. Distinct from Gate 13 (session window) —
    # this is the tightness-vs-latency placement signal. It intentionally does not increment
    # CRITICAL_FAILURES, so Gate 14 alone cannot fail pre-market.
    #
    # The distinctive `instrument_sl_floor` substring lets the stub harness route this query.
    GATE14_PSQL_RC=0
    GATE14_SUBFLOOR_RAW=$(psql $DB_ARGS -F'|' -c \
        "SELECT ls.id,
                COALESCE(sa.name,'?') AS sim_leader,
                ls.role,
                w.instrument_id,
                COALESCE((w.parameters->>'sl_ticks'),'NULL') AS sl_ticks,
                COALESCE(f.min_sl_ticks::text,'NULL')        AS min_sl_ticks
         FROM live_strategies ls
         JOIN winners w      ON w.id  = ls.winner_id
         JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
         WHERE ls.is_enabled = true
           AND CASE
                 -- IS DISTINCT FROM (not <>) so a MISSING sl_ticks key (jsonb_typeof
                 -- of SQL NULL is NULL, and NULL <> 'number' is NULL → row would slip
                 -- through, a fail-OPEN) is flagged just like a non-number. The numeric
                 -- cast lives only in the ELSE, reached only for a confirmed number, so
                 -- a bad value can never throw and drop the whole gate.
                 WHEN jsonb_typeof(w.parameters->'sl_ticks') IS DISTINCT FROM 'number' THEN true
                 WHEN f.min_sl_ticks IS NULL THEN true
                 ELSE (w.parameters->>'sl_ticks')::numeric < f.min_sl_ticks
               END
         ORDER BY ls.id" 2>&1) || GATE14_PSQL_RC=$?

    if (( GATE14_PSQL_RC != 0 )); then
        log_warning "GATE_14" \
            "psql query for model-derived stop-loss-floor risk failed (rc=$GATE14_PSQL_RC). Floor risk is unavailable (not OK); authorized strategies remain subject to all non-model readiness gates."
    else
        # Pipe-delimited rows: id|sim_leader|role|instrument|sl_ticks|min_sl_ticks.
        # Require a pipe to count a real row (filters the bare "0" sentinel from stubs).
        GATE14_SUBFLOOR=$(echo "$GATE14_SUBFLOOR_RAW" | grep -v '^$' | grep '|' || true)
        if [[ -z "$GATE14_SUBFLOOR" ]]; then
            echo "Gate 14 OK: 0 enabled seats with model-floor stop-through-market rejection risk"
        else
            GATE14_COUNT=$(echo "$GATE14_SUBFLOOR" | wc -l | tr -d ' ')
            # Format: "ls.id=303 on RTY.v.0 role=bench sl=5 floor=10; ..."
            GATE14_DETAIL=$(echo "$GATE14_SUBFLOOR" | awk -F'|' '{
                printf "ls.id=%s on %s role=%s sl=%s floor=%s; ", $1, $4, $3, $5, $6
            }' | sed 's/; $//')
            log_warning "GATE_14" \
                "${GATE14_COUNT} enabled seat(s) have model-floor stop-through-market rejection risk (#653): ${GATE14_DETAIL}. A sub-floor or unavailable floor risks broker rejection -> naked position (#574). Diagnostic only: authorized strategies remain active; review configured stop/quantity/session and broker rejection visibility."
        fi
    fi
    # ========== End Gate 14 ==========

fi  # end pre-market gates


# ============================================================
# 7. Backtesting engine status
# ============================================================
ENGINE_ACTIVE=$(user_systemctl is-active ralph-engine || echo "inactive")
ENGINE_WORKERS=$(ps aux | grep 'src.coordinator --workers' | grep -v grep | wc -l | tr -d ' ')
MODE_JSON="$ENGINE_DIR/state/mode.json"
ENGINE_INTENTIONAL_DOWN=false
if [[ -f "$MODE_JSON" ]] \
   && grep -q '"auto_robustness"[[:space:]]*:[[:space:]]*false' "$MODE_JSON" \
   && grep -q '"refinement_workers"[[:space:]]*:[[:space:]]*0' "$MODE_JSON"; then
    ENGINE_INTENTIONAL_DOWN=true
fi

if [[ "$ENGINE_ACTIVE" != "active" ]]; then
    # Double-check with process count — systemctl might fail but engine is running
    if [[ "$ENGINE_WORKERS" -gt 0 ]]; then
        ENGINE_ACTIVE="active (via ps)"
    elif [[ "$ENGINE_INTENTIONAL_DOWN" == true ]]; then
        ENGINE_ACTIVE="inactive (intentional)"
    else
        ALERTS="${ALERTS}ralph-engine not running (0 workers)\n"
        ALL_OK=false
        user_systemctl restart ralph-engine && FIXES="${FIXES}Restarted ralph-engine service\n" || true
    fi
fi

# Engine throughput check
RUNS_1H=$(run_query "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 hour'")
RUNS_24H=$(run_query "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '24 hours'")

if [[ "${RUNS_1H:-0}" -lt 10 && "$ENGINE_ACTIVE" == "active" ]]; then
    ALERTS="${ALERTS}Engine throughput low: only ${RUNS_1H} runs in last hour\n"
    ALL_OK=false
fi

# ============================================================
# 7b. Historical data freshness (V4.1.9 / updated #129, #174)
# ============================================================
# Check parquet files for active instruments only. Inactive instruments
# (active=false in DB) are excluded — their stale cache is expected and
# intentional (e.g. no IBKR subscription, or deliberately disabled).
# Threshold: 2 days (issue #349). The daily Mon-Fri IBKR backfill at
# 22:30 UTC + a pre-market check at 12:30 UTC = ~14h since last refresh
# on a normal weekday, so 2 days catches a SINGLE missed daily run while
# still giving a holiday/weekend gap (e.g. Thu-Mon = 4 days) explicit
# headroom — those days are caught by the Gate 7 hard pre-market gate
# above (7d hard cap). Previous 3d threshold (pre-#349) tolerated three
# consecutive silent days before any human-visible signal; tightening
# to 2d means a single dropped daily run shows up the next morning.
STALE_DATA_DETAIL=""
STALE_DATA_COUNT=0
DATA_CACHE_DIR="$ENGINE_DIR/data/nt_exports/cache"

# Build set of inactive instrument base symbols from DB (fail-open: empty = check all).
# DB IDs may include a version suffix (e.g. "SIL.v.0") — extract base symbol before the first dot.
INACTIVE_SYMS=""
INACTIVE_SYMS=$(psql $DB_ARGS -c \
    "SELECT UPPER(SPLIT_PART(id, '.', 1)) FROM instruments WHERE active = false" \
    2>/dev/null | grep -v '^$' | tr '\n' '|' | sed 's/|$//') || INACTIVE_SYMS=""

is_inactive() {
    local sym="$1"
    [[ -n "$INACTIVE_SYMS" ]] && echo "$sym" | grep -qiE "^(${INACTIVE_SYMS})$"
}

if [[ -d "$DATA_CACHE_DIR" ]]; then
    STALE_THRESHOLD_DAYS=2
    NOW_EPOCH=$(date +%s)
    STALE_EPOCH=$((NOW_EPOCH - STALE_THRESHOLD_DAYS * 86400))

    for PARQUET_FILE in "$DATA_CACHE_DIR"/*_stitched.parquet; do
        [[ -f "$PARQUET_FILE" ]] || continue
        sym=$(basename "$PARQUET_FILE" "_stitched.parquet")
        # Skip parquets for inactive instruments — stale cache is expected for them.
        is_inactive "$sym" && continue
        FILE_MTIME=$(stat -c %Y "$PARQUET_FILE" 2>/dev/null || stat -f %m "$PARQUET_FILE" 2>/dev/null || echo "0")
        FILE_MTIME="${FILE_MTIME:-0}"
        if (( FILE_MTIME < STALE_EPOCH )); then
            AGE_DAYS=$(( (NOW_EPOCH - FILE_MTIME) / 86400 ))
            STALE_DATA_DETAIL="${STALE_DATA_DETAIL}  ${sym}: ${AGE_DAYS}d old\n"
            STALE_DATA_COUNT=$((STALE_DATA_COUNT + 1))
        fi
    done

    if [[ "$STALE_DATA_COUNT" -gt 0 ]]; then
        ALERTS="${ALERTS}Stale parquet cache (${STALE_DATA_COUNT} files > ${STALE_THRESHOLD_DAYS}d old):\n${STALE_DATA_DETAIL}Fix: ssh dora; cd ~/live/ralph-trades-v3/engine; source .venv/bin/activate; python3 ../scripts/ibkr_backfill.py --days 90\n"
        ALL_OK=false
    fi
else
    ALERTS="${ALERTS}Data cache directory missing: $DATA_CACHE_DIR\n"
    ALL_OK=false
fi

# Check if last IBKR backfill succeeded (covers both ibkr_backfill.py and
# weekend_winner_refresh.sh log formats: "Backfill complete" / "Backfill completed")
BACKFILL_LOG="$ENGINE_DIR/ibkr_backfill.log"
if [[ -f "$BACKFILL_LOG" ]]; then
    NOW_EPOCH=${NOW_EPOCH:-$(date +%s)}
    LAST_BACKFILL_LINE=$(tail -200 "$BACKFILL_LOG" | grep -i "Backfill complet" | tail -1)
    if [[ -z "$LAST_BACKFILL_LINE" ]]; then
        BACKFILL_MTIME=$(stat -c %Y "$BACKFILL_LOG" 2>/dev/null || stat -f %m "$BACKFILL_LOG" 2>/dev/null || echo "0")
        BACKFILL_MTIME="${BACKFILL_MTIME:-0}"
        BACKFILL_AGE_DAYS=$(( (NOW_EPOCH - BACKFILL_MTIME) / 86400 ))
        if (( BACKFILL_AGE_DAYS > 3 )); then
            ALERTS="${ALERTS}IBKR backfill log silent for ${BACKFILL_AGE_DAYS}d — weekend backfill may be failing\n"
            ALL_OK=false
        fi
    fi
fi

# ============================================================
# 8. API and dashboard services
# ============================================================
# Check via process instead of systemctl (more reliable from cron)
API_PID=$(pgrep -f 'ralph-trades-v3/api.*bun' || echo "")
DASH_PID=$(pgrep -f 'ralph-trades-v3/dashboard.*next' || echo "")

if [[ -n "$API_PID" ]]; then
    API_ACTIVE="active"
else
    API_ACTIVE=$(user_systemctl is-active ralph-api || echo "inactive")
    if [[ "$API_ACTIVE" != "active" ]]; then
        ALERTS="${ALERTS}ralph-api not running\n"
        ALL_OK=false
        user_systemctl restart ralph-api && FIXES="${FIXES}Restarted ralph-api service\n" || true
    fi
fi

if [[ -n "$DASH_PID" ]]; then
    DASH_ACTIVE="active"
else
    DASH_ACTIVE=$(user_systemctl is-active ralph-dashboard || echo "inactive")
    if [[ "$DASH_ACTIVE" != "active" ]]; then
        ALERTS="${ALERTS}ralph-dashboard not running\n"
        ALL_OK=false
        user_systemctl restart ralph-dashboard && FIXES="${FIXES}Restarted ralph-dashboard service\n" || true
    fi
fi

# ============================================================
# 9. Post-market audit (issues #202 Gate 5, #204)
# ============================================================
# On the 22:00 UTC weekday invocation we ALWAYS invoke post_market_audit.py,
# regardless of whether the day had any trades. A zero-trade day is exactly when
# the forensic record is most needed (PostMarketCheck skill gotcha #5: "Zero
# trades ≠ all clear"). The audit's daily-bars hard gate handles the no-bars
# case as an explicit abort, and that abort line going into audit-runs.jsonl is
# the durable evidence of "we noticed today was silent."
#
# Holiday detection: the engine is the source of truth on "is today a market
# day". We rely on the engine having logged executor_starting on a market day;
# if the executor was running and the day was a US futures holiday, the audit
# still produces a useful zero-trades report. We do NOT try to short-circuit on
# holidays here — that's exactly the class of corner case that suppresses
# observability. RALPH_SKIP_POST_MARKET_AUDIT=1 is provided for the operator-
# initiated case (manual ad-hoc cron run during maintenance).
if [[ "$INVOCATION_PHASE" == "post_market" ]] && [[ "${RALPH_SKIP_POST_MARKET_AUDIT:-0}" != "1" ]]; then
    AUDIT_PY="$SCRIPT_DIR/post_market_audit.py"
    AUDIT_VENV="$ENGINE_DIR/.venv/bin/python3"
    AUDIT_RESULT="error"
    AUDIT_SUMMARY=""
    AUDIT_ERR=""

    if [[ ! -f "$AUDIT_PY" ]]; then
        AUDIT_ERR="post_market_audit.py not found at $AUDIT_PY"
        log_critical "GATE_5" "$AUDIT_ERR"
    elif [[ ! -x "$AUDIT_VENV" ]]; then
        AUDIT_ERR="engine venv python not found at $AUDIT_VENV"
        log_critical "GATE_5" "$AUDIT_ERR"
    else
        # Run from engine dir so relative parquet paths resolve. Cap at 25 min
        # to leave headroom under the 30-min Mon-Fri health-check cycle.
        #
        # Issue #302: --skip-nt-csv removed. Per PostMarketCheck Workflows/Audit.md
        # gotcha #11, CSV-skipped runs are PARTIAL, not PASS. The historical reason
        # for --skip-nt-csv was audit speed; today's full audit ran in ~2 min, well
        # under the 25-min timeout, so the flag is no longer needed for the fast
        # log-based cron path either.
        AUDIT_OUT=$(cd "$ENGINE_DIR" && timeout 1500 "$AUDIT_VENV" "$AUDIT_PY" \
            --date "$TODAY_UTC" 2>&1) && AUDIT_RC=0 || AUDIT_RC=$?
        if [[ "$AUDIT_RC" -eq 0 ]]; then
            # Issue #302: tri-state verdict. The audit script prints
            # `AUDIT_VERDICT=PARTIAL` when data quality is degraded; otherwise
            # exit 0 means PASS. Detect both so the JSONL `result` field matches
            # Audit.md Step 3h verdict logic (PASS | PARTIAL | FAIL).
            if echo "$AUDIT_OUT" | grep -q '^AUDIT_VERDICT=PARTIAL'; then
                AUDIT_RESULT="partial"
            else
                AUDIT_RESULT="pass"
            fi
            # Issue #302: grep for the actual verdict/summary line, not the
            # closing `===` separator that `tail -1` was capturing.
            AUDIT_SUMMARY=$(echo "$AUDIT_OUT" | grep -E 'AUDIT_VERDICT|EXECUTION-LOGIC BUGS|execution.bug|bug\(s\) filed|No actionable issues|Total live trades|FAIL —|PASS —' | tail -1 | head -c 200)
            if [[ -z "$AUDIT_SUMMARY" ]]; then
                # Fallback: last non-empty, non-separator line.
                AUDIT_SUMMARY=$(echo "$AUDIT_OUT" | grep -v '^[[:space:]]*$' | grep -v '^=*$' | tail -1 | head -c 200)
            fi
            FIXES="${FIXES}post_market_audit.py invoked (TODAY=${TODAY_UTC}); see logs/audit-runs.jsonl\n"
        else
            AUDIT_RESULT="fail"
            AUDIT_ERR=$(echo "$AUDIT_OUT" | tail -3 | head -c 400)
            log_critical "GATE_5" "post_market_audit.py exited rc=${AUDIT_RC} (TODAY=${TODAY_UTC}): ${AUDIT_ERR}"
        fi
        if [[ ( "$AUDIT_RESULT" == "pass" || "$AUDIT_RESULT" == "partial" ) && -x "$AUDIT_LOG_HELPER" ]]; then
            # Cutover 2026-05-20 (issue #328): this is the reverse-check writer
            # (live-trading-check.sh from issue #204). Use post_market_reverse_check
            # so PostMarketCheck Step -1 dedup ignores us. The post_market_audit.py
            # invocation above did the real work; the canonical audit row is
            # written by the PostMarketCheck skill / post_market_audit_pipeline.sh
            # under check_type=post_market.
            "$AUDIT_LOG_HELPER" post_market_reverse_check cron "$AUDIT_RESULT" \
                "live-trading-check post_market invocation: ${AUDIT_SUMMARY:-ok}" \
                "" "" "" >/dev/null 2>&1 || true
        fi
    fi
fi


# ============================================================
# 9b. Timer-health check (issue #349, hardened by #806)
# ============================================================
# Critical user-systemd timers that, if missing/disabled OR enabled-but-never-
# started, surface as silent operational gaps days later (parquet staleness,
# missed audits, fills that never reconcile). We do NOT auto-fix here —
# re-enabling/starting a deliberately-stopped timer would clobber an operator
# decision. We only alert.
#
# This check runs on whatever host invokes it (the EXECUTOR host) and inspects
# that host's `--user` timers. Post dora→ralph-live split (#804/#805) that host
# is ralph-live, so ralph-live's reconciler/parity timers ARE the monitored set
# (issue #806 AC#3). The `<executor-host>` placeholder in remedies below is
# whichever host the check ran on.
#
# TWO distinct failure modes, each a distinct CRITICAL with its own remedy:
#   (A) NOT ENABLED   — is-enabled != "enabled" (disabled / missing unit). The
#                       timer won't survive reboot.            Fix: enable --now
#   (B) ENABLED BUT INACTIVE — is-enabled == "enabled" but is-active != "active":
#                       enabled at boot yet never `start`ed, so it is functionally
#                       DEAD and fires nothing. This is the exact #806 bug —
#                       `ralph-nt-reconciler.timer` was enabled-but-inactive after
#                       the host migration, so fills round-tripped into
#                       nt_executions but never reconciled. is-enabled alone passes
#                       it; only is-active catches it.          Fix: start
#
# Membership rule: a timer earns a slot when its absence/death has been observed
# (or is likely) to silently degrade live trading or its audit trail.
#   - ralph-daily-ibkr-backfill.timer  (issue #349) — Mon-Fri parquet refresh
#   - ralph-sunday-ibkr-backfill.timer (issue #181) — weekly 365-day re-baseline
#   - ralph-live-eval.timer            (V4.0 daily live-vs-backtest comparison)
#   - ralph-winner-reeval.timer        (V4.0 nightly winner-degradation check)
#   - ralph-nt-reconciler.timer        (issue #806) — reconcile nt_executions /60s
#   - ralph-fill-parity-check.timer    (issue #806/#352) — fill-parity audit
# Intentionally NOT in this list: ralph-data-refresh.timer — RETIRED by #371
# (disabled + unit files removed on 2026-06-05). The Tradovate REST path had no
# market-data entitlement and wrote 0 bars nightly; bars come from IBKR backfill.

# classify_timer_health <is-enabled-state> <is-active-state> → one verdict token:
#   "OK"               — enabled AND active (started); nothing to alert
#   "NOT_ENABLED"      — is-enabled != "enabled" (mode A)
#   "ENABLED_INACTIVE" — enabled but is-active != "active" (mode B, the #806 bug)
# NB: a healthy enabled `.timer` waiting for its next elapse reports is-active
# == "active"; only a never-started (or crashed) timer reports "inactive". So
# the is-active check is the precise "was it ever started?" assertion.
# KEEP THE TOKEN CONTRACT IN SYNC with scripts/__tests__/live_trading_check_timer_health.test.sh
# (that harness extracts + sources THIS function and drives it with fixtures).
classify_timer_health() {
    local enabled="${1:-missing}" active="${2:-inactive}"
    if [[ "$enabled" != "enabled" ]]; then
        echo "NOT_ENABLED"
    elif [[ "$active" != "active" ]]; then
        echo "ENABLED_INACTIVE"
    else
        echo "OK"
    fi
}

# render_timer_health_alerts <notenabled_bad> <notenabled_detail> <dead_bad> <dead_detail>
# Pure builder of the ALERTS fragment for both timer-health failure classes. The
# remedy verbs (`enable --now` vs `start`) and the "ENABLED BUT INACTIVE" label
# are the operator's entire action signal, so this is sourced+asserted by the
# test harness — the verbs/labels cannot silently drift from what tests pin.
render_timer_health_alerts() {
    local notenabled_bad="${1:-0}" notenabled_detail="$2" dead_bad="${3:-0}" dead_detail="$4"
    local out=""
    if [[ "$notenabled_bad" -gt 0 ]]; then
        out="${out}Critical user-systemd timers not enabled (${notenabled_bad}):\n${notenabled_detail}Fix: ssh <executor-host>; systemctl --user enable --now <timer-name>\n"
    fi
    if [[ "$dead_bad" -gt 0 ]]; then
        out="${out}CRITICAL: user-systemd timers ENABLED BUT INACTIVE — enabled at boot yet never started, functionally dead (${dead_bad}):\n${dead_detail}Fix: ssh <executor-host>; systemctl --user start <timer-name>\n"
    fi
    printf '%s' "$out"
}

TIMER_NOTENABLED_DETAIL=""
TIMER_NOTENABLED_BAD=0
TIMER_DEAD_DETAIL=""
TIMER_DEAD_BAD=0
CRITICAL_TIMERS=(
    "ralph-daily-ibkr-backfill.timer"
    "ralph-sunday-ibkr-backfill.timer"
    "ralph-live-eval.timer"
    "ralph-winner-reeval.timer"
    "ralph-nt-reconciler.timer"
    "ralph-fill-parity-check.timer"
    "ralph-nt-csv-pull.timer"
)
for T in "${CRITICAL_TIMERS[@]}"; do
    # user_systemctl wraps the cron/sudo XDG_RUNTIME_DIR dance from Section 0.
    # is-enabled returns: "enabled" (fine) / "disabled" / "static" / "" (missing).
    # is-active  returns: "active" (started, incl. a timer waiting to elapse) /
    #                     "inactive" (never started — the #806 bug) / "failed".
    T_ENABLED=$(user_systemctl is-enabled "$T" 2>/dev/null || echo "missing")
    T_ENABLED="${T_ENABLED:-missing}"
    T_ACTIVE=$(user_systemctl is-active "$T" 2>/dev/null || echo "inactive")
    T_ACTIVE="${T_ACTIVE:-inactive}"
    if [[ "$(classify_timer_health "$T_ENABLED" "$T_ACTIVE")" == "ENABLED_INACTIVE" ]]; then
        # Confirm re-query before alerting: is-enabled answers from the on-disk
        # symlink, but is-active needs a live user-manager/dbus query — a momentary
        # hiccup can read a HEALTHY timer as inactive. One confirm cuts the
        # transient false-CRITICAL without masking a genuinely dead timer.
        T_ACTIVE=$(user_systemctl is-active "$T" 2>/dev/null || echo "inactive")
        T_ACTIVE="${T_ACTIVE:-inactive}"
    fi
    case "$(classify_timer_health "$T_ENABLED" "$T_ACTIVE")" in
        NOT_ENABLED)
            TIMER_NOTENABLED_DETAIL="${TIMER_NOTENABLED_DETAIL}  ${T}: ${T_ENABLED}\n"
            TIMER_NOTENABLED_BAD=$((TIMER_NOTENABLED_BAD + 1))
            ;;
        ENABLED_INACTIVE)
            TIMER_DEAD_DETAIL="${TIMER_DEAD_DETAIL}  ${T}: enabled but ${T_ACTIVE} (never started or crashed — fires nothing)\n"
            TIMER_DEAD_BAD=$((TIMER_DEAD_BAD + 1))
            ;;
    esac
done

TIMER_ALERTS_FRAGMENT="$(render_timer_health_alerts "$TIMER_NOTENABLED_BAD" "$TIMER_NOTENABLED_DETAIL" "$TIMER_DEAD_BAD" "$TIMER_DEAD_DETAIL")"
if [[ -n "$TIMER_ALERTS_FRAGMENT" ]]; then
    ALERTS="${ALERTS}${TIMER_ALERTS_FRAGMENT}"
    ALL_OK=false
fi


# ============================================================
# Build report
# ============================================================
NOW=$(date '+%Y-%m-%d %H:%M %Z')

# Build status block (shared by both OK and alert)
STATUS_BLOCK="IB Gateway: ${IB_CONTAINER:+up} ${IB_CONTAINER:-DOWN}
Executor:   ${LIVE_ACTIVE} (PID ${LIVE_PID})
Engine:     ${ENGINE_ACTIVE} (${ENGINE_WORKERS} workers, ${RUNS_1H:-0}/hr)
API:        ${API_ACTIVE}
Dashboard:  ${DASH_ACTIVE}
CrossTrade: ${CT_STATUS}
Positions:  ${OPEN_POSITIONS} open"

if [[ "$ALL_OK" == true ]]; then
    if [[ "${1:-}" == "--report" ]]; then
        MESSAGE="\U00002705 <b>Ralph — All Systems OK</b>

<pre>${STATUS_BLOCK}</pre>

<b>Strategies:</b>
<pre>${STRATEGY_STATUS:-  (none enabled)}</pre>

<b>IBKR Data:</b>
<pre>${BARS_DETAIL:-  (loading...)}</pre>"
        send_telegram "$MESSAGE"
    fi
    echo "[$NOW] All systems OK"
else
    MESSAGE="\U000026A0 <b>Ralph — Issues Detected</b>

$(echo -e "$ALERTS" | sed 's/^/\U0000274C /')"

    if [[ -n "$FIXES" ]]; then
        MESSAGE="${MESSAGE}

$(echo -e "$FIXES" | sed 's/^/\U0001F527 /')"
    fi

    MESSAGE="${MESSAGE}

<pre>${STATUS_BLOCK}</pre>

<b>Strategies:</b>
<pre>${STRATEGY_STATUS:-  (none enabled)}</pre>"

    send_telegram "$MESSAGE"
    echo "[$NOW] ALERT sent — issues found"
    echo -e "$ALERTS"
fi

# ============================================================
# Exit code (issue #202 — paired wrappers must be able to refuse trading)
# ============================================================
# Non-zero exit ONLY on hard-gate failures (CRITICAL_FAILURES). The legacy
# soft-alert path (ALL_OK=false) keeps exit 0 so existing 30-min cron callers
# that just want Telegram noise see no behavioural change.
if [[ -n "$CRITICAL_FAILURES" ]]; then
    echo "[$NOW] CRITICAL gate failures:" >&2
    echo -e "$CRITICAL_FAILURES" >&2
    exit 2
fi

exit 0
