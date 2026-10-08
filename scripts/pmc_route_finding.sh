#!/usr/bin/env bash
# pmc_route_finding.sh — the single filing primitive for PostMarketCheck
# execution-fidelity findings (#2092 follow-up).
#
# The old dedup guard keyed on date + title, so an unfixed finding filed a
# fresh issue every session (strategy 561 alone: #2080 #2084 #2086 #2090
# #2092). This routes each finding to the issue that already tracks it:
#
#   1. An OPEN execution-fidelity issue with the same date-free key
#      ("F_COPY_TRADE_PNL_DIVERGENCE: Strategy 561 M2K.v.0") gets a
#      recurrence comment. The oldest open match is the tracker.
#   2. Otherwise the most recently CLOSED match (closed within
#      PMC_REOPEN_WINDOW_DAYS) is reopened with the recurrence comment —
#      the #1639 pattern.
#   3. Otherwise a fresh "[Post-Market <date>] <key>" issue is filed.
#
# Idempotent per (issue, date): a hidden marker in the recurrence comment
# stops a rerun from commenting twice, and an open issue titled with the
# same date is reported as EXISTING.
#
# Usage:
#   pmc_route_finding.sh --date YYYY-MM-DD --key "<FINDING>: Strategy <id> <instrument>" \
#                        --body-file <path> [--labels execution-fidelity,bug]
#
# stdout (one line): RECURRENCE #N | REOPENED #N | FILED #N | EXISTING #N
# Exit codes:
#   0 routed
#   2 bad arguments
#   3 issue lookup failed — nothing filed (a retry must not duplicate)
#   4 every write path failed
#
# Env: PMAUDIT_GH_CMD (default gh), PMAUDIT_REPO (default jdrolls/ralph-trades-v3),
#      PMC_REOPEN_WINDOW_DAYS (default 30), PMC_NOW_EPOCH (test clock).

set -uo pipefail

GH="${PMAUDIT_GH_CMD:-gh}"
REPO="${PMAUDIT_REPO:-jdrolls/ralph-trades-v3}"
REOPEN_WINDOW_DAYS="${PMC_REOPEN_WINDOW_DAYS:-30}"
NOW_EPOCH="${PMC_NOW_EPOCH:-$(date -u +%s)}"
LABEL="execution-fidelity"

AUDIT_DATE=""
KEY=""
BODY_FILE=""
LABELS="execution-fidelity,bug"

usage() {
  sed -n '2,33p' "$0" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --date) AUDIT_DATE="${2:-}"; shift 2 ;;
    --key) KEY="${2:-}"; shift 2 ;;
    --body-file) BODY_FILE="${2:-}"; shift 2 ;;
    --labels) LABELS="${2:-}"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "pmc_route_finding: unknown argument: $1" >&2; exit 2 ;;
  esac
done

