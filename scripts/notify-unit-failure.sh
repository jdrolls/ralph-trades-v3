#!/bin/bash
# Generic systemd unit-failure observer (issue #1341 AC1/AC2).
#
# Wired as `ExecStopPost=` on the unit it watches. systemd runs ExecStopPost
# after the service stops for ANY reason — including when it "failed to start up
# correctly and is shut down again" — and exports the outcome in the environment:
#
#   SERVICE_RESULT  success | timeout | exit-code | signal | core-dump | ...
#   EXIT_CODE       exited | killed | dumped
#   EXIT_STATUS     the numeric exit status, or the signal name (TERM, KILL, ...)
#
# That is why this is an ExecStopPost observer and NOT an `|| notify` inside the
# watched script: a `TimeoutStartSec` kill arrives as SIGTERM
# (status=15/TERM) and no in-script trap or recovery operator ever runs. Three
# consecutive ralph-sunday-ibkr-backfill runs died exactly that way on
# 2026-07-04/11/18 and produced ZERO alerts, collapsing the parquet cache to
# 27-28d on 12 instruments (two of them backing real-money seats).
#
# Delivery goes through scripts/notify.sh — the ONLY sanctioned Telegram
# chokepoint for non-money-path callers (CLAUDE.md alerting rule, gotchas
# #104-105). It both delivers AND writes the append-only `alert_fires` audit row.
# Severity is CRITICAL: INFO/DIGEST map to DeliveryAction.BATCH and there is no
# batch drain, so an INFO alert would be logged and never reach a phone.
#
# Usage (from a unit):
#   ExecStopPost=/bin/bash %h/live/ralph-trades-v3/scripts/notify-unit-failure.sh <unit>.service
#
# Usage (manual / harness):
#   SERVICE_RESULT=timeout EXIT_CODE=killed EXIT_STATUS=TERM \
#     bash scripts/notify-unit-failure.sh ralph-sunday-ibkr-backfill.service
#
# Seams (same convention as RALPH_NOTIFY_CURL / RALPH_NOTIFY_PYTHON):
#   RALPH_NOTIFY_SH              path to notify.sh              (default: sibling)
#   RALPH_UNIT_FAILURE_JOURNAL   journalctl binary              (default: journalctl)
#   RALPH_UNIT_FAILURE_ENV_FILE  Telegram credential .env       (default: ../engine/.env)
#
# ALWAYS exits 0. A non-zero ExecStopPost would itself mark the unit failed,
# which is both a lie about the cause and a re-entrancy hazard.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NOTIFY_SH="${RALPH_NOTIFY_SH:-$SCRIPT_DIR/notify.sh}"
JOURNALCTL="${RALPH_UNIT_FAILURE_JOURNAL:-journalctl}"
ENV_FILE="${RALPH_UNIT_FAILURE_ENV_FILE:-$SCRIPT_DIR/../engine/.env}"

UNIT="${1:-${MONITOR_UNIT:-unknown.service}}"
RESULT="${SERVICE_RESULT:-}"
CODE="${EXIT_CODE:-}"
STATUS="${EXIT_STATUS:-}"
TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# A successful stop is the overwhelmingly common case — stay quiet, but leave a
# journal line so "the observer ran and decided not to alert" is distinguishable
# from "the observer never ran".
if [[ -z "$RESULT" || "$RESULT" == "success" ]]; then
    echo "$TS notify-unit-failure: $UNIT stopped with SERVICE_RESULT='${RESULT:-<unset>}' — no alert"
    exit 0
fi

# Telegram credentials. The watched unit's EnvironmentFile= normally puts these
# in the environment already; the .env read is the fallback for a manual run.
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    if [[ -f "$ENV_FILE" ]]; then
        [[ -n "${TELEGRAM_BOT_TOKEN:-}" ]] || TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
        [[ -n "${TELEGRAM_CHAT_ID:-}" ]] || TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)"
    fi
fi

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# `status=15/TERM` is the string an operator greps for in the journal, so render
# the systemd triple in exactly that shape when the kill was a signal.
SIGNAL_LINE=""
if [[ "$CODE" == "killed" && -n "$STATUS" ]]; then
    case "$STATUS" in
        TERM) SIGNAL_LINE="status=15/TERM" ;;
        KILL) SIGNAL_LINE="status=9/KILL" ;;
        *)    SIGNAL_LINE="status=$STATUS" ;;
    esac
fi

JOURNAL_RAW="$("$JOURNALCTL" --user -u "$UNIT" -n 15 -o cat --no-pager 2>/dev/null || echo '(journal unavailable)')"
[[ -n "${JOURNAL_RAW//[[:space:]]/}" ]] || JOURNAL_RAW="(journal empty)"

MESSAGE="🚨 <b>${UNIT} FAILED</b>
Result: ${RESULT}
Exit: ${CODE:-unknown}/${STATUS:-unknown}${SIGNAL_LINE:+ (${SIGNAL_LINE})}
Time: ${TS}
Observer: ExecStopPost (fires on start-timeout SIGTERM, which no in-script trap can see)

<b>Last 15 journal lines:</b>
<pre>$(html_escape "$JOURNAL_RAW")</pre>"

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    # Loud on stderr -> lands in the journal. Never silent: a missing-credential
    # observer is indistinguishable from the outage it is supposed to report.
    echo "$TS notify-unit-failure ERROR: $UNIT failed (${RESULT}, ${CODE:-?}/${STATUS:-?}) but Telegram credentials are missing in $ENV_FILE — alert NOT delivered" >&2
    exit 0
fi

NOTIFY_RC=0
TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
    bash "$NOTIFY_SH" \
    --type unit_failure --subject "$UNIT" --severity CRITICAL \
    --source scripts/notify-unit-failure.sh --message "$MESSAGE" \
    --parse-mode HTML --timeout 20 || NOTIFY_RC=$?

if [[ "$NOTIFY_RC" -eq 0 ]]; then
    echo "$TS notify-unit-failure: alerted on $UNIT (${RESULT}, ${CODE:-?}/${STATUS:-?}${SIGNAL_LINE:+, $SIGNAL_LINE})"
else
    echo "$TS notify-unit-failure ERROR: $UNIT failed (${RESULT}, ${CODE:-?}/${STATUS:-?}) and the alert FAILED to deliver (notify.sh rc=$NOTIFY_RC)" >&2
fi

exit 0
