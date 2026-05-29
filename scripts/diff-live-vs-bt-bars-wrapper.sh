#!/usr/bin/env bash
# =============================================================================
# diff-live-vs-bt-bars-wrapper.sh
#
# Cron wrapper for scripts/diff_live_vs_bt_bars.py (issue #309 follow-up).
# Runs after market close to diff today's live_bars rows against the
# backtest parquet cache, write a Markdown report, and post a Telegram
# summary when drift is detected.
#
# Hardened with the same pattern as forward-test-weekly-digest-wrapper.sh:
#   - gotcha #81 EXIT_CODE pattern (`set -e + EXIT_CODE=$?` is silently
#     broken; use `EXIT_CODE=0; cmd || EXIT_CODE=$?`).
#   - STARTING Telegram line on every run (silence is diagnostic).
#   - FAILED Telegram line on non-zero exit.
#   - send_tg() captures HTTP status via curl -w so placeholder credentials
#     and rate limits do not silently swallow alerts
#     (feedback_curl_silent_telegram_failure).
#
# Source issue: GitHub #309 (H3 confirmed at 1m + 15m EMA layers).
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PY_BIN="${PY_BIN:-${PROJECT_ROOT}/engine/.venv/bin/python}"

# Load engine .env if present (DATABASE_URL / POSTGRES_* / TELEGRAM_* live there).
if [ -f "${PROJECT_ROOT}/.env" ]; then
    set -a
    # shellcheck source=/dev/null
    . "${PROJECT_ROOT}/.env"
    set +a
fi

send_tg() {
    if [ -z "${TELEGRAM_BOT_TOKEN}" ] || [ "${TELEGRAM_BOT_TOKEN}" = "your_bot_token_here" ]; then
        echo "[diff-live-vs-bt-bars] WARN: TELEGRAM_BOT_TOKEN empty or placeholder — Telegram silenced" >&2
        return 0
    fi
    if [ -z "${TELEGRAM_CHAT_ID}" ] || [ "${TELEGRAM_CHAT_ID}" = "your_chat_id_here" ]; then
        echo "[diff-live-vs-bt-bars] WARN: TELEGRAM_CHAT_ID empty or placeholder — Telegram silenced" >&2
        return 0
    fi
    local http_status
    http_status="$(curl -s -o /dev/null -w '%{http_code}' \
        -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=$1" \
        || echo "000")"
    case "${http_status}" in
        2*)
            : # success
            ;;
        000)
            echo "[diff-live-vs-bt-bars] ERROR: Telegram POST network failure (curl exit non-zero)" >&2
            ;;
        401|403)
            echo "[diff-live-vs-bt-bars] ERROR: Telegram POST ${http_status} — credential rejected" >&2
            ;;
        429)
            echo "[diff-live-vs-bt-bars] ERROR: Telegram POST 429 — rate limited" >&2
            ;;
        *)
            echo "[diff-live-vs-bt-bars] ERROR: Telegram POST status ${http_status}" >&2
            ;;
    esac
}

# Pick the Python binary: prefer the engine venv (has sqlalchemy + pandas),
# fall back to system python3.
if [ ! -x "${PY_BIN}" ]; then
    PY_BIN="$(command -v python3 || true)"
fi
if [ -z "${PY_BIN}" ] || [ ! -x "${PY_BIN}" ]; then
    send_tg "🚨 diff-live-vs-bt-bars FAILED: no usable python3 binary"
    echo "[diff-live-vs-bt-bars] ERROR: no python3 binary" >&2
    exit 2
fi

# The diff script itself emits a focused Telegram message ONLY when drift
# is detected (via --telegram). The wrapper layer is silent on start and on
# success — only a non-zero exit emits a FAILED Telegram line.
# NOTE: the per-run STARTING ping was removed 2026-05-29 to cut daily Telegram
# noise. This trades away gotcha #81's "timer never fired at all" detection;
# add a separate liveness check if that safety is needed back.
"${PY_BIN}" "${PROJECT_ROOT}/scripts/diff_live_vs_bt_bars.py" --telegram \
    || EXIT_CODE=$?

# Exit code 3 = "live_bars empty for today" (weekends, market holidays,
# IBKR feed outages). NOT a failure — the script wrote a stub report and
# the operator gets daily breadcrumb continuity.
if [ "${EXIT_CODE}" -eq 3 ]; then
    echo "[diff-live-vs-bt-bars] live_bars empty for today (exit 3) — treating as benign skip" >&2
    exit 0
fi

if [ "${EXIT_CODE}" -ne 0 ]; then
    send_tg "🚨 diff-live-vs-bt-bars FAILED (exit=${EXIT_CODE}) — investigate journalctl"
    exit "${EXIT_CODE}"
fi

exit 0
