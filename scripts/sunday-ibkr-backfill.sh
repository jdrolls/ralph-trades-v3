#!/bin/bash
# Weekend IBKR Backfill (formerly "Sunday Evening")
# Waits for IB Gateway, backfills all instruments, and re-enables disabled instruments.
# The data-ready sync on ralph-discovery owns active-engine pause/restore; this
# wrapper runs on ralph-live and must not control a service on the other host.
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
GENERATION_LOCK_FILE="${RALPH_IBKR_GENERATION_LOCK_FILE:-/tmp/ralph-ibkr-data-generation.lock}"

# Issue #1341 AC4 — post-success per-symbol coverage floor. A re-baseline that
# exits 0 having repaired only SOME instruments is a partial success reported as
# a full one; three weeks of that is how live-money PL and GC ended up scored
# against 27-28 days of price history. Seams follow the RALPH_* convention so the
# gate is stub-harnessable.
SPAN_MIN_DAYS="${RALPH_SUNDAY_MIN_SPAN_DAYS:-60}"
SPAN_CACHE_DIR="${RALPH_SUNDAY_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
SPAN_PSQL="${RALPH_SUNDAY_PSQL:-psql}"
SPAN_PYTHON="${RALPH_SUNDAY_SPAN_PYTHON:-$ENGINE_DIR/.venv/bin/python}"
# Comma-separated symbols exempted from the floor (e.g. a genuinely newly listed
# contract with less than SPAN_MIN_DAYS of history in existence). Empty by
# default: every active instrument is in scope until an operator says otherwise.
SPAN_EXEMPT="${RALPH_SUNDAY_SPAN_EXEMPT:-}"
# Distinct exit code so an operator can tell "the backfill itself failed" (the
# python exit code) from "the backfill ran but the re-baseline is incomplete".
SPAN_FAIL_EXIT=65
RECEIPT_CACHE_DIR="${RALPH_DISCOVERY_RECEIPT_CACHE_DIR:-$SPAN_CACHE_DIR}"
RECEIPT_OUTPUT="${RALPH_DISCOVERY_RECEIPT_OUTPUT:-$ENGINE_DIR/data/discovery_receipts/latest.json}"
RECEIPT_FAIL_EXIT=66

# Manual invocations do not get systemd's EnvironmentFile injection. Load only
# the three libpq settings needed by the coverage query from the engine .env;
# never source the whole file (it contains executable-looking credentials and
# other service settings), and never echo the values. Existing environment
# values win, which preserves systemd's configured service credentials.
read_env_value() {
    local key="$1" line value found=false
    [[ -f "$ENV_FILE" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${key}= ]] || continue
        value="${line#*=}"
        if [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
            value="${value:1:${#value}-2}"
        elif [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]]; then
            value="${value:1:${#value}-2}"
        fi
        found=true
    done < "$ENV_FILE"
    [[ "$found" == "true" ]] || return 1
    printf '%s' "$value"
}

load_env_value_if_unset() {
    local key="$1" value
    [[ -v "$key" ]] && return 0
    if value="$(read_env_value "$key")"; then
        printf -v "$key" '%s' "$value"
        export "$key"
    fi
}

load_env_value_if_unset POSTGRES_USER
load_env_value_if_unset POSTGRES_PASSWORD
load_env_value_if_unset POSTGRES_DB

# Prevent concurrent runs (e.g. crontab + systemd timer both firing at 22:30).
# The lock is released automatically when the script exits (fd 9 closes).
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

# Actionable-failure alerts go out at WARNING or above and do NOT swallow the
# delivery status: INFO/DIGEST map to DeliveryAction.BATCH, there is no batch
# drain, and a `>/dev/null 2>&1 || true` failure alert re-creates the silence
# this whole issue is about (CLAUDE.md alerting rule, gotchas #104-105, #1341 AC1).
send_telegram_alert() {
    local msg="$1" severity="${2:-CRITICAL}" alert_type="${3:-sunday_ibkr_backfill_failed}" rc=0
    if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: Telegram credentials missing — ${alert_type} alert NOT delivered" >&2
        return 0
    fi
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type "$alert_type" --subject ibkr_backfill --severity "$severity" \
        --source scripts/sunday-ibkr-backfill.sh --message "$msg" \
        --parse-mode HTML --timeout 20 || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: ${alert_type} alert delivery FAILED (notify.sh rc=$rc)" >&2
    fi
    return 0
}

