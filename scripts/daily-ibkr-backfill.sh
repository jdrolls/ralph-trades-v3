#!/bin/bash
# Daily IBKR Backfill (Mon-Fri)
# Light-touch gap-driven refresh (issue #928) of the _stitched.parquet cache so the
# weekday cache never goes more than 1 trading-day stale. Companion to
# scripts/sunday-ibkr-backfill.sh (weekly 365-day re-baseline + --reenable).
#
# Scheduled via systemd: ralph-daily-ibkr-backfill.timer (Mon..Fri 22:30 UTC).
#
# WHY THIS EXISTS — issue #349:
#   - ralph-data-refresh.timer (Tradovate Demo path) ran daily but wrote
#     <sym>_1m.parquet (NOT *_stitched.parquet) and returned no_bars_returned
#     on every symbol — silent no-op. RETIRED by #371 (2026-06-05); this IBKR
#     wrapper is now the sole daily bar refresh.
#   - ralph-sunday-ibkr-backfill.timer (IBKR path) runs ONCE per week. When
#     it succeeds, cache is fresh Monday; by Friday it's 5d old. When it
#     fails, cache goes 7+ days stale before any human notices.
#   - This wrapper closes that gap: a daily Mon-Fri IBKR refresh that logs
#     routine lifecycle states and reports FAILED with last-20-log-lines.
#     Silent failure is the bug class issue #181 + #223 +
#     gotcha #81 + feedback_silent_failures_cluster.md all chase.
#
# DO NOT add a matching crontab entry — the lockfile guard catches duplicates
# but the duplicate wastes the gateway-wait window before any python execution.
#
# OUT OF SCOPE for this wrapper (Sunday's job):
#   - --reenable (instrument lifecycle changes belong to the weekly job)
#   - --restart-engine (engine restart belongs to the weekly job; daily
#     refresh updates the parquet on disk and ralph-engine picks it up on
#     its own ~hourly data-reload cycle — no executor downtime needed)
#   - --days 365 full re-baseline (overkill for daily incremental gap)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$SCRIPT_DIR/../engine"
LOG_FILE="$ENGINE_DIR/ibkr_backfill.log"
ENV_FILE="$ENGINE_DIR/.env"
RECEIPT_CACHE_DIR="${RALPH_DISCOVERY_RECEIPT_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
RECEIPT_OUTPUT="${RALPH_DISCOVERY_RECEIPT_OUTPUT:-$ENGINE_DIR/data/discovery_receipts/latest.json}"
# Per-job lock for duplicate invocations. A second shared generation lock below
# serializes this with the Sunday producer so receipt snapshots cannot straddle
# two cache writers.
LOCK_FILE="/tmp/ralph-daily-ibkr-backfill.lock"
# One producer-generation lock is shared with the weekly job.  The per-job
# locks above prevent duplicate instances; this lock additionally prevents a
# daily and weekly writer from interleaving cache replacements while a receipt
# is being built (issue #1952).
GENERATION_LOCK_FILE="${RALPH_IBKR_GENERATION_LOCK_FILE:-/tmp/ralph-ibkr-data-generation.lock}"

# Load Telegram credentials from engine .env so the systemd timer fires loud
# alerts without depending on the systemd EnvironmentFile alone. (EnvironmentFile
# is set in the service unit too, but the wrapper does its own grep so an
# operator running it manually from any shell still gets Telegram output.)
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type daily_ibkr_backfill_failed --subject ibkr_backfill --severity CRITICAL \
        --source "scripts/daily-ibkr-backfill.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

# Failure-only must include failures before the explicit backfill result block.
# Catch unhandled `set -e` exits from lock/log/cd/venv setup while avoiding a
# duplicate when a named failure path already paged.
FAILURE_ALERTED=0
on_exit() {
    local rc="$1"
    if [[ "$rc" -ne 0 && "${FAILURE_ALERTED:-0}" -eq 0 ]]; then
        send_telegram "❌ <b>Daily IBKR Backfill: FAILED</b>
Unhandled setup/runtime failure (exit ${rc}) before the normal failure report.
Host: $(hostname) · inspect the ralph-daily-ibkr-backfill journal."
    fi
}
trap 'on_exit $?' EXIT

