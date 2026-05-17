#!/usr/bin/env bash
# =============================================================================
# check-deploy-parity-cron.sh
#
# launchctl/cron wrapper around check-deploy-parity.sh. Posts STARTING and
# result lines to Telegram so silence on the operator side is itself a
# diagnostic signal (silent failure = production ran 3+ days stale before
# issue #290 was filed). See docs/DEPLOYMENT_PARITY.md for registration.
#
# Conventions followed (do NOT change without reading the linked memos):
#   1. Gotcha #81 — `set -e + EXIT_CODE=$?` silently drops captured non-zero
#      exits. Use `|| EXIT_CODE=$?` instead. NOT `set -e`.
#   2. feedback_curl_silent_telegram_failure.md — `curl -s ...` returns exit
#      0 on HTTP 401/404/429/5xx. Always capture `%{http_code}` and branch.
#   3. STARTING line fires unconditionally at the top so a missing STARTING
#      line in Telegram = the wrapper itself failed before it could speak.
# =============================================================================

set -uo pipefail   # intentional: NOT `-e` (gotcha #81)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARITY_SCRIPT="${SCRIPT_DIR}/check-deploy-parity.sh"

# ── Telegram credentials ───────────────────────────────────────────────────
# Mac convention (per /Users/jdrolls/live/config/dora/.env):
#   DORA_TELEGRAM_BOT_TOKEN   — bot token
#   TELEGRAM_CHAT_ID          — chat id
DORA_ENV="${DORA_ENV:-${HOME}/live/config/dora/.env}"
if [[ -f "$DORA_ENV" ]]; then
  # shellcheck disable=SC1090
  set -a; source "$DORA_ENV"; set +a
fi

# Allow alternate env-var names so the script also runs cleanly on dora-style
# hosts that set TELEGRAM_BOT_TOKEN directly via systemd EnvironmentFile.
TG_TOKEN="${DORA_TELEGRAM_BOT_TOKEN:-${TELEGRAM_BOT_TOKEN:-}}"
TG_CHAT="${TELEGRAM_CHAT_ID:-${DORA_TELEGRAM_CHAT_ID:-}}"

# Loud-assert. Missing creds is a P0 wrapper failure: nothing can alert.
if [[ -z "$TG_TOKEN" ]]; then
  echo "FATAL: DORA_TELEGRAM_BOT_TOKEN unset (looked in \$DORA_ENV=$DORA_ENV)" >&2
  exit 3
fi
if [[ -z "$TG_CHAT" ]]; then
  echo "FATAL: TELEGRAM_CHAT_ID unset (looked in \$DORA_ENV=$DORA_ENV)" >&2
  exit 3
fi

# ── Telegram post helper with HTTP-code branch ─────────────────────────────
# Captures the status code so silent HTTP 401/404/429/5xx do not mask failure
# (feedback_curl_silent_telegram_failure.md, F4-F7 + F3 cron incidents).
post_tg() {
  local text="$1"
  local http_code
  http_code="$(curl -s -o /dev/null -w '%{http_code}' \
    -X POST "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" \
    -d "chat_id=${TG_CHAT}" \
    --data-urlencode "text=${text}" \
    --max-time 10 \
    || echo "curl_failed")"
  if [[ "$http_code" != "200" ]]; then
    echo "TELEGRAM_POST_FAILED http_code=${http_code} text=${text:0:80}" >&2
    return 1
  fi
  return 0
}

# ── STARTING line (silence-is-diagnostic) ──────────────────────────────────
STARTED_AT="$(date '+%Y-%m-%d %H:%M %Z')"
if ! post_tg "🔍 [parity-check] STARTING ${STARTED_AT}"; then
  # If STARTING fails, the operator has no chance of seeing any subsequent
  # alerts either. Stderr captures it; cron's own mail (if configured) is
  # the only remaining channel.
  echo "FATAL: STARTING Telegram post failed; Telegram likely unreachable" >&2
  exit 4
fi

# ── Run the parity check ────────────────────────────────────────────────────
# Gotcha #81 pattern: `cmd || EXIT_CODE=$?`. Stdout is captured for the alert
# body. Stderr passes through to the cron log unfiltered for debugging.
EXIT_CODE=0
PARITY_OUTPUT="$("$PARITY_SCRIPT" 2>&1)" || EXIT_CODE=$?

if [[ $EXIT_CODE -eq 0 ]]; then
  # Quiet-success: a one-line ok. Daily noise stays low.
  post_tg "✅ [parity-check] OK — Mac↔dora parity verified at ${STARTED_AT}"
else
  # Loud-failure: include the parity script's structured output so the
  # operator can act without ssh'ing in. Truncate to fit Telegram's 4096-char
  # text limit while leaving room for the prefix.
  short_output="$(printf '%s' "$PARITY_OUTPUT" | head -c 3500)"
  post_tg "🚨 [parity-check] FAILED exit=${EXIT_CODE} at ${STARTED_AT}
${short_output}"
fi

exit "$EXIT_CODE"
