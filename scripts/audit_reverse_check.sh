#!/usr/bin/env bash
# audit_reverse_check.sh — Mac-side defense-in-depth check (issue #204).
#
# Run on weekday afternoons, around 22:30 UTC (16:30 MDT during DST). Asks
# ralph-live "did the forensic post_market consumer run today?" via
# audit_runs_today.sh. The source=nightly-batch producer row is deliberately
# insufficient: the consumer must leave its own source=cron row. If the answer
# is no, fire an alert so consumer failure cannot hide behind a healthy producer.
#
# Why this exists: the 2026-05-08 incident chain was
#   (1) live-trading-check.sh short-circuited on a zero-trade day,
#   (2) post_market_audit.py never ran,
#   (3) audit-runs.jsonl had no post_market entry,
#   (4) nobody noticed for ~17 hours.
# Issue #202 fixes (1) by making the post-market invocation unconditional on
# market days. This script catches the residual case: dora-side cron itself
# fails for any reason (script edit broken, dora down, ssh unreachable, etc.).
#
# Usage:
#   audit_reverse_check.sh                     # default behavior — used by cron
#   audit_reverse_check.sh --dry-run           # log decision without sending Telegram
#   audit_reverse_check.sh --force             # send a "test alert" regardless of state
#
# Environment:
#   DORA_HOST              ssh target              (default: ralph-live)
#   DORA_AUDIT_LOG         path on ralph-live      (default: ~/live/ralph-trades-v3/logs/audit-runs.jsonl)
#   DORA_AUDIT_HELPER      remote helper script    (default: ~/live/ralph-trades-v3/scripts/audit_runs_today.sh)
#   PULSE_NOTIFY_URL       local DORA notify URL   (default: http://localhost:31337/notify)
#   TELEGRAM_FALLBACK_BOT  if pulse unreachable, optional Telegram bot token (env)
#   TELEGRAM_FALLBACK_CHAT chat id for fallback
#
# Exit codes:
#   0 — source=cron post_market entry exists for today (no alert needed)
#   1 — source=cron post_market entry MISSING; alert was sent (or attempted)
#   2 — bad arg / config error
#   3 — could not reach dora at all (also alerted)

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Post dora→ralph-live split (#808): the post-market audit + its JSONL log live on ralph-live.
DORA_HOST="${DORA_HOST:-ralph-live}"
DORA_AUDIT_HELPER="${DORA_AUDIT_HELPER:-\$HOME/live/ralph-trades-v3/scripts/audit_runs_today.sh}"
PULSE_NOTIFY_URL="${PULSE_NOTIFY_URL:-http://localhost:31337/notify}"

DRY_RUN=0
FORCE=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  --force)   FORCE=1 ;;
  ""|--help|-h)
    if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
      sed -n '2,30p' "$0" >&2
      exit 0
    fi
    ;;
  *)
    echo "audit_reverse_check: unknown arg '$1' (expected --dry-run | --force | empty)" >&2
    exit 2
    ;;
esac

ts_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

log() {
    printf '[%s] %s\n' "$(ts_now)" "$1"
}

send_alert() {
    local title="$1"
    local body="$2"
    local payload
    payload=$(printf '{"message": "%s — %s", "voice_enabled": false}' "$title" "$body")
    if [[ "$DRY_RUN" == "1" ]]; then
        log "DRY-RUN: would alert: ${title} — ${body}"
        return 0
    fi
    # Pulse / DORA notify endpoint is the canonical surface; if it's down,
    # fall back to direct Telegram if creds are present.
    if curl -fsS --max-time 5 -X POST "$PULSE_NOTIFY_URL" \
            -H "Content-Type: application/json" \
            -d "$payload" >/dev/null 2>&1; then
        log "alerted via pulse: ${title}"
        return 0
    fi
    if [[ -n "${TELEGRAM_FALLBACK_BOT:-}" && -n "${TELEGRAM_FALLBACK_CHAT:-}" ]]; then
        local alert_type severity
        case "$title" in
            *"(TEST)"*) alert_type="audit_reverse_check_test"; severity="INFO" ;;
            *"SSH FAILURE"*) alert_type="audit_reverse_check_ssh_failure"; severity="CRITICAL" ;;
            *"UNEXPECTED ERROR"*) alert_type="audit_reverse_check_unexpected_error"; severity="CRITICAL" ;;
            *) alert_type="audit_reverse_check_missing_post_market"; severity="CRITICAL" ;;
        esac
        if TELEGRAM_BOT_TOKEN="$TELEGRAM_FALLBACK_BOT" TELEGRAM_CHAT_ID="$TELEGRAM_FALLBACK_CHAT" \
                "$SCRIPT_DIR/notify.sh" \
                --type "$alert_type" --subject - --severity "$severity" \
                --source scripts/audit_reverse_check.sh --message "${title} — ${body}" \
                --parse-mode none --timeout 10 \
                >/dev/null 2>&1; then
            log "alerted via Telegram fallback: ${title}"
            return 0
        fi
    fi
    log "ALERT could not be delivered (pulse + telegram both failed)"
    return 1
}

if [[ "$FORCE" == "1" ]]; then
    send_alert "Ralph audit reverse-check (TEST)" "Forced test alert — no real failure."
    exit 0
fi

# Probe: ask ralph-live "did the forensic consumer run today (UTC)?"
# Use a tight timeout so this never hangs cron. -o BatchMode=yes prevents
# password prompts; -o ConnectTimeout=10 caps round-trip to 10s.
SSH_OUT=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$DORA_HOST" \
    "bash $DORA_AUDIT_HELPER post_market today cron" 2>&1)
SSH_RC=$?

case "$SSH_RC" in
  0)
    log "OK: source=cron post_market consumer entry exists for today"
    log "  ${SSH_OUT}"
    exit 0
    ;;
  1)
    # Helper exits 1 when no matching entry exists.
    send_alert "Ralph: post-market forensic consumer DID NOT RUN today" \
        "audit-runs.jsonl has no source=cron post_market entry for $(date -u +%F). The source=nightly-batch producer row does not satisfy this check; inspect the DORA post-market-audit cron."
    exit 1
    ;;
  255)
    # ssh-side failure (connection refused, host unreachable).
    send_alert "Ralph audit reverse-check: SSH FAILURE" \
        "Could not reach ${DORA_HOST}: ${SSH_OUT}"
    exit 3
    ;;
  *)
    send_alert "Ralph audit reverse-check: UNEXPECTED ERROR (rc=${SSH_RC})" \
        "${SSH_OUT}"
    exit 3
    ;;
esac
