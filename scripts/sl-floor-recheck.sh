#!/usr/bin/env bash
# =============================================================================
# sl-floor-recheck.sh
#
# Wrapper for scripts/recheck_sl_floor.ts. Closes issues #1460 and #1465.
# Fires daily at 23:45 UTC, after ralph-winner-reeval's 23:30 UTC run.
#
# Hardening:
#   - gotcha #81 EXIT_CODE pattern (`set -e` + `cmd; EXIT_CODE=$?` is silently
#     broken; use `EXIT_CODE=0; cmd || EXIT_CODE=$?` so non-zero exits are
#     captured and alerted rather than aborting before the notification).
#   - Alerts go only through notify.sh, the Telegram delivery chokepoint.
#   - A successful response is parsed and validated before its transition counts
#     are trusted; only newly failing winners warrant an exception alert.
# =============================================================================
set -euo pipefail

EXIT_CODE=0
PARSE_EXIT=0
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PATH="$HOME/.bun/bin:$PATH"

notify_warning() {
    local type="$1"
    local message="$2"

    if ! "${SCRIPT_DIR}/notify.sh" \
        --type "$type" \
        --subject "-" \
        --severity WARNING \
        --source "scripts/sl-floor-recheck.sh" \
        --message "$message" \
        --parse-mode none \
        --timeout 15; then
        echo "WARN: sl-floor-recheck notification was not delivered" >&2
    fi
}

# Gotcha #81: capture exit code via `|| EXIT_CODE=$?` (the `cmd; EXIT_CODE=$?`
# pattern aborts under `set -e` BEFORE the capture line and leaves EXIT_CODE=0).
OUTPUT="$(cd "${PROJECT_ROOT}" && bun scripts/recheck_sl_floor.ts)" \
    || EXIT_CODE=$?

if [[ "$EXIT_CODE" -ne 0 ]]; then
    notify_warning \
        "sl_floor_recheck_failed" \
        "sl-floor-recheck FAILED (exit=${EXIT_CODE}) — investigate: journalctl --user -u ralph-sl-floor-recheck -n 200"
    exit "$EXIT_CODE"
fi

# Validate the successful machine-readable response before acting on it. The TS
# script owns this contract; keeping the field list explicit prevents a malformed
# or partial response from being mistaken for a silent-success run.
COUNTS="$(printf '%s' "$OUTPUT" | bun -e '
const input = await Bun.stdin.text();
const result: unknown = JSON.parse(input);
if (typeof result !== "object" || result === null || Array.isArray(result)) {
  throw new Error("expected JSON object");
}
const fields = ["pass_to_fail", "fail_to_pass", "to_unknown", "from_unknown", "unchanged", "changed"] as const;
const counts = result as Record<string, unknown>;
for (const field of fields) {
  if (!Number.isSafeInteger(counts[field]) || (counts[field] as number) < 0) {
    throw new Error(`invalid ${field} count`);
  }
}
console.log(fields.map((field) => counts[field]).join(" "));
')" || PARSE_EXIT=$?

if [[ "$PARSE_EXIT" -ne 0 ]]; then
    notify_warning \
        "sl_floor_recheck_invalid_output" \
        "sl-floor-recheck returned invalid JSON counts — investigate: journalctl --user -u ralph-sl-floor-recheck -n 200"
    exit 1
fi

read -r PASS_TO_FAIL FAIL_TO_PASS TO_UNKNOWN FROM_UNKNOWN UNCHANGED CHANGED <<< "$COUNTS"

if [[ "$PASS_TO_FAIL" -gt 0 ]]; then
    notify_warning \
        "sl_floor_recheck_pass_to_fail" \
        "sl-floor-recheck found newly failing stop-loss floors: pass_to_fail=${PASS_TO_FAIL}, fail_to_pass=${FAIL_TO_PASS}, to_unknown=${TO_UNKNOWN}, from_unknown=${FROM_UNKNOWN}, unchanged=${UNCHANGED}, changed=${CHANGED}"
fi
