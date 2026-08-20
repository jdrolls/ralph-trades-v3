#!/usr/bin/env bash
# audit_runs_today.sh — Show recent pre/post-market check runs from the JSONL log.
#
# Issue #182: answers "did the post-market check run today?" in one file read.
# Issue #204: extended to filter by check_type so the Mac-side reverse-check
#   cron can ask specifically "did post_market run today?"
# Issue #328 (cutover 2026-05-20): added pre_market_reverse_check and
#   post_market_reverse_check filter types. Real audit writers (the
#   PostMarketCheck skill, post_market_audit_pipeline.sh) emit check_type
#   `post_market`. The Mac-side reverse-check (live-trading-check.sh) now
#   emits `post_market_reverse_check` so the dedup query `post_market today`
#   no longer falsely concludes "audit ran today" when only the reverse-check
#   fired. Filter is exact-match: pass the new check_type explicitly to query
#   the reverse-check log.
#
# Usage:
#   audit_runs_today.sh                          # legacy: all check_types, 1 day
#   audit_runs_today.sh <days>                   # legacy: all check_types, N days
#   audit_runs_today.sh <type> [days|today] [source] # exact check_type/source
#
# Accepted <type> values:
#   all                          (every row)
#   pre_market                   (real pre-market audit only)
#   post_market                  (real post-market audit only — for dedup)
#   pre_market_reverse_check     (live-trading-check.sh reverse-check, pre)
#   post_market_reverse_check    (live-trading-check.sh reverse-check, post)
#
# Examples:
#   audit_runs_today.sh                          # all in last 1 day
#   audit_runs_today.sh 3                        # all in last 3 days
#   audit_runs_today.sh post_market              # post_market in last 1 day
#   audit_runs_today.sh post_market today        # real post_market audit only, today UTC
#   audit_runs_today.sh post_market today cron   # forensic consumer run only
#   audit_runs_today.sh post_market_reverse_check today   # reverse-check only, today UTC
#   audit_runs_today.sh all 7                    # all check_types in last 7 days
#
# Reads $RALPH_AUDIT_LOG (default $HOME/live/ralph-trades-v3/logs/audit-runs.jsonl)
# and prints one human-readable line per matching run, newest first.
#
# Exit codes:
#   0 — at least one matching run found
#   1 — log file missing OR no matching runs found in the window
#   2 — invalid argument
#   3 — jq missing
#
# The exit-code contract is the durable interface: a non-zero exit on
# `audit_runs_today.sh post_market today cron` means "no forensic consumer
# entry exists for today" — unlike the broader query, a healthy
# source=nightly-batch producer row cannot satisfy it (#1396).

set -euo pipefail

LOG_FILE="${RALPH_AUDIT_LOG:-$HOME/live/ralph-trades-v3/logs/audit-runs.jsonl}"

# Argument parsing — preserve backward compat: a single numeric arg is days_back.
CHECK_TYPE="all"
CHECK_SOURCE="all"
DAYS_BACK="1"
TODAY_ONLY="0"

case "${1:-}" in
  pre_market|post_market|pre_market_reverse_check|post_market_reverse_check|all)
    CHECK_TYPE="$1"
    case "${2:-}" in
      today) TODAY_ONLY="1" ;;
      "") : ;;
      *)
        if [[ "$2" =~ ^[0-9]+$ ]]; then
          DAYS_BACK="$2"
        else
          echo "audit_runs_today: invalid second arg '$2' (expected integer or 'today')" >&2
          exit 2
        fi
        ;;
    esac
    case "${3:-}" in
      ""|all) : ;;
      *) CHECK_SOURCE="$3" ;;
    esac
    ;;
  --help|-h)
    sed -n '2,32p' "$0" >&2
    exit 0
    ;;
  "")
    : # default: all, 1 day
    ;;
  *)
    # Legacy: a bare number means days_back, all check_types.
    if [[ "$1" =~ ^[0-9]+$ ]]; then
      DAYS_BACK="$1"
    else
      echo "audit_runs_today: invalid first arg '$1' (expected pre_market|post_market|pre_market_reverse_check|post_market_reverse_check|all|<days>)" >&2
      exit 2
    fi
    ;;
esac

if [ ! -f "$LOG_FILE" ]; then
  echo "audit_runs_today: no log at $LOG_FILE" >&2
  exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "audit_runs_today: jq required but not found in PATH" >&2
  exit 3
fi

# Compute cutoff. "today" mode: midnight UTC today.
if [ "$TODAY_ONLY" = "1" ]; then
  if date -u +%s -d "$(date -u +%F)T00:00:00Z" >/dev/null 2>&1; then
    CUTOFF_EPOCH="$(date -u +%s -d "$(date -u +%F)T00:00:00Z")"
  else
    # BSD date (macOS): -j -f flag form.
    CUTOFF_EPOCH="$(date -u -j -f '%Y-%m-%dT%H:%M:%SZ' "$(date -u +%F)T00:00:00Z" +%s)"
  fi
else
  if date -u -v-1d +%s >/dev/null 2>&1; then
    CUTOFF_EPOCH="$(date -u -v-"${DAYS_BACK}"d +%s)"
  else
    CUTOFF_EPOCH="$(date -u -d "${DAYS_BACK} days ago" +%s)"
  fi
fi

# jq filter: parse ISO timestamps with trailing Z via fromdateiso8601 (jq 1.6+),
# filter by cutoff and (optionally) check_type, format human-readable, newest-first.
# Display column rules (issue #328):
#   pre_market                  → "PRE_MARKET "  (11 chars, real audit)
#   post_market                 → "POST_MARKET"  (11 chars, real audit)
#   pre_market_reverse_check    → "PRE_MKT_RVC"  (11 chars, reverse-check)
#   post_market_reverse_check   → "POST_MKT_RVC" (12 chars, reverse-check)
# The 11-char column is preserved so legacy parsers do not break; reverse-check
# rows get a visually distinct token so operators can tell them apart from real
# audit rows in mixed-listing output (e.g. `audit_runs_today.sh all today`).
OUTPUT="$(jq -rs --argjson cutoff "$CUTOFF_EPOCH" --arg type "$CHECK_TYPE" --arg source "$CHECK_SOURCE" '
  def display_type(ct):
    if   ct == "post_market_reverse_check" then "POST_MKT_RVC"
    elif ct == "pre_market_reverse_check"  then "PRE_MKT_RVC "
    else (ct | ascii_upcase | .[0:11]) end;
  map(select(
    (.completed_at | fromdateiso8601) >= $cutoff
    and ($type == "all" or .check_type == $type)
    and ($source == "all" or .source == $source)
  ))
  | reverse
  | .[]
  | "\(.completed_at)  \(display_type(.check_type))  \(.result | ascii_upcase)  src=\(.source)  \(.summary)\(if (.github_issues // "") != "" then "  issues=\(.github_issues)" else "" end)\(if (.error // "") != "" then "  error=\(.error)" else "" end)"
' "$LOG_FILE")"

if [ -z "$OUTPUT" ]; then
  SOURCE_DESC=""
  [[ "$CHECK_SOURCE" != "all" ]] && SOURCE_DESC=" source=${CHECK_SOURCE}"
  if [ "$TODAY_ONLY" = "1" ]; then
    echo "audit_runs_today: no${SOURCE_DESC} ${CHECK_TYPE} runs found for today (UTC) at $LOG_FILE" >&2
  else
    echo "audit_runs_today: no${SOURCE_DESC} ${CHECK_TYPE} runs in the last ${DAYS_BACK} day(s) at $LOG_FILE" >&2
  fi
  exit 1
fi

printf '%s\n' "$OUTPUT"
