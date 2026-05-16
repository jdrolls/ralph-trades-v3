#!/usr/bin/env bash
# =============================================================================
# schema-snapshot-refresh.sh
#
# Wrapper for scripts/schema-snapshot-refresh.ts. Closes issue #263
# (FU-2026-05-22-SCHEMA-SNAPSHOT-CRON). Fires every Sunday 04:00 UTC.
#
# Hardening:
#   - gotcha #81 EXIT_CODE pattern (`set -e` + `cmd; EXIT_CODE=$?` is silently
#     broken; use `EXIT_CODE=0; cmd || EXIT_CODE=$?` so non-zero exits are
#     captured instead of aborting before the FAILED Telegram fires).
#   - STARTING Telegram heartbeat on every run (silence is diagnostic — the
#     entire F3 cron Telegram path was silent for a week before
#     feedback_curl_silent_telegram_failure.md documented the pattern).
#   - HTTP-status-aware Telegram POSTs per feedback_curl_silent_telegram_failure.md
#     (NEVER `curl -s ... && echo OK` — curl exits 0 on 401/404/429/5xx).
#
# Exit codes inherited from the TS script:
#   0 — no drift (silent success)
#   1 — drift detected, Telegram alert sent inline by TS
#   2 — snapshot file missing/corrupt
#   3 — psql dump failed (ssh, auth, network)
#   4 — drift + Telegram POST failed (compound)
#   5 — uncaught exception
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
BUN_BIN="${BUN_BIN:-/home/administrator/.bun/bin/bun}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# ---------------------------------------------------------------------------
# send_tg — HTTP-status-aware Telegram POST.
#
# Critical pattern from feedback_curl_silent_telegram_failure.md (2026-05-15):
# `curl -s ... && echo OK` returns curl exit 0 on HTTP 401/404/429/5xx because
# the HTTP transaction completed. We must capture `%{http_code}` and branch.
#
# Returns 0 on 2xx, prints diagnostic + returns 1 on non-2xx (but does NOT
# abort the wrapper — Telegram failure is observable but not fatal to the
# main work the wrapper guards).
# ---------------------------------------------------------------------------
send_tg() {
    local text="$1"
    if [ -z "${TELEGRAM_BOT_TOKEN}" ] || [ -z "${TELEGRAM_CHAT_ID}" ]; then
        echo "WARN: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID empty — skipping Telegram POST" >&2
        return 1
    fi

    local http_status
    http_status="$(curl -s -o /dev/null -w '%{http_code}' \
        -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=${text}" \
        || echo "000")"

    case "${http_status}" in
        2*)
            return 0
            ;;
        000)
            echo "ERROR: Telegram POST network failure (curl could not connect)" >&2
            return 1
            ;;
        401|403)
            echo "ERROR: Telegram POST auth failed (status=${http_status}) — TELEGRAM_BOT_TOKEN rejected" >&2
            return 1
            ;;
        404)
            echo "ERROR: Telegram POST 404 — bot token wrong or chat_id missing" >&2
            return 1
            ;;
        429)
            echo "ERROR: Telegram POST rate-limited (429)" >&2
            return 1
            ;;
        *)
            echo "ERROR: Telegram POST returned HTTP ${http_status}" >&2
            return 1
            ;;
    esac
}

# STARTING heartbeat (silence is diagnostic).
if ! send_tg "🗂️  schema-snapshot-refresh STARTING ($(date -u +%Y-%m-%dT%H:%M:%SZ))"; then
    echo "WARN: STARTING heartbeat send_tg returned non-zero — continuing run anyway" >&2
fi

# Gotcha #81: capture exit code via `|| EXIT_CODE=$?` (the `cmd; EXIT_CODE=$?`
# pattern aborts under `set -e` BEFORE the capture line and leaves EXIT_CODE=0).
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/schema-snapshot-refresh.ts" \
    || EXIT_CODE=$?

case "${EXIT_CODE}" in
    0)
        # Silent success — no Telegram needed (STARTING already fired so silence
        # downstream is the success signal).
        exit 0
        ;;
    1)
        # Drift detected — TS script sent the Telegram alert inline. We still
        # exit non-zero so systemd marks the unit failed and the journal flags it.
        exit 1
        ;;
    2|3|4|5)
        send_tg "🚨 schema-snapshot-refresh FAILED (exit=${EXIT_CODE}) — investigate: journalctl --user -u ralph-schema-snapshot-refresh -n 200" \
            || echo "WARN: FAILED Telegram POST also failed — check journal manually" >&2
        exit "${EXIT_CODE}"
        ;;
    *)
        send_tg "🚨 schema-snapshot-refresh UNKNOWN-EXIT (exit=${EXIT_CODE}) — investigate journal" \
            || echo "WARN: FAILED Telegram POST also failed — check journal manually" >&2
        exit "${EXIT_CODE}"
        ;;
esac