[[ "$AUDIT_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] \
  || { echo "pmc_route_finding: --date must be YYYY-MM-DD" >&2; exit 2; }
[[ "$KEY" =~ ^F_(BUG|COPY)_[A-Z_]+:\ Strategy\ [0-9]+\ [A-Za-z0-9.]+$ ]] \
  || { echo "pmc_route_finding: --key must look like 'F_<TYPE>: Strategy <id> <instrument>'" >&2; exit 2; }
[[ -f "$BODY_FILE" && -s "$BODY_FILE" ]] \
  || { echo "pmc_route_finding: --body-file must be a non-empty file" >&2; exit 2; }

MARKER="<!-- pmc-recurrence:${AUDIT_DATE}:${KEY} -->"
TITLE="[Post-Market ${AUDIT_DATE}] ${KEY}"

# Matching issues by exact date-free key; GitHub search is only a prefilter.
# Prints "number<TAB>title-date<TAB>closed-epoch" sorted oldest-first
# (closed-epoch is 0 for open issues).
matching_issues() {
  local state="$1" json
  json="$($GH issue list --repo "$REPO" --state "$state" --label "$LABEL" \
    --search "\"$KEY\" in:title" --limit 100 \
    --json number,title,closedAt)" || return 1
  printf '%s' "$json" | jq -er --arg key "$KEY" '
    [ .[]
      | (.title | capture("^\\[Post-Market (?<d>[0-9]{4}-[0-9]{2}-[0-9]{2})\\] (?<k>.*)$")?) as $m
      | select($m != null and $m.k == $key)
      | [ (.number | tostring), $m.d,
          ((.closedAt // "") | if . == "" then "0" else (fromdateiso8601 | tostring) end) ] ]
    | sort_by(.[0] | tonumber)
    | .[] | @tsv' 2>/dev/null || {
      # jq -e exits 4 on empty output; distinguish "no match" from bad JSON.
      printf '%s' "$json" | jq -e 'type == "array"' >/dev/null 2>&1 || return 1
      return 0
    }
}

recurrence_body() {
  local out="$1"
  {
    printf '## Recurrence — %s\n\n' "$AUDIT_DATE"
    cat "$BODY_FILE"
    printf '\n\n*Routed by `scripts/pmc_route_finding.sh`: this finding is already tracked here, so no new issue was filed.*\n'
    printf '%s\n' "$MARKER"
  } > "$out"
}

file_fresh() {
  local output number
  output="$($GH issue create --repo "$REPO" --title "$TITLE" --label "$LABELS" --body-file "$BODY_FILE" 2>&1)" || {
    echo "pmc_route_finding: gh issue create failed: $output" >&2
    return 1
  }
  number="$(printf '%s' "$output" | grep -oE '/issues/[0-9]+' | grep -oE '[0-9]+' | tail -1)"
  [[ -n "$number" ]] || { echo "pmc_route_finding: no issue number in: $output" >&2; return 1; }
  echo "FILED #$number"
}

# --- 1. open tracker ------------------------------------------------------
if ! OPEN_ROWS="$(matching_issues open)"; then
  echo "pmc_route_finding: open-issue lookup failed for '$KEY' — refusing to file" >&2
  exit 3
fi

if [[ -n "$OPEN_ROWS" ]]; then
  # A same-date issue means this finding was already filed this session.
  SAME_DAY="$(printf '%s\n' "$OPEN_ROWS" | awk -F'\t' -v d="$AUDIT_DATE" '$2 == d {print $1; exit}')"
  if [[ -n "$SAME_DAY" ]]; then
    echo "EXISTING #$SAME_DAY"
    exit 0
  fi
  TRACKER="$(printf '%s\n' "$OPEN_ROWS" | head -1 | cut -f1)"
  if ! COMMENTS="$($GH issue view "$TRACKER" --repo "$REPO" --json comments --jq '.comments[].body')"; then
    echo "pmc_route_finding: comment lookup failed on #$TRACKER — refusing to act" >&2
    exit 3
  fi
  if printf '%s' "$COMMENTS" | grep -qF -- "$MARKER"; then
    echo "EXISTING #$TRACKER"
    exit 0
  fi
  COMMENT_FILE="$(mktemp -t pmc_recur.XXXXXX)" || exit 4
  recurrence_body "$COMMENT_FILE"
  if $GH issue comment "$TRACKER" --repo "$REPO" --body-file "$COMMENT_FILE" >/dev/null; then
    rm -f "$COMMENT_FILE"
    echo "RECURRENCE #$TRACKER"
    exit 0
  fi
  rm -f "$COMMENT_FILE"
  # A duplicate is recoverable; a lost recurrence is not.
  echo "pmc_route_finding: comment on #$TRACKER failed — filing fresh instead" >&2
  file_fresh && exit 0
  exit 4
fi

# --- 2. recently closed tracker -------------------------------------------
if ! CLOSED_ROWS="$(matching_issues closed)"; then
  echo "pmc_route_finding: closed-issue lookup failed for '$KEY' — refusing to file" >&2
  exit 3
fi

WINDOW_START=$(( NOW_EPOCH - REOPEN_WINDOW_DAYS * 86400 ))
REOPEN=""
REOPEN_EPOCH=0
while IFS=$'\t' read -r number _title_date closed_epoch; do
  [[ "$number" =~ ^[0-9]+$ && "$closed_epoch" =~ ^[0-9]+$ ]] || continue
  if (( closed_epoch >= WINDOW_START && closed_epoch > REOPEN_EPOCH )); then
    REOPEN="$number"
    REOPEN_EPOCH="$closed_epoch"
  fi
done <<< "$CLOSED_ROWS"

if [[ -n "$REOPEN" ]]; then
  COMMENT_FILE="$(mktemp -t pmc_recur.XXXXXX)" || exit 4
  recurrence_body "$COMMENT_FILE"
  if $GH issue reopen "$REOPEN" --repo "$REPO" --comment "$(cat "$COMMENT_FILE")" >/dev/null; then
    rm -f "$COMMENT_FILE"
    echo "REOPENED #$REOPEN"
    exit 0
  fi
  rm -f "$COMMENT_FILE"
  echo "pmc_route_finding: reopen of #$REOPEN failed — filing fresh instead" >&2
fi

# --- 3. fresh -------------------------------------------------------------
file_fresh && exit 0
exit 4
