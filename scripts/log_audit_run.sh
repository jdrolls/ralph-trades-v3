#!/usr/bin/env bash
# log_audit_run.sh — Append one JSON line summarizing a pre/post-market check run.
#
# Issue #182: persistent, no-DB-dependency audit log so "did the post-market check
# run today?" is answerable in a single file read.
#
# Usage:
#   log_audit_run.sh <check_type> <source> <result> <summary> [github_issues] [error_msg] [started_at]
#
# Args:
#   check_type     pre_market | post_market | pre_market_reverse_check | post_market_reverse_check
#                  (required)
#   source         cron | manual              (required, but no validation)
#   result         pass | fail | partial | no_trades | error  (required)
#   summary        one-line human summary     (required, may be empty string "")
#   github_issues  space-separated issue refs (optional, e.g. "#141 #142")
#   error          failure message            (optional, required when result=error)
#   started_at     RFC3339 UTC timestamp      (optional, defaults to now)
#
# Output: appends one JSON object per call to $RALPH_AUDIT_LOG (default
#   $HOME/live/ralph-trades-v3/logs/audit-runs.jsonl).
#
# Schema (each line):
#   {
#     "started_at":   "2026-05-05T20:31:06Z",
#     "completed_at": "2026-05-05T20:33:27Z",
#     "check_type":   "post_market",
#     "source":       "cron",
#     "result":       "pass",
#     "summary":      "0 execution bugs, 25 trades",
#     "github_issues":"",
#     "error":        "",
#     "host":         "dora"
#   }

set -euo pipefail

usage() {
  sed -n '2,32p' "$0" >&2
  exit 2
}

if [ "$#" -lt 4 ]; then
  echo "log_audit_run: missing required args (need at least 4)" >&2
  usage
fi

CHECK_TYPE="$1"
SOURCE="$2"
RESULT="$3"
SUMMARY="$4"
ISSUES="${5:-}"
ERROR_MSG="${6:-}"
STARTED_AT="${7:-}"

# Cutover 2026-05-20 (issue #328): added *_reverse_check variants so the
# Mac-side reverse-check writer (live-trading-check.sh) no longer collides
# with the real PostMarketCheck audit dedup. Real audit = post_market;
# reverse-check = post_market_reverse_check.
case "$CHECK_TYPE" in
  pre_market|post_market|pre_market_reverse_check|post_market_reverse_check) ;;
  *) echo "log_audit_run: invalid check_type '$CHECK_TYPE' (expected pre_market|post_market|pre_market_reverse_check|post_market_reverse_check)" >&2; exit 2 ;;
esac

case "$RESULT" in
  pass|fail|partial|no_trades|error) ;;
  *) echo "log_audit_run: invalid result '$RESULT' (expected pass|fail|partial|no_trades|error)" >&2; exit 2 ;;
esac

json_escape() {
  local LC_ALL=C
  local s="$1"
  local out=""
  local ch=""
  local esc=""
  local i=0

  for (( i = 0; i < ${#s}; i++ )); do
    ch="${s:i:1}"
    case "$ch" in
      $'\\') out+="\\\\" ;;
      $'"')  out+="\\\"" ;;
      $'\b') out+="\\b" ;;
      $'\f') out+="\\f" ;;
      $'\n') out+="\\n" ;;
      $'\r') out+="\\r" ;;
      $'\t') out+="\\t" ;;
      *)
        if [[ "$ch" < $' ' ]]; then
          printf -v esc '\\u%04x' "'$ch"
          out+="$esc"
        else
          out+="$ch"
        fi
        ;;
    esac
  done

  printf '%s' "$out"
}

LOG_FILE="${RALPH_AUDIT_LOG:-$HOME/live/ralph-trades-v3/logs/audit-runs.jsonl}"
mkdir -p "$(dirname "$LOG_FILE")"

COMPLETED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
[ -z "$STARTED_AT" ] && STARTED_AT="$COMPLETED_AT"
HOST="$(hostname -s 2>/dev/null || hostname)"

if command -v jq >/dev/null 2>&1; then
  LINE="$(jq -nc \
    --arg started_at   "$STARTED_AT" \
    --arg completed_at "$COMPLETED_AT" \
    --arg check_type   "$CHECK_TYPE" \
    --arg source       "$SOURCE" \
    --arg result       "$RESULT" \
    --arg summary      "$SUMMARY" \
    --arg issues       "$ISSUES" \
    --arg error        "$ERROR_MSG" \
    --arg host         "$HOST" \
    '{
      started_at:    $started_at,
      completed_at:  $completed_at,
      check_type:    $check_type,
      source:        $source,
      result:        $result,
      summary:       $summary,
      github_issues: $issues,
      error:         $error,
      host:          $host
    }')"
else
  LINE="$(printf '{"started_at":"%s","completed_at":"%s","check_type":"%s","source":"%s","result":"%s","summary":"%s","github_issues":"%s","error":"%s","host":"%s"}' \
    "$(json_escape "$STARTED_AT")" \
    "$(json_escape "$COMPLETED_AT")" \
    "$(json_escape "$CHECK_TYPE")" \
    "$(json_escape "$SOURCE")" \
    "$(json_escape "$RESULT")" \
    "$(json_escape "$SUMMARY")" \
    "$(json_escape "$ISSUES")" \
    "$(json_escape "$ERROR_MSG")" \
    "$(json_escape "$HOST")")"
fi

# Sanity check before append — if JSON generation emitted nothing, fail loudly rather than corrupt the log.
if [ -z "$LINE" ]; then
  echo "log_audit_run: JSON generation produced empty output — refusing to append" >&2
  exit 4
fi

printf '%s\n' "$LINE" >> "$LOG_FILE"
echo "log_audit_run: $CHECK_TYPE $RESULT logged to $LOG_FILE" >&2
