#!/usr/bin/env bash
# =============================================================================
# copy_trade_silent_check.sh
#
# Cron wrapper for check_copy_trade_silent.ts (issue #327). Daily 06:45 MT.
#
# Detects prop_farm_accounts that should be receiving copy-trade fills but
# aren't (BX103090-04 was silent for 6 days before the issue was filed; this
# watchdog would have caught it on day 2).
#
# Hardening:
#   - gotcha #81 EXIT_CODE pattern (`set -e + EXIT_CODE=$?` is silently broken;
#     use `EXIT_CODE=0; cmd || EXIT_CODE=$?` so non-zero exits are captured
#     instead of aborting the script before the FAILED Telegram alert fires).
#   - STARTING Telegram line on every run (silence is diagnostic per gotcha #81).
#   - FAILED Telegram line on non-zero exit.
#   - HTTP-status-aware send_tg() (per `feedback_curl_silent_telegram_failure.md`)
#     so placeholder/wrong creds surface in journalctl instead of silently
#     reporting OK.
#
# Sibling pattern: scripts/forward-test-weekly-digest-wrapper.sh.
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Bun resolution — wrapper runs on dora (cron path: dora's installer puts bun at
# /home/administrator/.bun/bin/bun) AND on Mac (dora-cc gateway path: /Users/jdrolls/.bun/bin/bun).
# Honor an explicit override first, then walk a candidate list, then fall back
# to PATH lookup. Failure exits non-zero so the FAILED Telegram alert fires.
if [[ -z "${BUN_BIN:-}" ]]; then
    for candidate in \
        "${HOME}/.bun/bin/bun" \
        "/home/administrator/.bun/bin/bun" \
        "/Users/jdrolls/.bun/bin/bun" \
        "/usr/local/bin/bun"; do
        if [[ -x "${candidate}" ]]; then
            BUN_BIN="${candidate}"
            break
        fi
    done
fi
if [[ -z "${BUN_BIN:-}" ]] && command -v bun >/dev/null 2>&1; then
    BUN_BIN="$(command -v bun)"
fi
if [[ -z "${BUN_BIN:-}" ]] || [[ ! -x "${BUN_BIN}" ]]; then
    echo "[copy-trade-silent-check] ERROR: bun binary not found (set BUN_BIN env var to override)" >&2
    exit 3
fi

# Source .env if present and Telegram creds not already in environment. The
# DORA cron path inherits env from the gateway; the dora interactive path
# may not. Either way, never overwrite a value already set in the calling env.
ENV_FILE="${PROJECT_ROOT}/.env"
if [[ -f "${ENV_FILE}" ]] && { [[ -z "${TELEGRAM_BOT_TOKEN}" ]] || [[ -z "${TELEGRAM_CHAT_ID}" ]]; }; then
    if [[ -z "${TELEGRAM_BOT_TOKEN}" ]]; then
        TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "${ENV_FILE}" 2>/dev/null | cut -d= -f2- || true)
    fi
    if [[ -z "${TELEGRAM_CHAT_ID}" ]]; then
        TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "${ENV_FILE}" 2>/dev/null | cut -d= -f2- || true)
    fi
fi

# send_tg — distinguish 4 failure modes (no creds vs garbage creds vs rate-limit
# vs network). Without HTTP-status-aware branching, a placeholder
# TELEGRAM_BOT_TOKEN like "your_bot_token_here" returns 401 from Telegram and
# the wrapper silently reports OK — operator never learns the watchdog is mute.
send_tg() {
    if [[ -z "${TELEGRAM_BOT_TOKEN}" ]] || [[ "${TELEGRAM_BOT_TOKEN}" = "your_bot_token_here" ]]; then
        echo "[copy-trade-silent-check] WARN: TELEGRAM_BOT_TOKEN empty or placeholder — Telegram silenced (FU-2026-05-DORA-TELEGRAM-CREDS)" >&2
        return 0
    fi
    if [[ -z "${TELEGRAM_CHAT_ID}" ]] || [[ "${TELEGRAM_CHAT_ID}" = "your_chat_id_here" ]]; then
        echo "[copy-trade-silent-check] WARN: TELEGRAM_CHAT_ID empty or placeholder — Telegram silenced" >&2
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
            echo "[copy-trade-silent-check] ERROR: Telegram POST network failure (curl exit non-zero)" >&2
            ;;
        401|403)
            echo "[copy-trade-silent-check] ERROR: Telegram POST ${http_status} — credential rejected (token wrong or chat_id mismatch)" >&2
            ;;
        429)
            echo "[copy-trade-silent-check] ERROR: Telegram POST 429 — rate limited" >&2
            ;;
        *)
            echo "[copy-trade-silent-check] ERROR: Telegram POST status ${http_status}" >&2
            ;;
    esac
}

# STARTING ping removed 2026-05-29 to cut daily Telegram noise; only a real
# silent-divergence finding or a FAILED exit reaches Telegram now.

# gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts the script before
# capture. Use the `|| EXIT_CODE=$?` fallback pattern so a non-zero exit is
# captured into EXIT_CODE rather than terminating the script silently.
export TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/check_copy_trade_silent.ts" \
    || EXIT_CODE=$?

if [[ "${EXIT_CODE}" -ne 0 ]]; then
    send_tg "🚨 copy-trade-silent-check FAILED (exit=${EXIT_CODE}) — investigate journalctl --user -u copy-trade-silent-check (or rerun bash scripts/copy_trade_silent_check.sh)"
    exit "${EXIT_CODE}"
fi

# Successful runs are silent at the wrapper layer; the TS script itself emits
# the user-facing Telegram message if any silent followers were detected.
exit 0
