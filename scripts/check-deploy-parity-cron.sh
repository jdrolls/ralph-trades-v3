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

set -euo pipefail   # matches the canonical wrapper convention
                    # (`forward-test-bench-refresh-wrapper.sh:18`). Gotcha #81
                    # is satisfied by the `|| EXIT_CODE=$?` clauses below,
                    # not by removing `-e` globally — see PR #291 review F2.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARITY_SCRIPT="${SCRIPT_DIR}/check-deploy-parity.sh"

# Non-Telegram fallback alarm sentinel — silent-failure-hunter finding F1.
# When Telegram is unreachable and the wrapper hits exit 4, drop a sentinel
# file so a separate watcher (RalphUpgrade Phase 1a, Pulse) can surface
# "the alarm itself has been silent for N hours" without depending on the
# same channel the alarm uses. Mac-only path; falls back to /tmp on hosts
# without `~/Library`.
ALARM_DOWN_SENTINEL_DIR="${HOME}/Library/Logs"
[[ -d "$ALARM_DOWN_SENTINEL_DIR" ]] || ALARM_DOWN_SENTINEL_DIR="/tmp"
ALARM_DOWN_SENTINEL="${ALARM_DOWN_SENTINEL_DIR}/parity-check.alarm-down"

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

# ── Telegram post helper ───────────────────────────────────────────────────
# Delivery and response validation are centralized in notify.sh.
post_tg() {
  local text="$1" alert_type severity
  case "$text" in
    *" STARTING "*) alert_type="deploy_parity_starting"; severity="INFO" ;;
    *" OK — "*) alert_type="deploy_parity_ok"; severity="INFO" ;;
    *" HUNG "*) alert_type="deploy_parity_hung"; severity="CRITICAL" ;;
    *) alert_type="deploy_parity_failed"; severity="CRITICAL" ;;
  esac
  if ! TELEGRAM_BOT_TOKEN="$TG_TOKEN" TELEGRAM_CHAT_ID="$TG_CHAT" \
    "$SCRIPT_DIR/notify.sh" \
    --type "$alert_type" --subject - --severity "$severity" \
    --source scripts/check-deploy-parity-cron.sh --message "$text" \
    --parse-mode none --timeout 10; then
    echo "TELEGRAM_POST_FAILED text=${text:0:80}" >&2
    return 1
  fi

  return 0
}

# ── STARTING line (silence-is-diagnostic) ──────────────────────────────────
STARTED_AT="$(date '+%Y-%m-%d %H:%M %Z')"
if ! post_tg "🔍 [parity-check] STARTING ${STARTED_AT}"; then
  # If STARTING fails, the operator has no chance of seeing any subsequent
  # Telegram alerts either. Drop the fallback sentinel so a separate watcher
  # (Pulse, RalphUpgrade Phase 1a) can surface "the alarm itself is silent"
  # without depending on the same channel the alarm uses (review F1).
  printf '%s\n' "${STARTED_AT}: STARTING Telegram post failed (likely Telegram unreachable)" \
    > "$ALARM_DOWN_SENTINEL" || true
  echo "FATAL: STARTING Telegram post failed; Telegram likely unreachable; sentinel=$ALARM_DOWN_SENTINEL" >&2
  exit 4
fi

# Clear the fallback sentinel on every successful STARTING — if Telegram has
# recovered after a previous outage, the sentinel should not linger and
# trigger a false-positive in downstream watchers.
[[ -f "$ALARM_DOWN_SENTINEL" ]] && rm -f "$ALARM_DOWN_SENTINEL"

# ── Run the parity check (with hard timeout — review F2) ────────────────────
# Hard wall-clock cap on the entire parity run. 60s budget: 5 files × ssh
# (10s ConnectTimeout + ~10s post-connect hang detection) = 100s worst case;
# we set timeout to 90s to give margin while still capping launchctl
# overlap. `timeout` is in `coreutils` (GNU on dora) and `coreutils` from
# Homebrew on Mac. On macOS without `gtimeout`, fall back to `perl` -e alarm.
# Gotcha #81 pattern: `cmd || EXIT_CODE=$?`.
EXIT_CODE=0
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(timeout 90)
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(gtimeout 90)
else
  # Final fallback: perl-based timeout (always present on macOS).
  # `or exit(127)` mirrors timeout(1)/coreutils exit code on a missing or
  # non-executable target — without it, perl's `exec` returns false on
  # failure, falls through to end-of-script, and exits 0. Bash's `$(...)`
  # capture would then see exit-0, the `|| EXIT_CODE=$?` clause never
  # fires, EXIT_CODE stays at 0, and the wrapper would post a phantom
  # `✅ [parity-check] OK` to Telegram while PARITY_OUTPUT is empty —
  # the EXACT silent-failure class issue #290 was filed to prevent.
  # Verified post-merge by /ultrareview on PR #291 (bug_003).
  #
  # Production path note: launchd's default user-agent PATH
  # (`/usr/bin:/bin:/usr/sbin:/sbin`) excludes Homebrew's coreutils
  # location, so neither `timeout` nor `gtimeout` resolves and this
  # perl branch IS the active fallback under launchctl. Hence the
  # exit-code contract here must match the GNU `timeout` contract the
  # wrapper's downstream branches rely on.
  TIMEOUT_CMD=(perl -e 'alarm shift; exec(@ARGV) or exit(127)' 90)
fi
PARITY_OUTPUT="$("${TIMEOUT_CMD[@]}" "$PARITY_SCRIPT" 2>&1)" || EXIT_CODE=$?

if [[ $EXIT_CODE -eq 0 ]]; then
  # Quiet-success: a one-line ok. Daily noise stays low.
  post_tg "✅ [parity-check] OK — Mac↔dora parity verified at ${STARTED_AT}" || true
elif [[ $EXIT_CODE -eq 124 ]] || [[ $EXIT_CODE -eq 142 ]]; then
  # timeout(1) exits 124 when the command times out. perl's alarm exits 142
  # (128 + SIGALRM=14). Distinguish from a normal parity-fail so the operator
  # knows the alarm itself is the slow side, not dora drift.
  post_tg "🚨 [parity-check] HUNG exit=${EXIT_CODE} at ${STARTED_AT} — parity script exceeded 90s wall clock; dora likely unreachable or sshd slow." || true
else
  # Loud-failure: include the parity script's structured output so the
  # operator can act without ssh'ing in. Truncate to fit Telegram's 4096-char
  # text limit while leaving room for the prefix. Body is ASCII per parity
  # script's output contract (file paths + hex hashes), so byte-truncation
  # via `head -c` is safe from mid-codepoint cuts.
  short_output="$(printf '%s' "$PARITY_OUTPUT" | head -c 3500)"
  post_tg "🚨 [parity-check] FAILED exit=${EXIT_CODE} at ${STARTED_AT}
${short_output}" || true
fi

exit "$EXIT_CODE"
