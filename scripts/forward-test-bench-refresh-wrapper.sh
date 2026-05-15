#!/usr/bin/env bash
# =============================================================================
# forward-test-bench-refresh-wrapper.sh
#
# PRECONDITION: scripts/refresh_bench.ts MUST exist and pass `bunx tsc --noEmit`
# before the systemd timer that calls this wrapper is enabled on dora. As of
# 2026-05-15, refresh_bench.ts has NOT shipped (Forge background scaffold
# blocked by codex rate limit until 2026-05-16 18:47). DO NOT run
# `systemctl --user enable forward-test-bench-refresh.timer` until F2 ships,
# type-checks clean, and dry-runs pass.
#
# Wraps `bun scripts/refresh_bench.ts full --emit-telegram` with:
#   - gotcha #81 EXIT_CODE pattern (set -e + EXIT_CODE=$? is silently broken)
#   - STARTING Telegram line on every run (silence is diagnostic)
#   - FAILED  Telegram line on non-zero exit (ISC-51 — silent cron failure
#     is the worst mode per design ISA + feedback memo)
# Source spec: docs/forward-testing/PRD.md §7.4
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
BUN_BIN="${BUN_BIN:-/home/administrator/.bun/bin/bun}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

send_tg() {
    [ -z "${TELEGRAM_BOT_TOKEN}" ] && return 0
    [ -z "${TELEGRAM_CHAT_ID}"  ] && return 0
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=$1" \
        >/dev/null || true
}

send_tg "🪑 forward-test-bench-refresh STARTING ($(date -u +%Y-%m-%dT%H:%M:%SZ))"

# Gotcha #81: under `set -e`, `cmd; EXIT_CODE=$?` aborts the script before
# capture. Use the `|| EXIT_CODE=$?` fallback pattern so a non-zero exit is
# captured into EXIT_CODE rather than terminating the script silently.
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/refresh_bench.ts" full --emit-telegram \
    || EXIT_CODE=$?

if [ "${EXIT_CODE}" -ne 0 ]; then
    send_tg "🚨 forward-test-bench-refresh FAILED (exit=${EXIT_CODE}) — investigate journalctl --user -u forward-test-bench-refresh"
    exit "${EXIT_CODE}"
fi

# Successful runs are silent unless refresh_bench.ts itself emits a digest.
exit 0
