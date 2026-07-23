#!/bin/bash
# Active-instrument parquet coverage watchdog (issues #223, #1199).
#
# Every active symbol is authoritative: one globally fresh file cannot hide a
# thin, stale-ended, missing, or unreadable sibling cache. Alerts are deduped by
# the complete unhealthy-symbol fingerprint and state is consumed only after a
# confirmed Telegram delivery.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
CACHE_DIR="${RALPH_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
STATE_FILE="${RALPH_WATCHDOG_STATE_FILE:-$STATE_DIR/backfill-silent-alerted-at}"
PSQL="${RALPH_WATCHDOG_PSQL:-psql}"
PYTHON="${RALPH_WATCHDOG_PYTHON:-$ENGINE_DIR/.venv/bin/python}"
MIN_SPAN_DAYS="${RALPH_MIN_SPAN_DAYS:-300}"
MAX_DATA_END_AGE_DAYS="${RALPH_MAX_DATA_END_AGE_DAYS:-3}"

mkdir -p "$STATE_DIR" || {
    exit_code=$?
    echo "FATAL: cannot create state dir $STATE_DIR (exit=$exit_code)" >&2
    exit "$exit_code"
}

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)"
fi
if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
    echo "FATAL: Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog" >&2
    exit 1
fi

send_telegram() {
    local msg="$1"
    local http_code curl_exit=0
    http_code="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" --max-time 30 2>/dev/null)" || curl_exit=$?
    if [[ "$curl_exit" -ne 0 ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog ERROR: curl exit=$curl_exit — alert NOT delivered" >&2
        return 1
    fi
    if [[ "$http_code" != "200" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog ERROR: Telegram HTTP $http_code — alert NOT delivered" >&2
        return 1
    fi
}
html_escape() {
    local escaped="$1"
    escaped="${escaped//&/&amp;}"
    escaped="${escaped//</&lt;}"
    escaped="${escaped//>/&gt;}"
    printf '%s' "$escaped"
}

ACTIVE_SQL="SELECT DISTINCT symbol FROM instruments WHERE active = true ORDER BY symbol"
ACTIVE_SYMBOLS=""
QUERY_EXIT=0
ACTIVE_SYMBOLS="$(PGPASSWORD="${PGPASSWORD:-ralph}" "$PSQL" -h localhost -U ralph -d ralph -tAc "$ACTIVE_SQL")" || QUERY_EXIT=$?
if [[ "$QUERY_EXIT" -ne 0 || -z "${ACTIVE_SYMBOLS//[[:space:]]/}" ]]; then
    echo "FATAL: active-instrument query failed or returned no symbols (exit=$QUERY_EXIT)" >&2
    exit 1
fi
ACTIVE_ARGS=()
while IFS= read -r symbol; do
    [[ -n "$symbol" ]] && ACTIVE_ARGS+=("$symbol")
done <<<"$ACTIVE_SYMBOLS"

INSPECTION=""
INSPECT_EXIT=0
INSPECTION="$("$PYTHON" - "$CACHE_DIR" "$MIN_SPAN_DAYS" "$MAX_DATA_END_AGE_DAYS" "${ACTIVE_ARGS[@]}" <<'PY'
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

cache_dir = Path(sys.argv[1])
min_span_days = float(sys.argv[2])
max_end_age_days = float(sys.argv[3])
symbols = sorted(set(sys.argv[4:]))
now = datetime.now(timezone.utc)
unhealthy = []
identities = []

for symbol in symbols:
    path = cache_dir / f"{symbol}_stitched.parquet"
    if not path.is_file():
        unhealthy.append(f"{symbol}:missing")
        identities.append(f"{symbol}:missing")
        continue
    try:
        frame = pd.read_parquet(path, columns=[])
        if len(frame.index) == 0:
            raise ValueError("empty")
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        data_start = index.min().to_pydatetime()
        data_end = index.max().to_pydatetime()
        span_days = (data_end - data_start).total_seconds() / 86400
        end_age_days = (now - data_end).total_seconds() / 86400
    except Exception as exc:
        unhealthy.append(f"{symbol}:unreadable={type(exc).__name__}")
        identities.append(f"{symbol}:unreadable")
        continue
    problems = []
    if span_days < min_span_days:
        problems.append(f"span={span_days:.1f}d<{min_span_days:g}d")
        identities.append(f"{symbol}:thin")
    if end_age_days > max_end_age_days:
        problems.append(f"end_age={end_age_days:.1f}d>{max_end_age_days:g}d")
        identities.append(f"{symbol}:stale_end")
    if problems:
        unhealthy.append(f"{symbol}:" + ",".join(problems))

detail = ";".join(unhealthy)
identity = ";".join(identities)
fingerprint = hashlib.sha256(identity.encode()).hexdigest() if identity else ""
print(f"FINGERPRINT|{fingerprint}")
print(f"DETAIL|{detail}")
raise SystemExit(1 if unhealthy else 0)
PY
)" || INSPECT_EXIT=$?

FINGERPRINT="$(printf '%s\n' "$INSPECTION" | sed -n 's/^FINGERPRINT|//p' | head -1)"
DETAIL="$(printf '%s\n' "$INSPECTION" | sed -n 's/^DETAIL|//p' | head -1)"
if [[ "$INSPECT_EXIT" -eq 0 ]]; then
    if [[ -f "$STATE_FILE" ]]; then
        rm -f "$STATE_FILE"
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: all active-symbol caches healthy; cleared outage state."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: all active-symbol caches healthy."
    fi
    exit 0
fi
if [[ -z "$FINGERPRINT" || -z "$DETAIL" ]]; then
    echo "FATAL: parquet inspection failed without structured unhealthy detail" >&2
    exit 1
fi

if [[ -f "$STATE_FILE" && "$(cat "$STATE_FILE" 2>/dev/null || true)" == "$FINGERPRINT" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: unchanged active-symbol outage suppressed ($DETAIL)."
    exit 0
fi

MSG="🚨 <b>Active Instrument Cache Unhealthy</b>%0A"
MSG="${MSG}<pre>$(html_escape "$DETAIL")</pre>%0A"
MSG="${MSG}Required: span ≥${MIN_SPAN_DAYS}d and data end ≤${MAX_DATA_END_AGE_DAYS}d old for every active instrument."
if send_telegram "$MSG"; then
    printf '%s\n' "$FINGERPRINT" >"$STATE_FILE"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRED: $DETAIL"
else
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRE-FAILED: alert delivery failed; state unchanged so next run retries." >&2
fi

exit 0