# Issue #1341 AC4 — assert every ACTIVE instrument's stitched parquet spans at
# least SPAN_MIN_DAYS after a nominally successful re-baseline. Returns 0 when
# every active symbol clears the floor, 1 otherwise. It also returns 1 when the
# gate CANNOT be evaluated (no symbol list, no interpreter, unreadable cache):
# an unevaluatable coverage gate that returns success is the same silent
# fail-open the issue was filed for.
assert_cache_span_floor() {
    local symbols query_exit=0 python_bin inspection inspect_exit=0 detail

    query_exit=0
    symbols="$(PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD:-}}" "$SPAN_PSQL" -h 127.0.0.1 \
        -U "${POSTGRES_USER:-ralph}" -d "${POSTGRES_DB:-ralph}" -tAc \
        "SELECT DISTINCT symbol FROM instruments WHERE active = true ORDER BY symbol")" || query_exit=$?
    if [[ "$query_exit" -ne 0 || -z "${symbols//[[:space:]]/}" ]]; then
        send_telegram_alert "⚠️ <b>Sunday IBKR Backfill: COVERAGE GATE UNEVALUATED</b>
The backfill exited 0 but the active-instrument query failed (exit=${query_exit}) or returned no rows.
Per-symbol coverage is therefore UNVERIFIED — treat this run as NOT a confirmed re-baseline." \
            WARNING sunday_ibkr_backfill_coverage_unevaluated
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: coverage gate unevaluated — active-instrument query failed (exit=$query_exit)" >&2
        return 1
    fi

    local -a symbol_args=()
    while IFS= read -r sym; do
        [[ -n "${sym//[[:space:]]/}" ]] && symbol_args+=("$sym")
    done <<<"$symbols"
    ACTIVE_SYMBOLS="$symbols"

    if [[ -x "$SPAN_PYTHON" ]]; then
        python_bin="$SPAN_PYTHON"
    elif command -v python3 >/dev/null 2>&1; then
        python_bin="python3"
    else
        send_telegram_alert "⚠️ <b>Sunday IBKR Backfill: COVERAGE GATE UNEVALUATED</b>
No usable interpreter (${SPAN_PYTHON} not executable, python3 absent).
Per-symbol coverage is UNVERIFIED — treat this run as NOT a confirmed re-baseline." \
            WARNING sunday_ibkr_backfill_coverage_unevaluated
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: coverage gate unevaluated — no interpreter" >&2
        return 1
    fi

    inspect_exit=0
    inspection="$("$python_bin" - "$SPAN_CACHE_DIR" "$SPAN_MIN_DAYS" "$SPAN_EXEMPT" "${symbol_args[@]}" <<'PY'
import sys
from pathlib import Path

import pandas as pd

cache_dir = Path(sys.argv[1])
min_span_days = float(sys.argv[2])
exempt = {s.strip() for s in sys.argv[3].split(",") if s.strip()}
symbols = sorted(set(sys.argv[4:]) - exempt)

short = []
checked = 0
for symbol in symbols:
    path = cache_dir / f"{symbol}_stitched.parquet"
    if not path.is_file():
        short.append(f"{symbol}:missing")
        continue
    try:
        frame = pd.read_parquet(path, columns=[])
        if len(frame.index) == 0:
            raise ValueError("empty")
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        span_days = (index.max() - index.min()).total_seconds() / 86400
    except Exception as exc:  # unreadable is as bad as short — never pass it
        short.append(f"{symbol}:unreadable={type(exc).__name__}")
        continue
    checked += 1
    if span_days < min_span_days:
        short.append(f"{symbol}:span={span_days:.1f}d<{min_span_days:g}d")

