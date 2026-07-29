#!/bin/bash
# Weekend IBKR Backfill (formerly "Sunday Evening")
# Waits for IB Gateway, backfills all instruments, re-enables disabled instruments, restarts engine.
# Scheduled via systemd: ralph-sunday-ibkr-backfill.timer (Sat 23:00 UTC = 5:00 PM MT / 6:00 PM ET).
# Rescheduled from Sun 22:30 UTC to Sat 23:00 UTC in issue #268 — Sunday evening UTC sits inside
# IBKR's weekly maintenance window and four consecutive runs timed out on `--wait-for-gateway`.
# Filename + service name preserved for log/journal continuity.
# DO NOT add a matching crontab entry — the lockfile guard will catch it but the duplicate wastes
# the wait window before any python execution.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$SCRIPT_DIR/../engine"
LOG_FILE="$ENGINE_DIR/ibkr_backfill.log"
ENV_FILE="$ENGINE_DIR/.env"
LOCK_FILE="/tmp/ralph-sunday-ibkr-backfill.lock"

# Prevent concurrent runs (e.g. crontab + systemd timer both firing at 22:30).
# The lock is released automatically when the script exits (fd 9 closes).
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

# Load Telegram credentials
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
        TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
            "$SCRIPT_DIR/notify.sh" \
            --type sunday_ibkr_backfill_status --subject ibkr_backfill --severity INFO \
            --source scripts/sunday-ibkr-backfill.sh --message "$msg" \
            --parse-mode HTML --timeout 15 --silent-on-missing-creds \
            > /dev/null 2>&1 || true
    fi
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Send STARTING Telegram FIRST, before any redirect to $LOG_FILE. If the log
# directory is missing/unwritable, the redirect fails under `set -e` and aborts
# the script — sending the alert first guarantees at least one human-visible
# signal even in that edge case. (Surfaced by silent-failure-hunter review of #181.)
send_telegram "🟡 <b>Sunday IBKR Backfill: STARTING</b>
Started at ${START_TS}
Host: $(hostname)
Log: ${LOG_FILE}"

echo "$START_TS Starting Sunday IBKR backfill..." >> "$LOG_FILE"

# Pre-flight: verify IB Gateway is reachable before spending time in .venv activation.
IB_HOST="127.0.0.1"
IB_PORT="4001"
if ! nc -z -w5 "$IB_HOST" "$IB_PORT" 2>/dev/null; then
    MSG="❌ <b>Sunday IBKR Backfill: ABORTED</b>
IB Gateway not reachable at ${IB_HOST}:${IB_PORT} — backfill skipped.
Start IB Gateway and re-run manually: <code>scripts/sunday-ibkr-backfill.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: IB Gateway not reachable — aborting" >> "$LOG_FILE"
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
source .venv/bin/activate

# Run backfill. CAUTION: the `|| EXIT_CODE=$?` recovery operator is required because
# `set -e` would otherwise abort the script on a non-zero python3 exit before the
# EXIT_CODE capture and the failure-Telegram block can run. That bug masked four
# consecutive Sunday cron failures (issue #181). See gotcha in CLAUDE.md.
#
# --wait-for-gateway: cap defaults to 30 min in ibkr_backfill.py, overridable via env
#                     IBKR_GATEWAY_WAIT_MINUTES (issue #268). Set in .env to dial up.
# --reenable: re-enable instruments that successfully receive data; instruments
#             that return no_data stay disabled until the underlying issue is resolved.
# --restart-engine: restart ralph-engine to pick up new data + re-enabled instruments.
# python3 -u: unbuffered output so logs appear in real-time through any pipeline.
EXIT_CODE=0
python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --days 365 \
    --reenable "ZS,ZC,6S" \
    --restart-engine \
    >> "$LOG_FILE" 2>&1 || EXIT_CODE=$?

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Backfill completed successfully" >> "$LOG_FILE"
    send_telegram "✅ <b>Sunday IBKR Backfill: COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
Log: ${LOG_FILE}"
else
    echo "$END_TS Backfill FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    # Issue #427: ALSO emit the failure + last log lines to stderr so the systemd
    # journal (journalctl --user -u ralph-sunday-ibkr-backfill) shows WHY directly,
    # instead of recording only a bare `status=1/FAILURE` with the cause buried in
    # the shared, interleaved $LOG_FILE.
    {
        echo "ralph-sunday-ibkr-backfill FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of $LOG_FILE ---"
        tail -n 20 "$LOG_FILE" 2>/dev/null || echo "(unable to read log)"
    } >&2
    # Include last 20 lines of the log so the operator can see WHY without SSHing.
    # Escape HTML-special characters because the log routinely contains things like
    # `<Future ...>`, `<Contract ...>`, and `<stdin>` from Python tracebacks — Telegram
    # `parse_mode=HTML` returns 400 on a stray `<` and our `curl … || true` would
    # swallow that, re-creating the silent-failure mode this fix is meant to eliminate.
    # Order matters: ampersand must be replaced first.
    LOG_TAIL_RAW="$(tail -n 20 "$LOG_FILE" 2>/dev/null || echo '(unable to read log)')"
    LOG_TAIL="$(printf '%s' "$LOG_TAIL_RAW" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    send_telegram "❌ <b>Sunday IBKR Backfill: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
