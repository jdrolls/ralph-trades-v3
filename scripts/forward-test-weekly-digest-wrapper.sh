#!/usr/bin/env bash
# =============================================================================
# forward-test-weekly-digest-wrapper.sh
#
# F7 of the Forward-Test Pipeline (PRD §7.8).
# Wraps `bun scripts/forward_test_weekly_digest.ts` for systemd execution.
#
# Same hardening as F3's forward-test-bench-refresh-wrapper.sh:
#   - gotcha #81 EXIT_CODE pattern (`set -e + EXIT_CODE=$?` is silently broken;
#     use `EXIT_CODE=0; cmd || EXIT_CODE=$?` so non-zero exits are captured
#     instead of aborting the script before the FAILED Telegram alert fires).
#   - STARTING Telegram line on every run (silence is diagnostic — four
#     consecutive Sunday cron silent-failures, gotcha #81, motivated this).
#   - FAILED Telegram line on non-zero exit (ISC-91 — silent cron failure
#     is the worst mode per design ISA + feedback memo).
#
# Source spec: docs/forward-testing/PRD.md §7.8
# Source ISA:  ~/.claude/PAI/MEMORY/WORK/20260515-f4-through-f7-finishline/ISA.md
#              ISCs ISC-88..ISC-92 + ISC-103..ISC-104.
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
# Resolve bun: an explicit BUN_BIN (unit EnvironmentFile / .env) wins; otherwise
# fall back to the first `bun` on PATH. The old hardcoded default was dora's home
# (/home/administrator/.bun/bin/bun), which does not exist on ralph-discovery where
# bun lives at /root/.bun/bin/bun — so this unit exited 127 every fire after the
# dora cutover (same #867 bug fixed in forward-test-bench-refresh-wrapper.sh; this
# sibling was missed, issue #882). `|| true` keeps `command -v` from tripping
# `set -e` when bun is absent; the fail-loud guard below (after send_tg is
# defined) reports it instead of a bare 127.
BUN_BIN="${BUN_BIN:-$(command -v bun || true)}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# R6 Cato MEDIUM 2 hot-fix (2026-05-15):
# Distinguish 4 failure modes (no creds vs garbage creds vs rate-limit vs network).
# Without this, a placeholder TELEGRAM_BOT_TOKEN like "your_bot_token_here"
# returns 401 from Telegram and the wrapper silently reports OK — the
# operator never learns that F7 is broken on dora until they go looking.
# Captures HTTP status via curl -w; logs non-2xx to stderr (wrapper continues
# so STARTING/FAILED flow still works; observability layer becomes journalctl).
send_tg() {
    if [ -z "${TELEGRAM_BOT_TOKEN}" ] || [ "${TELEGRAM_BOT_TOKEN}" = "your_bot_token_here" ]; then
        echo "[forward-test-weekly-digest] WARN: TELEGRAM_BOT_TOKEN empty or placeholder — Telegram silenced (FU-2026-05-DORA-TELEGRAM-CREDS)" >&2
        return 0
    fi
    if [ -z "${TELEGRAM_CHAT_ID}" ] || [ "${TELEGRAM_CHAT_ID}" = "your_chat_id_here" ]; then
        echo "[forward-test-weekly-digest] WARN: TELEGRAM_CHAT_ID empty or placeholder — Telegram silenced" >&2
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
            echo "[forward-test-weekly-digest] ERROR: Telegram POST network failure (curl exit non-zero)" >&2
            ;;
        401|403)
            echo "[forward-test-weekly-digest] ERROR: Telegram POST ${http_status} — credential rejected (token wrong or chat_id mismatch)" >&2
            ;;
        429)
            echo "[forward-test-weekly-digest] ERROR: Telegram POST 429 — rate limited" >&2
            ;;
        *)
            echo "[forward-test-weekly-digest] ERROR: Telegram POST status ${http_status}" >&2
            ;;
    esac
}

# Fail loud if bun could not be resolved (issue #882, sibling of #867). The old
# hardcoded /home/administrator/.bun/bin/bun exited 127 with no actionable signal
# on ralph-discovery. Name the host and the missing binary so the failure is
# self-explaining instead of a bare 127. Placed after send_tg is defined so the
# abort can reach Telegram.
if [ -z "${BUN_BIN}" ] || [ ! -x "${BUN_BIN}" ]; then
    _host="$(hostname 2>/dev/null || echo unknown-host)"
    _msg="🚨 forward-test-weekly-digest ABORTED on ${_host}: bun not found (BUN_BIN='${BUN_BIN}' unset/not-executable and no 'bun' on PATH). Install bun or set BUN_BIN in the unit EnvironmentFile (.env)."
    send_tg "${_msg}"
    echo "${_msg}" >&2
    exit 127
fi

send_tg "🪑 forward-test-weekly-digest STARTING ($(date -u +%Y-%m-%dT%H:%M:%SZ))"

# Gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts the script before
# capture. Use the `|| EXIT_CODE=$?` fallback pattern so a non-zero exit is
# captured into EXIT_CODE rather than terminating the script silently.
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/forward_test_weekly_digest.ts" \
    || EXIT_CODE=$?

if [ "${EXIT_CODE}" -ne 0 ]; then
    send_tg "🚨 forward-test-weekly-digest FAILED (exit=${EXIT_CODE}) — investigate journalctl --user -u forward-test-weekly-digest"
    exit "${EXIT_CODE}"
fi

# Successful runs are silent at the wrapper layer; the digest itself emits
# the single user-facing Telegram message (see forward_test_weekly_digest.ts
# postTelegram() call site).
exit 0