print(f"CHECKED|{checked}")
print(f"SHORT|{';'.join(short)}")
raise SystemExit(1 if short else 0)
PY
)" || inspect_exit=$?

    detail="$(printf '%s\n' "$inspection" | sed -n 's/^SHORT|//p' | head -1)"

    if [[ "$inspect_exit" -eq 0 ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') coverage gate PASSED: every active instrument spans >= ${SPAN_MIN_DAYS}d" >> "$LOG_FILE"
        return 0
    fi

    if [[ -z "$detail" ]]; then
        send_telegram_alert "⚠️ <b>Sunday IBKR Backfill: COVERAGE GATE UNEVALUATED</b>
The parquet inspection exited ${inspect_exit} without structured detail (interpreter: ${python_bin}, cache: ${SPAN_CACHE_DIR}).
Per-symbol coverage is UNVERIFIED — treat this run as NOT a confirmed re-baseline." \
            WARNING sunday_ibkr_backfill_coverage_unevaluated
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: coverage gate unevaluated — inspection exit=$inspect_exit, no detail" >&2
        return 1
    fi

    local escaped
    escaped="$(printf '%s' "$detail" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')"
    send_telegram_alert "⚠️ <b>Sunday IBKR Backfill: PARTIAL RE-BASELINE</b>
The backfill exited 0 but these ACTIVE instruments are still below the ${SPAN_MIN_DAYS}d coverage floor:
<pre>${escaped}</pre>
Winners on these symbols are being scored against a short history. Do NOT treat this run as a completed re-baseline." \
        WARNING sunday_ibkr_backfill_partial_rebaseline
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') coverage gate FAILED: $detail" >> "$LOG_FILE"
    echo "ralph-sunday-ibkr-backfill coverage gate FAILED (floor ${SPAN_MIN_DAYS}d): $detail" >&2
    return 1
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
# The discovery-host data-ready sync pauses/restores an active ralph-engine
# after validating the receipt. This live-host wrapper must not use
# --restart-engine: that would target the wrong host and can leave the split
# architecture stale.
# python3 -u: unbuffered output so logs appear in real-time through any pipeline.
EXIT_CODE=0
python3 -u "$SCRIPT_DIR/ibkr_backfill.py" \
    --wait-for-gateway \
    --days 365 \
    --reenable "ZS,ZC,6S" \
    >> "$LOG_FILE" 2>&1 || EXIT_CODE=$?

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

if [ "$EXIT_CODE" -eq 0 ]; then
    # AC4: the coverage gate runs BEFORE the COMPLETED alert so a partial
    # re-baseline is never announced as a success. A gate failure downgrades the
    # run to $SPAN_FAIL_EXIT, which fails the systemd unit and therefore also
    # trips the ExecStopPost observer — two independent signals, not one.
    SPAN_OK=0
    assert_cache_span_floor || SPAN_OK=$?
    if [ "$SPAN_OK" -eq 0 ]; then
        # Coverage proves span, but discovery also needs a stable content
        # identity for the exact cache generation. Publish it before claiming
        # completion; a receipt failure is a failed backfill outcome.
        RECEIPT_CODE=0
        RECEIPT_ARGS=(
            --cache-dir "$RECEIPT_CACHE_DIR"
            --output "$RECEIPT_OUTPUT"
            --producer sunday-ibkr-backfill
            --producer-run-id "$START_TS"
        )
        RECEIPT_SYMBOLS_RAW="${RALPH_DISCOVERY_RECEIPT_EXPECTED_SYMBOLS:-${ACTIVE_SYMBOLS:-}}"
        while IFS= read -r RECEIPT_SYMBOL; do
            [[ -n "${RECEIPT_SYMBOL//[[:space:]]/}" ]] && RECEIPT_ARGS+=(--expected-symbol "$RECEIPT_SYMBOL")
        done < <(printf '%s\n' "$RECEIPT_SYMBOLS_RAW" | tr ',' '\n')
        if [[ "${#RECEIPT_ARGS[@]}" -eq 8 ]]; then
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: active-symbol receipt gate returned no usable symbols" >> "$LOG_FILE"
            RECEIPT_CODE=67
        else
            python3 -u "$SCRIPT_DIR/discovery_data_receipt.py" "${RECEIPT_ARGS[@]}" \
                >> "$LOG_FILE" 2>&1 || RECEIPT_CODE=$?
        fi
        if [ "$RECEIPT_CODE" -eq 0 ]; then
            echo "$END_TS Backfill completed successfully" >> "$LOG_FILE"
            send_telegram "✅ <b>Sunday IBKR Backfill: COMPLETED</b>
Started: ${START_TS}
Finished: ${END_TS}
Log: ${LOG_FILE}"
        else
            echo "$END_TS Backfill receipt FAILED with exit code $RECEIPT_CODE" >> "$LOG_FILE"
            send_telegram_alert "❌ <b>Sunday IBKR Backfill: RECEIPT FAILED</b>
The backfill and coverage floor passed, but the immutable discovery data receipt could not be published (exit ${RECEIPT_CODE}).
Treat this run as NOT data-ready. Log: ${LOG_FILE}" CRITICAL sunday_ibkr_backfill_receipt_failed
            EXIT_CODE="$RECEIPT_FAIL_EXIT"
        fi
    else
        echo "$END_TS Backfill exited 0 but the ${SPAN_MIN_DAYS}d coverage gate FAILED" >> "$LOG_FILE"
        EXIT_CODE="$SPAN_FAIL_EXIT"
    fi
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
    # CRITICAL, not INFO: this is the alert whose absence let three consecutive
    # failures pass unnoticed (#1341 AC1). It also no longer swallows its own
    # delivery status.
    send_telegram_alert "❌ <b>Sunday IBKR Backfill: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>" CRITICAL sunday_ibkr_backfill_failed
fi

exit "$EXIT_CODE"
