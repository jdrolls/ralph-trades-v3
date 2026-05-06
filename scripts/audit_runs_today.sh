#!/usr/bin/env bash
# audit_runs_today.sh — Show recent pre/post-market check runs from the JSONL log.
#
# Issue #182: answers "did the post-market check run today?" in one file read.
#
# Usage:
#   audit_runs_today.sh [days_back=1]
#
# Reads $RALPH_AUDIT_LOG (default $HOME/live/ralph-trades-v3/logs/audit-runs.jsonl)
# and prints one human-readable line per run within the last <days_back> days,
# newest first. Exit 0 if at least one run is found, 1 if no runs found in the
# window or log missing.

set -euo pipefail

LOG_FILE="${RALPH_AUDIT_LOG:-$HOME/live/ralph-trades-v3/logs/audit-runs.jsonl}"
DAYS_BACK="${1:-1}"

if [ ! -f "$LOG_FILE" ]; then
  echo "audit_runs_today: no log at $LOG_FILE" >&2
  exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "audit_runs_today: jq required but not found in PATH" >&2
  exit 3
fi

# Compute cutoff in seconds-since-epoch UTC. Cross-platform date.
if date -u -v-1d +%s >/dev/null 2>&1; then
  CUTOFF_EPOCH="$(date -u -v-"${DAYS_BACK}"d +%s)"
else
  CUTOFF_EPOCH="$(date -u -d "${DAYS_BACK} days ago" +%s)"
fi

# jq filter: parse ISO timestamps with trailing Z via fromdateiso8601 (jq 1.6+),
# filter to the cutoff window, format human-readable, then reverse to newest-first.
OUTPUT="$(jq -rs --argjson cutoff "$CUTOFF_EPOCH" '
  map(select((.completed_at | fromdateiso8601) >= $cutoff))
  | reverse
  | .[]
  | "\(.completed_at)  \(.check_type | ascii_upcase | .[0:11])  \(.result | ascii_upcase)  src=\(.source)  \(.summary)\(if (.github_issues // "") != "" then "  issues=\(.github_issues)" else "" end)\(if (.error // "") != "" then "  error=\(.error)" else "" end)"
' "$LOG_FILE")"

if [ -z "$OUTPUT" ]; then
  echo "audit_runs_today: no runs in the last ${DAYS_BACK} day(s) at $LOG_FILE" >&2
  exit 1
fi

printf '%s\n' "$OUTPUT"