# Install the lock after the trap so lock-path and early log failures page.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

exec 10>"$GENERATION_LOCK_FILE"
if ! flock -n 10; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') DEFERRED: another IBKR producer owns the generation lock (lock: $GENERATION_LOCK_FILE)" >> "$LOG_FILE"
    exit 75
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Market-day gate. The timer schedule is `Mon..Fri *-*-* 22:30:00` so weekdays
# are already covered by systemd, but full CME closures (New Year's Day, Good
# Friday, Christmas) still fall on weekdays. Skipping on those days avoids the
# IBKR rate-limit hit + the noisy Telegram for a no-op pass.
#
# Issue #886: this gate previously used pandas USFederalHolidayCalendar — the
# WRONG calendar for a CME futures job. The federal 5 U.S.C. 6103 rule observes
# Saturday holidays on Friday (e.g. 2026-07-03 for Saturday July 4), but CME
# trades those Fridays normally; the federal calendar also flags MLK/Memorial/
# Thanksgiving etc., which are CME EARLY-CLOSE days with real bars worth
# refreshing. Now defers to the engine's own CME-aware is_trading_day() so this
# script and the executor's daily-bar-export gate can never disagree.
#
# Falls open if the import/python fails so a typo here never blocks a real
# refresh.
HOLIDAY_CHECK_PY="$ENGINE_DIR/.venv/bin/python3"
TODAY_US_DATE=$(TZ='America/New_York' date '+%Y-%m-%d')
IS_HOLIDAY=0
if [[ -x "$HOLIDAY_CHECK_PY" ]]; then
    # Defensive: any python exception leaves IS_HOLIDAY=0 (run anyway). The
    # gate is OPT-IN — wrong "false-not-holiday" never blocks; wrong
    # "false-holiday" wastes one no-op pass against IBKR. Failing open is
    # the strictly safer side for a cache-refresh job.
    # cd to ENGINE_DIR so `src.utils.trading_calendar` resolves; subshell so
    # the caller's cwd is untouched.
    IS_HOLIDAY=$(cd "$ENGINE_DIR" && "$HOLIDAY_CHECK_PY" -c "
import datetime
try:
    from src.utils.trading_calendar import is_trading_day
    today = datetime.date.fromisoformat('${TODAY_US_DATE}')
    print(0 if is_trading_day(today) else 1)
except Exception:
    print(0)
" 2>/dev/null || echo 0)
fi

if [[ "$IS_HOLIDAY" == "1" ]]; then
    echo "$START_TS Skipped — non-trading day per CME calendar (${TODAY_US_DATE})" >> "$LOG_FILE"
    exit 0
fi

echo "$START_TS Starting daily IBKR backfill (gap-driven window, --days 7 fallback)..." >> "$LOG_FILE"

# Pre-flight: verify IB Gateway is reachable before spending time in .venv
# activation. Mirrors sunday-ibkr-backfill.sh exactly.
IB_HOST="127.0.0.1"
IB_PORT="4001"
if ! nc -z -w5 "$IB_HOST" "$IB_PORT" 2>/dev/null; then
    MSG="❌ <b>Daily IBKR Backfill: ABORTED</b>
IB Gateway not reachable at ${IB_HOST}:${IB_PORT} — backfill skipped.
Start IB Gateway and re-run manually: <code>scripts/daily-ibkr-backfill.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: IB Gateway not reachable — aborting" >> "$LOG_FILE"
    FAILURE_ALERTED=1
    send_telegram "$MSG"
    exit 1
fi

cd "$ENGINE_DIR"
source .venv/bin/activate

# Run backfill. CAUTION: the `|| EXIT_CODE=$?` recovery operator is REQUIRED
# because `set -e` would otherwise abort the script on a non-zero python3
# exit before the EXIT_CODE capture and the failure-Telegram block can run.
# That bug masked four consecutive Sunday cron failures (issue #181, gotcha #81).
# Initialize EXIT_CODE=0 explicitly — `set -e + EXIT_CODE=$?` is the documented
# silent-failure pattern; `EXIT_CODE=0; ... || EXIT_CODE=$?` is the fix.
#
# --wait-for-gateway: cap defaults to 30 min in ibkr_backfill.py, overridable
#                     via env IBKR_GATEWAY_WAIT_MINUTES (issue #268).
# --gap-driven:       STRUCTURAL fix for issue #928. The daily run fires 22:30 UTC
#   (issue #928)      (18:30 ET in EDT) — MID-evening-session, so it only captures
#                     the CURRENT ET calendar date through ~18:31 ET; that day's
#                     remaining evening bars (18:31→23:59 ET) are always INITIALLY
#                     PARTIAL and depend on a FUTURE successful run to heal them via
#                     the save_to_cache keep-last union. A FIXED `--days N` window
#                     (was 3, widened to 7 by #925/#927) only bounds how many days
#                     back a later run can reach — an outage/skip cluster LONGER than
#                     N days still permanently orphans a day's evening (the finite-
#                     window root #927 could mitigate but not remove; Forge MED).
#
#                     --gap-driven removes the fixed cap: each instrument's window is
#                     self-sized from its cache gap (now − last cached bar), padded by
#                     GAP_OVERLAP_DAYS and clamped to [GAP_MIN_WINDOW_DAYS,
#                     GAP_MAX_WINDOW_DAYS] (7..20 in ibkr_backfill.py). So ANY single
#                     successful run heals a partial/orphaned evening as old as ~20
#                     calendar days — well past the 4–5 day worst-case US-market
#                     closure cluster #927 sized 7 for — instead of silently giving up
#                     once the fixed window slides past it. The floor is pinned to 7
#                     (GAP_MIN_WINDOW_DAYS) so a normal ~1-day gap still fetches the
#                     same 7-day reach #927 established — gap-driven is a strict
#                     SUPERSET, never an under-reach relative to the just-merged
#                     window; it only grows the window when a larger gap is detected.
#
#                     Why this and NOT rescheduling the fire time (#928 option 1/3):
#                     firing "after the ET calendar boundary" (~00:05 ET) lands inside
#                     IBKR's daily maintenance window (~23:45 ET / 03:45 UTC — see the
#                     timer unit's own comment), risking an unreachable-gateway abort,
#                     and the 22:30-UTC fire time is load-bearing for settle_confirm.py's
#                     prior-day ordering. Gap-driven fixes the orphan ROOT without
#                     touching the fire time or the maintenance-window margin.
#
# --days 7:           FALLBACK window only. Used verbatim when an instrument has NO
#                     cache yet (fresh instrument / wiped cache) — gap-driven can't
#                     measure a gap it has no baseline for, so it defers to this fixed
#                     value; fresh-baselining is the weekly Sunday --days 365 job's
#                     domain. 7d < 20d CHUNK_DAYS = still ONE IBKR request. The union
#                     merge (save_to_cache: concat + dedup keep-last) only ADDS/heals
#                     bars, never truncates a cleanly-read cache. (Caveat unchanged:
#                     save_to_cache's read-error except branch overwrites with the
#                     fetched window alone — pre-existing, tracked separately.)
#
#                     Extended outages beyond GAP_MAX_WINDOW_DAYS remain the weekly
#                     Sunday --days 365 re-baseline's job (the designed backstop).
# NO --reenable:      lifecycle changes belong to the weekly Sunday job.
# NO --restart-engine: ralph-engine reloads parquet on its own cycle; no
#                     reason to incur restart blast-radius on a daily refresh.
# python3 -u:         unbuffered output so logs appear in real-time through
#                     any pipeline.
EXIT_CODE=0
python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --gap-driven \
    --days 7 \
    >> "$LOG_FILE" 2>&1 || EXIT_CODE=$?

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ]; then
    # A successful backfill process is not sufficient evidence for discovery:
    # publish a stable byte identity and coverage receipt before announcing
    # completion. Keep the gotcha #81 recovery form so receipt failures reach
    # the normal failure/alert path under `set -e`.
    RECEIPT_CODE=0
    RECEIPT_SYMBOL_QUERY_CODE=0
    if [[ -n "${RALPH_DISCOVERY_RECEIPT_EXPECTED_SYMBOLS:-}" ]]; then
        RECEIPT_SYMBOLS_RAW="${RALPH_DISCOVERY_RECEIPT_EXPECTED_SYMBOLS//,/$'\n'}"
    else
        # Use the service's configured libpq authentication.  Never provide a
        # source-controlled password fallback for this production query.
        # The service EnvironmentFile uses the engine's POSTGRES_PASSWORD
        # convention; map it only for this libpq process without embedding a
        # credential fallback in source.
        RECEIPT_SYMBOLS_RAW="$(PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD:-}}" \
            psql -h 127.0.0.1 -U "${POSTGRES_USER:-ralph}" -d "${POSTGRES_DB:-ralph}" -tAc \
            "SELECT DISTINCT symbol FROM instruments WHERE active = true ORDER BY symbol")" || RECEIPT_SYMBOL_QUERY_CODE=$?
    fi
    if [[ "$RECEIPT_SYMBOL_QUERY_CODE" -ne 0 || -z "${RECEIPT_SYMBOLS_RAW//[[:space:]]/}" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: active-symbol receipt gate unevaluated (exit=$RECEIPT_SYMBOL_QUERY_CODE)" >> "$LOG_FILE"
        RECEIPT_CODE=67
    else
        RECEIPT_ARGS=(
            --cache-dir "$RECEIPT_CACHE_DIR"
            --output "$RECEIPT_OUTPUT"
            --producer daily-ibkr-backfill
            --producer-run-id "$START_TS"
        )
        while IFS= read -r RECEIPT_SYMBOL; do
            [[ -n "${RECEIPT_SYMBOL//[[:space:]]/}" ]] && RECEIPT_ARGS+=(--expected-symbol "$RECEIPT_SYMBOL")
        done <<< "$RECEIPT_SYMBOLS_RAW"
        if [[ "${#RECEIPT_ARGS[@]}" -eq 8 ]]; then
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: active-symbol receipt gate returned no usable symbols" >> "$LOG_FILE"
            RECEIPT_CODE=67
        else
            python3 -u "$SCRIPT_DIR/discovery_data_receipt.py" "${RECEIPT_ARGS[@]}" \
                >> "$LOG_FILE" 2>&1 || RECEIPT_CODE=$?
        fi
    fi
    if [ "$RECEIPT_CODE" -eq 0 ]; then
        echo "$END_TS Daily backfill completed successfully" >> "$LOG_FILE"
    else
        echo "$END_TS Daily backfill receipt FAILED with exit code $RECEIPT_CODE" >> "$LOG_FILE"
        EXIT_CODE="$RECEIPT_CODE"
    fi
fi

if [ "$EXIT_CODE" -ne 0 ]; then
    echo "$END_TS Daily backfill FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    # Issue #427: ALSO emit the failure + last log lines to stderr so the systemd
    # journal (journalctl --user -u ralph-daily-ibkr-backfill) shows WHY directly.
    # Before this, python output was redirected entirely into the shared
    # $LOG_FILE and the journal recorded only a bare `status=1/FAILURE`, forcing
    # an operator to grep an interleaved multi-job log to find the cause.
    {
        echo "ralph-daily-ibkr-backfill FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of $LOG_FILE ---"
        tail -n 20 "$LOG_FILE" 2>/dev/null || echo "(unable to read log)"
    } >&2
    # Include last 20 lines of the log so the operator can see WHY without
    # SSHing in. Escape HTML-special characters because the log routinely
    # contains things like `<Future ...>`, `<Contract ...>`, and `<stdin>`
    # from Python tracebacks — Telegram parse_mode=HTML returns 400 on a
    # stray `<` and our `curl ... || true` would swallow that, re-creating
    # the silent-failure mode this wrapper is meant to eliminate.
    # Order matters: ampersand must be replaced first.
    LOG_TAIL_RAW="$(tail -n 20 "$LOG_FILE" 2>/dev/null || echo '(unable to read log)')"
    LOG_TAIL="$(printf '%s' "$LOG_TAIL_RAW" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    FAILURE_ALERTED=1
    send_telegram "❌ <b>Daily IBKR Backfill: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
fi

exit "$EXIT_CODE"
