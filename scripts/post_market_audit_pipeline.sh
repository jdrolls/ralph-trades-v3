#!/usr/bin/env bash
# post_market_audit_pipeline.sh — pure-shell orchestrator for the daily
# post-market execution-fidelity audit. Replaces the cron-spawned Claude
# session that silently failed at every Claude-only operation (fs writes
# to ~/.claude, gh issue create, curl) due to the cron-session sandbox.
#
# Closes:    jdrolls/dora-cc#93
# Replaces:  cron 6538fde5 payload "Run the PostMarketCheck Audit workflow..."
# Invoked by: cron `preExec` field in ~/live/config/dora/mobile/data/cron/jobs.json
#
# Pipeline steps (mirror Audit.md skill workflow, sandbox-safe variant):
#   1. ssh ralph-live "bash run_full_post_market_audit.sh $AUDIT_DATE" → AUDIT_OUTPUT
#   2. Parse AUDIT_OUTPUT for STRATEGY_COUNT, TRADE_COUNT, CAT_F findings, CSV_SKIPPED
#   3. Query ralph-live DB for ORPHAN_COUNT + PHANTOM_COUNT (bench-cohort-excluded)
#   4. Compute BUG_COUNT + VERDICT (PASS / PARTIAL / FAIL)
#   5. File a gh issue per Cat F finding (local Mac, gh CLI authed) — dedup-guarded
#   6. Write MEMORY/REPORTS/post-market/$AUDIT_DATE.md (Mac-local fs write)
#   7. ATTEST: ls verify the MEMORY file landed (loud-fail if missing)
#   8. bash send_post_market_telegram.sh ... → Telegram notification
#   9. ssh ralph-live "log_audit_run.sh post_market cron $RESULT ..." → durable JSONL
#
# Sandbox detection: this script is designed to run from the Mac launchd /
# DORA mobile-gateway cron `preExec` shell context — NOT from inside a
# Claude-spawned session. The cron-session sandbox blocks the very primitives
# this script needs (fs writes to ~/.claude, gh, curl). If you find yourself
# running this manually from a Claude session and seeing silent failures,
# that's why — run it from a real terminal instead.
#
# Usage:
#   bash ~/live/ralph-trades-v3/scripts/post_market_audit_pipeline.sh [YYYY-MM-DD]
#   bash ~/live/ralph-trades-v3/scripts/post_market_audit_pipeline.sh --dry-run
#
# Environment overrides (mainly for tests):
#   PMAUDIT_AUDIT_CMD       command that emits the audit script output
#                           (default: ssh ralph-live "bash $REMOTE_AUDIT_SCRIPT $AUDIT_DATE")
#   PMAUDIT_GH_CMD          command used in place of `gh` (default: gh)
#   PMAUDIT_TELEGRAM_CMD    command that sends Telegram (default: send_post_market_telegram.sh)
#   PMAUDIT_LOG_CMD         command used to write JSONL on ralph-live
#                           (default: ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/log_audit_run.sh ...")
#   PMAUDIT_DB_CMD          command that runs the orphan/phantom psql query
#                           (default: ssh ralph-live "PGPASSWORD=ralph psql ...")
#   PMAUDIT_REPORT_DIR      where to write the MEMORY report
#                           (default: $HOME/.claude/PAI/MEMORY/REPORTS/post-market)
#   PMAUDIT_REPO            gh repo for issue filing (default: jdrolls/ralph-trades-v3)
#   PMAUDIT_OCCURRENCE_LEDGER append-only recurrence ledger (default: repo logs/post-market-audit/occurrences.jsonl)
#   PMAUDIT_RECURRING_REGISTRY append-only umbrella registry (default: PostMarketCheck state)
#   PMAUDIT_DRY_RUN         "1" to skip gh, telegram, JSONL writes (default: 0)
#   PMAUDIT_INVOKED_BY      "cron" or "manual" (default: "cron")
#   PMAUDIT_STARTED_AT      ISO-8601 UTC audit start time (test override)
#
# Exit codes (BUT remember preExec stdout is the contract — Telegram is the
# primary surface, exit codes are diagnostic):
#   0 — pipeline completed; verdict is in stdout summary
#   1 — pipeline failed; cause is in stderr + final Telegram alert if reachable
#   2 — bad argument / config error
#
# stdout (consumed by cron `{{PREEXEC_OUTPUT}}` template) — one block:
#   === PIPELINE STATUS ===
#   verdict=PASS|PARTIAL|FAIL
#   audit_date=YYYY-MM-DD
#   strategies=N
#   trades=N
#   cat_f_bugs=N
#   category_i_filed=#N|none|skipped_gh_failed|dry_run
#   orphans=N
#   phantoms=N
#   issues=#N #N
#   report_path=/abs/path/to/report.md
#   report_landed=true|false
#   telegram_sent=true|false
#   jsonl_logged=true|false

set -uo pipefail

# ────────────────────────────────────────────────────────────────────────
# Config + defaults
# ────────────────────────────────────────────────────────────────────────
AUDIT_DATE=""
DRY_RUN="${PMAUDIT_DRY_RUN:-0}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help|-h)
      sed -n '2,60p' "$0" >&2
      exit 0
      ;;
    *)
      if [[ -z "$AUDIT_DATE" ]]; then
        AUDIT_DATE="$1"
      else
        echo "post_market_audit_pipeline: unexpected arg '$1'" >&2
        exit 2
      fi
      shift
      ;;
  esac
done

# Default to today (UTC) if no date supplied. Note: skill workflow uses ET date,
# but the audit script itself accepts UTC date with --date. Choose UTC for cron
# determinism (the 20:30 UTC cron is unambiguously a single UTC date).
AUDIT_DATE="${AUDIT_DATE:-$(date -u +%Y-%m-%d)}"

# Date sanity check.
if ! [[ "$AUDIT_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  echo "post_market_audit_pipeline: invalid AUDIT_DATE '$AUDIT_DATE' (expected YYYY-MM-DD)" >&2
  exit 2
fi

INVOKED_BY="${PMAUDIT_INVOKED_BY:-cron}"
AUDIT_STARTED_AT="${PMAUDIT_STARTED_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="${PMAUDIT_REPO:-jdrolls/ralph-trades-v3}"
REPORT_DIR="${PMAUDIT_REPORT_DIR:-$HOME/.claude/PAI/MEMORY/REPORTS/post-market}"
REPORT_PATH="$REPORT_DIR/$AUDIT_DATE.md"
REPO_DIR="${RALPH_REPO_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
OCCURRENCE_LEDGER="${PMAUDIT_OCCURRENCE_LEDGER:-$REPO_DIR/logs/post-market-audit/occurrences.jsonl}"
CLOSURE_WATCH_LEDGER="${PMAUDIT_CLOSURE_WATCH_LEDGER:-$REPO_DIR/logs/post-market-audit/closure_watch.jsonl}"
RECURRING_REGISTRY="${PMAUDIT_RECURRING_REGISTRY:-$HOME/.claude/skills/PostMarketCheck/State/recurring_signatures.jsonl}"
# Inclusive 14-day window start = AUDIT_DATE - 13 days. BSD `date` (the Mac
# cron runtime this pipeline runs under) requires the `-v` adjustment BEFORE
# `-f`/the date string; putting `-v-13d` after the date string silently emits
# the default `date` format instead of an ISO date, which then loses every
# lexical `<`/`>` comparison in occurrence_prior_date_count and permanently
# suppresses promotion. The GNU form (`-d`) is the Linux fallback.
OCCURRENCE_WINDOW_START="$(date -u -j -v-13d -f '%Y-%m-%d' "$AUDIT_DATE" '+%Y-%m-%d' 2>/dev/null || date -u -d "$AUDIT_DATE -13 days" '+%Y-%m-%d' 2>/dev/null)"
if ! [[ "$OCCURRENCE_WINDOW_START" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  echo "post_market_audit_pipeline: could not calculate 14-day recurrence window (got '$OCCURRENCE_WINDOW_START')" >&2
  exit 2
fi

# Default ssh/gh/telegram commands. Test harness overrides these via env vars.
# IMPORTANT: each *_CMD value must be whitespace-tokenizable into argv form
# (no embedded quoted args). `read -ra` splits on whitespace and treats quotes
# as literal characters — `ssh ralph-live "bash foo.sh"` would yield broken tokens.
# This is the post-#307 convention; the eval-reparse hazard #305 closed is the
# same pattern we're locking out here.
PMAUDIT_AUDIT_CMD_DEFAULT="ssh ralph-live bash ~/live/ralph-trades-v3/scripts/run_full_post_market_audit.sh $AUDIT_DATE"
PMAUDIT_AUDIT_CMD="${PMAUDIT_AUDIT_CMD:-$PMAUDIT_AUDIT_CMD_DEFAULT}"
PMAUDIT_GH_CMD="${PMAUDIT_GH_CMD:-gh}"
PMAUDIT_TELEGRAM_CMD="${PMAUDIT_TELEGRAM_CMD:-bash $SCRIPT_DIR/send_post_market_telegram.sh}"
PMAUDIT_LOG_CMD_DEFAULT="ssh ralph-live bash ~/live/ralph-trades-v3/scripts/log_audit_run.sh"
PMAUDIT_LOG_CMD="${PMAUDIT_LOG_CMD:-$PMAUDIT_LOG_CMD_DEFAULT}"
ARMING_REGISTRY="${PMAUDIT_ARMING_REGISTRY:-$HOME/.claude/skills/PostMarketCheck/State/detector_arming.jsonl}"

# DB probe command. Receives SQL on stdin, returns two integers separated
# by '|' on a single line: ORPHAN_COUNT|PHANTOM_COUNT.
# Both are bench-cohort-excluded per Audit.md Step 3b/3c.
#
# Tokens form `ssh ralph-live <env> psql <flags>` so stdin streams Mac → ssh →
# ralph-live psql, which reads SQL from stdin directly. Tests substitute a mock
# (`bash /tmp/.../mock_db.sh`) that ignores stdin and echoes a canned
# response. Replaces the pre-#305 design that wrapped SQL in `-c "..."`
# and eval'd a constructed string — that path silently corrupted the
# orphan/phantom counts because bash reparsed the multi-line SQL through
# its own quoting machinery (newlines became command separators, `(`
# opened a subshell, embedded single quotes broke alignment).
PMAUDIT_DB_CMD_DEFAULT="ssh ralph-live PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -t -A"
PMAUDIT_DB_CMD="${PMAUDIT_DB_CMD:-$PMAUDIT_DB_CMD_DEFAULT}"

log() {
  printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
}

abort() {
  log "ABORT: $*"
  exit 1
}

# The recurrence ledger is append-only evidence, not a best-effort metric.
# A failed write is a loud failure: otherwise a later run could silently lose
# the occurrence that should have promoted an umbrella.
append_occurrence() {
  local occurrence_date="$1"
  local signature="$2"
  local action="$3"
  local issue="$4"
  local issue_json row

  if [[ -n "$issue" ]]; then
    [[ "$issue" =~ ^[0-9]+$ ]] || abort "occurrence ledger received non-numeric issue '$issue'"
    issue_json="$issue"
  else
    issue_json="null"
  fi

  row="$(/usr/bin/jq -nc \
    --arg date "$occurrence_date" \
    --arg signature "$signature" \
    --arg action "$action" \
    --argjson issue "$issue_json" \
    '{date:$date,signature:$signature,action:$action,issue:$issue}')" \
    || abort "could not build occurrence ledger JSON row"

  if ! mkdir -p "$(dirname "$OCCURRENCE_LEDGER")" || ! printf '%s\n' "$row" >> "$OCCURRENCE_LEDGER"; then
    abort "could not append occurrence ledger row to $OCCURRENCE_LEDGER"
  fi
}

CATEGORY_I_FINDING_RE='^    \[I/([a-z_]+)\] strategy_id=([0-9]+) count=([0-9]+) top_gate=(.*)$'

parse_category_i_findings() {
  local audit_output="${1:-}"
  local line

  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ $CATEGORY_I_FINDING_RE ]]; then
      printf '%s\n' "$line"
    fi
  done <<< "$audit_output"
}

category_i_qualifies() {
  local count="${1:-}"
  local top_gate="${2:-}"
  local normalized_gate

  [[ "$count" =~ ^[0-9]+$ ]] || return 1
  if (( 10#$count >= 2 )); then
    return 0
  fi

  normalized_gate="$(printf '%s' "$top_gate" | tr '[:upper:]' '[:lower:]')"
  [[ -z "$normalized_gate" || "$normalized_gate" == "none" || "$normalized_gate" == "unknown" ]]
}

category_i_signature() {
  local sid="${1:-}"

  [[ "$sid" =~ ^[0-9]+$ ]] || return 1
  printf 'CATEGORY_I Strategy %s\n' "$sid"
}

category_i_evidence_for_line() {
  local audit_output="${1:-}"
  local finding_line="${2:-}"

  printf '%s\n' "$audit_output" | awk -v target="$finding_line" '
    $0 == target {
      print
      if ((getline detail_line) > 0 && detail_line ~ /^      /) {
        print detail_line
      }
      exit
    }
  '
}

# cat_f_instrument <line> prints the Cat-F finding instrument. Normal finding
# lines encode it as "TYPE on INSTRUMENT". Copy-trade findings can omit the
# type entirely and instead start their parenthesized payload with INSTRUMENT.
cat_f_instrument() {
  local line="$1"
  local instrument

  instrument="$(printf '%s' "$line" | sed -nE 's/.* on ([A-Za-z0-9.]+)[, )].*/\1/p' | head -1)"
  if [[ -z "$instrument" ]]; then
    instrument="$(printf '%s' "$line" | sed -nE 's/.*Strategy [0-9]+ \(([A-Za-z0-9.]+),.*/\1/p' | head -1)"
  fi
  printf '%s\n' "${instrument:-unknown}"
}

# cat_f_occurrence_signature <line> prints the canonical recurrence-ledger
# signature for a Cat-F finding. Copy-trade parity signatures historically
# omit strategy type; ordinary F_BUG signatures retain it.
cat_f_occurrence_signature() {
  local line="$1"
  local finding_kind strategy_id strategy_type instrument

  finding_kind="$(printf '%s' "$line" | grep -oE 'F_(BUG|COPY)_[A-Z_]+' | head -1)"
  strategy_id="$(printf '%s' "$line" | grep -oE 'Strategy [0-9]+' | head -1 | awk '{print $2}')"
  strategy_type="$(printf '%s' "$line" | sed -nE 's/.*Strategy [0-9]+ \(([^ ,]+) on [^, )]+.*/\1/p' | head -1)"
  instrument="$(cat_f_instrument "$line")"
  [[ -n "$finding_kind" && -n "$strategy_id" ]] || return 0
  if [[ "$finding_kind" == "F_COPY_TRADE_PNL_DIVERGENCE" ]]; then
    printf '%s Strategy %s %s\n' "$finding_kind" "$strategy_id" "$instrument"
    return
  fi
  printf '%s Strategy %s %s %s\n' "$finding_kind" "$strategy_id" "${strategy_type:-unknown}" "$instrument"
}

# title_signature <title> prints the date-free identity shared by a closed
# issue title and the title this audit would file. It intentionally excludes
# strategy type because historical issue titles do not contain it; the
# occurrence ledger keeps the richer canonical signature above. Umbrellas
# intentionally have no signature: they are recurrence aggregators, not
# individually verifiable findings.
title_signature() {
  local title="$1"

  case "$title" in
    "[Post-Market Umbrella]"*|"[Audit Degraded Umbrella]"*) return 0 ;;
  esac

  if [[ "$title" =~ ^\[Post-Market\ [0-9]{4}-[0-9]{2}-[0-9]{2}\]\ (F_(BUG|COPY)_[A-Z_]+:\ Strategy\ [0-9]+\ [A-Za-z0-9.]+)$ ]]; then
    printf 'PM|%s\n' "${BASH_REMATCH[1]}"
  elif [[ "$title" =~ ^\[Audit\ Degraded\ [0-9]{4}-[0-9]{2}-[0-9]{2}\]\ NT\ CSV\ cross-reference\ skipped$ ]]; then
    printf 'AD|NT CSV cross-reference skipped\n'
  elif [[ "$title" =~ ^\[Audit\ Degraded\ [0-9]{4}-[0-9]{2}-[0-9]{2}\]\ exact\ live-bar\ provenance\ unavailable$ ]]; then
    printf 'AD|exact live-bar provenance unavailable\n'
  elif [[ "$title" =~ ^\[Category\ I\ tracker\][[:space:]]*(.*)$ ]]; then
    printf 'CI|%s\n' "${BASH_REMATCH[1]}"
  fi
}

# The closure-watch ledger is reserved for green/final closure verification.
# Reopen evidence belongs in the canonical occurrence ledger so recurrence
# promotion reads the same durable evidence trail as fresh occurrences.
closure_watch_row() {
  local closure_date="$1"
  local issue="$2"
  local closed_at="$3"
  local signature="$4"
  local action="$5"

  [[ "$closure_date" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || return 1
  [[ "$issue" =~ ^[0-9]+$ ]] || return 1
  [[ "$closed_at" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T ]] || return 1
  [[ -n "$signature" ]] || return 1
  [[ "$action" == "closure_green" || "$action" == "closure_final" ]] \
    || return 1

  /usr/bin/jq -nc --arg date "$closure_date" --arg closedAt "$closed_at" \
    --arg signature "$signature" --arg action "$action" --argjson issue "$issue" \
    '{date:$date,issue:$issue,closedAt:$closedAt,signature:$signature,action:$action}'
}

append_closure_watch() {
  local row

  row="$(closure_watch_row "$@")" || abort "could not build closure watch ledger JSON row"
  if ! mkdir -p "$(dirname "$CLOSURE_WATCH_LEDGER")" || ! printf '%s\n' "$row" >> "$CLOSURE_WATCH_LEDGER"; then
    abort "could not append closure watch ledger row to $CLOSURE_WATCH_LEDGER"
  fi
}

# Day-two completion has already been published as one GitHub comment. Keep
# its green/final evidence together as one append operation so a green row can
# never be independently persisted and suppress the final-repair retry.
append_closure_completion() {
  local closure_date="$1"
  local issue="$2"
  local closed_at="$3"
  local signature="$4"
  local green_row final_row

  green_row="$(closure_watch_row "$closure_date" "$issue" "$closed_at" "$signature" "closure_green")" || return 1
  final_row="$(closure_watch_row "$closure_date" "$issue" "$closed_at" "$signature" "closure_final")" || return 1
  if ! mkdir -p "$(dirname "$CLOSURE_WATCH_LEDGER")" || \
      ! printf '%s\n%s\n' "$green_row" "$final_row" >> "$CLOSURE_WATCH_LEDGER"; then
    return 1
  fi
}

# Return a fixed-width UTC sort key for a strict ISO-8601 timestamp. The date
# round-trip rejects impossible calendar values; fixed fractional precision
# makes lexical comparison correct even when GitHub includes sub-seconds.
iso_utc_sort_key() {
  local timestamp="$1"
  local base fraction parsed

  [[ "$timestamp" =~ ^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.([0-9]{1,9}))?Z$ ]] || return 1
  base="${BASH_REMATCH[1]}"
  fraction="${BASH_REMATCH[3]:-}"
  parsed="$(date -u -j -f '%Y-%m-%dT%H:%M:%S' "$base" '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || date -u -d "${base}Z" '+%Y-%m-%dT%H:%M:%S' 2>/dev/null)" || return 1
  [[ "$parsed" == "$base" ]] || return 1
  printf -v fraction '%-9s' "$fraction"
  fraction="${fraction// /0}"
  printf '%s.%s\n' "$base" "$fraction"
}

# closure_watch_is_trading_day <YYYY-MM-DD> returns 0 for Monday through
# Friday, 1 for Saturday/Sunday, and 2 if neither BSD nor GNU date can parse
# the supplied date. The caller must treat parse failure as a no-action day.
closure_watch_is_trading_day() {
  local closure_date="$1"
  local weekday

  weekday="$(date -u -j -f '%Y-%m-%d' "$closure_date" '+%u' 2>/dev/null || date -u -d "$closure_date" '+%u' 2>/dev/null)"
  case "$weekday" in
    1|2|3|4|5) return 0 ;;
    6|7) return 1 ;;
    *) return 2 ;;
  esac
}

closure_watch_has_final() {
  local issue="$1"
  local closed_at="$2"
  local ledger_line parsed_line row_issue row_closed_at row_action
  [[ -f "$CLOSURE_WATCH_LEDGER" ]] || return 1

  while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
    [[ -z "$ledger_line" ]] && continue
    parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
      'select((.date? | type) == "string" and (.date | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
              (.issue? | type) == "number" and .issue == (.issue | floor) and .issue >= 1 and
              (.closedAt? | type) == "string" and (.closedAt | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T")) and
              (.signature? | type) == "string" and (.action? | type) == "string")' 2>/dev/null)" || parsed_line=""
    [[ -z "$parsed_line" ]] && { log "closure watch: ignored malformed row: ${ledger_line:0:200}"; continue; }
    row_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.issue')"
    row_closed_at="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.closedAt')"
    row_action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
    [[ "$row_issue" == "$issue" && "$row_closed_at" == "$closed_at" && "$row_action" == "closure_final" ]] && return 0
  done < "$CLOSURE_WATCH_LEDGER"
  return 1
}

closure_watch_has_green_date() {
  local issue="$1"
  local closed_at="$2"
  local closure_date="$3"
  local ledger_line parsed_line row_issue row_closed_at row_date row_action
  [[ -f "$CLOSURE_WATCH_LEDGER" ]] || return 1

  while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
    [[ -z "$ledger_line" ]] && continue
    parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
      'select((.date? | type) == "string" and (.date | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
              (.issue? | type) == "number" and .issue == (.issue | floor) and .issue >= 1 and
              (.closedAt? | type) == "string" and (.closedAt | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T")) and
              (.signature? | type) == "string" and (.action? | type) == "string")' 2>/dev/null)" || parsed_line=""
    [[ -z "$parsed_line" ]] && { log "closure watch: ignored malformed row: ${ledger_line:0:200}"; continue; }
    row_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.issue')"
    row_closed_at="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.closedAt')"
    row_date="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.date')"
    row_action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
    [[ "$row_issue" == "$issue" && "$row_closed_at" == "$closed_at" && "$row_date" == "$closure_date" && "$row_action" == "closure_green" ]] && return 0
  done < "$CLOSURE_WATCH_LEDGER"
  return 1
}

closure_green_date_count() {
  local issue="$1"
  local closed_at="$2"
  local ledger_line parsed_line row_issue row_closed_at row_action row_date dates=""
  [[ -f "$CLOSURE_WATCH_LEDGER" ]] || { printf '0\n'; return; }

  while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
    [[ -z "$ledger_line" ]] && continue
    parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
      'select((.date? | type) == "string" and (.date | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
              (.issue? | type) == "number" and .issue == (.issue | floor) and .issue >= 1 and
              (.closedAt? | type) == "string" and (.closedAt | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T")) and
              (.action? | type) == "string")' 2>/dev/null)" || parsed_line=""
    [[ -z "$parsed_line" ]] && { log "closure watch: ignored malformed row: ${ledger_line:0:200}"; continue; }
    row_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.issue')"
    row_closed_at="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.closedAt')"
    row_action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
    row_date="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.date')"
    [[ "$row_issue" == "$issue" && "$row_closed_at" == "$closed_at" && "$row_action" == "closure_green" ]] && dates+="$row_date"$'\n'
  done < "$CLOSURE_WATCH_LEDGER"
  if [[ -z "$dates" ]]; then printf '0\n'; else printf '%s' "$dates" | sort -u | grep -c .; fi
}

reopened_issue_for_sig() {
  local signature="$1"
  local record record_signature issue
  while IFS= read -r record || [[ -n "$record" ]]; do
    record_signature="${record%|*}"
    issue="${record##*|}"
    [[ "$record_signature" == "$signature" && "$issue" =~ ^[0-9]+$ ]] && { printf '%s\n' "$issue"; return; }
  done <<< "${REOPENED_SIGS:-}"
}

issue_list_add() {
  local issue="$1"
  [[ " ${ISSUE_LIST:-} " == *" #$issue "* ]] || ISSUE_LIST="${ISSUE_LIST:+$ISSUE_LIST }#$issue"
}

today_evidence_for_sig() {
  local signature="$1"
  local record evidence
  while IFS= read -r record || [[ -n "$record" ]]; do
    if [[ "$record" == "$signature|"* ]]; then
      evidence="${record#"$signature|"}"
      printf '%s\n' "$evidence"
      return
    fi
  done <<< "${TODAY_EVIDENCE:-}"
}

today_occurrence_signature_for_title_sig() {
  local title_sig="$1"
  local record occurrence_signature
  while IFS= read -r record || [[ -n "$record" ]]; do
    if [[ "$record" == "$title_sig|"* ]]; then
      occurrence_signature="${record#"$title_sig|"}"
      printf '%s\n' "$occurrence_signature"
      return
    fi
  done <<< "${TODAY_OCCURRENCE_SIGNATURES:-}"
}

# Reconstruct same-day reopen suppression from durable occurrence evidence.
# The closed-list query no longer returns a successfully reopened issue, so a
# later same-date invocation must recognize its canonical signature before
# fresh filing.  Only today's title/canonical mappings are admitted: a reopen
# row cannot suppress a different finding that happens to share an old title.
rehydrate_reopened_sigs() {
  local ledger_line parsed_line row_date row_action row_signature row_issue record title_sig umbrella_issue

  [[ -f "$OCCURRENCE_LEDGER" ]] || return 0
  while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
    [[ -z "$ledger_line" ]] && continue
    parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
      'select((.date? | type) == "string" and
              (.date | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
              (.signature? | type) == "string" and
              (.action? | type) == "string")' 2>/dev/null)" || parsed_line=""
    [[ -n "$parsed_line" ]] || { log "ledger: ignored malformed reopen row: ${ledger_line:0:200}"; continue; }
    row_date="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.date')"
    row_action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
    [[ "$row_date" == "$AUDIT_DATE" && "$row_action" == "reopen" ]] || continue
    row_signature="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.signature')"
    row_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.issue')"
    [[ "$row_issue" =~ ^[0-9]+$ ]] || { log "ledger: ignored malformed reopen row: ${ledger_line:0:200}"; continue; }

    # A promoted/operator-curated umbrella owns the signature.  Do not let a
    # historical daily reopen suppress record_recurrence's umbrella route.
    umbrella_issue="$(recurring_umbrella_issue "$row_signature")"
    [[ -n "$umbrella_issue" ]] && continue

    title_sig=""
    while IFS= read -r record || [[ -n "$record" ]]; do
      # Title signatures contain `|` themselves (for example PM|...), so
      # match the canonical occurrence key as the exact final field.
      if [[ "$record" == *"|$row_signature" ]]; then
        title_sig="${record%"|$row_signature"}"
        break
      fi
    done <<< "${TODAY_OCCURRENCE_SIGNATURES:-}"
    [[ -n "$title_sig" ]] || continue
    REOPENED_SIGS+="$title_sig|$row_issue"$'\n'
  done < "$OCCURRENCE_LEDGER"
}

closure_verification_sweep() {
  local LC_ALL=C
  local trading_day_exit window_start fidelity_list degraded_list fidelity_exit degraded_exit closed_issues
  local issue_json processed=0 issue title closed_at closed_date closed_at_key audit_started_at_key labels sig layer layer_ran
  local green_count day evidence occurrence_signature reopen_output reopen_exit comment_body green_body final_body reopened_issue umbrella_issue

  REOPENED_SIGS=""
  TODAY_SIGS=""
  TODAY_EVIDENCE=""
  TODAY_OCCURRENCE_SIGNATURES=""

  # Closed-issue verification is a trading-day operation. This guard is
  # intentionally before any gh list, comment, or reopen action: weekend
  # audits cannot advance a watch or mutate a closed issue.
  closure_watch_is_trading_day "$AUDIT_DATE"
  trading_day_exit=$?
  if [[ "$trading_day_exit" -eq 1 ]]; then
    log "closure sweep: skipped non-trading weekend date $AUDIT_DATE"
    return 0
  elif [[ "$trading_day_exit" -ne 0 ]]; then
    log "closure sweep: could not determine weekday for $AUDIT_DATE; no closure verification actions were taken"
    return 0
  fi

  audit_started_at_key="$(iso_utc_sort_key "$AUDIT_STARTED_AT")" \
    || abort "closure sweep received invalid AUDIT_STARTED_AT '$AUDIT_STARTED_AT' (expected ISO UTC timestamp)"

  # A zero-data weekday cannot prove either fidelity or recurrence. Fail
  # closed before listing issues so it neither changes GitHub nor advances a
  # closure watch; the next observed audit supplies the needed evidence.
  if [[ "${STRATEGY_COUNT:-}" == "0" && "${TRADE_COUNT:-}" == "0" ]]; then
    log "closure sweep: skipped weekday zero-data audit; no closure verification actions were taken"
    return 0
  fi

  # Build date-free title signatures from every raw Cat-F finding, before the
  # arming gate. A real recurrence remains a recurrence while its detector is
  # soaking.
  if [[ "${CAT_F_COUNT:-0}" -gt 0 ]]; then
    while IFS= read -r line; do
      local finding_kind strategy_id instrument title_sig
      [[ -z "$line" ]] && continue
      finding_kind="$(printf '%s' "$line" | grep -oE 'F_(BUG|COPY)_[A-Z_]+' | head -1)"
      strategy_id="$(printf '%s' "$line" | grep -oE 'Strategy [0-9]+' | head -1 | awk '{print $2}')"
      instrument="$(cat_f_instrument "$line")"
      [[ -z "$finding_kind" || -z "$strategy_id" ]] && continue
      title_sig="$(title_signature "[Post-Market $AUDIT_DATE] $finding_kind: Strategy $strategy_id $instrument")"
      occurrence_signature="$(cat_f_occurrence_signature "$line")"
      [[ -n "$occurrence_signature" ]] || continue
      [[ -n "$title_sig" ]] || continue
      TODAY_SIGS+="$title_sig"$'\n'
      TODAY_EVIDENCE+="$title_sig|$line"$'\n'
      TODAY_OCCURRENCE_SIGNATURES+="$title_sig|$occurrence_signature"$'\n'
    done <<< "${CAT_F_LINES:-}"
  fi
  if [[ "${CSV_SKIPPED:-false}" == "true" ]]; then
    sig="$(title_signature "[Audit Degraded $AUDIT_DATE] NT CSV cross-reference skipped")"
    TODAY_SIGS+="$sig"$'\n'
    TODAY_EVIDENCE+="$sig|AUDIT_CSV_SKIPPED=true"$'\n'
    TODAY_OCCURRENCE_SIGNATURES+="$sig|AUDIT_DEGRADED NT_CSV"$'\n'
  fi
  if [[ "${LIVE_BAR_DEGRADED:-false}" == "true" ]]; then
    sig="$(title_signature "[Audit Degraded $AUDIT_DATE] exact live-bar provenance unavailable")"
    TODAY_SIGS+="$sig"$'\n'
    TODAY_EVIDENCE+="$sig|${LIVE_BAR_DEGRADED_MARKER:-AUDIT_LIVE_BAR_DEGRADED=true}"$'\n'
    TODAY_OCCURRENCE_SIGNATURES+="$sig|AUDIT_DEGRADED LIVE_BARS"$'\n'
  fi

  rehydrate_reopened_sigs

  window_start="$(date -u -j -v-7d -f '%Y-%m-%d' "$AUDIT_DATE" '+%Y-%m-%d' 2>/dev/null || date -u -d "$AUDIT_DATE -7 days" '+%Y-%m-%d' 2>/dev/null)"
  [[ "$window_start" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || abort "could not calculate closure verification window (got '$window_start')"

  fidelity_list="$(
    $PMAUDIT_GH_CMD issue list --repo "$REPO" --state closed --label execution-fidelity \
      --search "closed:>=$window_start" --json number,title,closedAt,labels --limit 50
  )"
  fidelity_exit=$?
  degraded_list="$(
    $PMAUDIT_GH_CMD issue list --repo "$REPO" --state closed --label audit-degraded \
      --search "closed:>=$window_start" --json number,title,closedAt,labels --limit 50
  )"
  degraded_exit=$?
  if [[ "$fidelity_exit" -ne 0 || "$degraded_exit" -ne 0 ]]; then
    log "closure sweep list FAILED (fidelity=$fidelity_exit degraded=$degraded_exit)"
    send_recurrence_telegram "CLOSURE-SWEEP-FAIL" "Closed-issue list failed; no closure verification actions were taken." || true
    return 0
  fi
  closed_issues="$(printf '%s\n%s\n' "$fidelity_list" "$degraded_list" | /usr/bin/jq -sce \
    'if all(.[]; type == "array") then add | unique_by(.number) | sort_by(.closedAt, .number) else error("closed issue list was not arrays") end')" || {
      log "closure sweep list returned invalid JSON; no closure verification actions were taken"
      send_recurrence_telegram "CLOSURE-SWEEP-FAIL" "Closed-issue list returned invalid JSON; no closure verification actions were taken." || true
      return 0
    }

  while IFS= read -r issue_json; do
    ((processed++))
    if [[ "$processed" -gt 50 ]]; then
      log "closure sweep truncated after 50 closed issues"
      break
    fi
    issue="$(printf '%s\n' "$issue_json" | /usr/bin/jq -r '.number // empty')"
    title="$(printf '%s\n' "$issue_json" | /usr/bin/jq -r '.title // empty')"
    closed_at="$(printf '%s\n' "$issue_json" | /usr/bin/jq -r '.closedAt // empty')"
    [[ "$issue" =~ ^[0-9]+$ && -n "$title" ]] || { log "closure sweep: ignored malformed closed issue row"; continue; }
    if printf '%s\n' "$issue_json" | /usr/bin/jq -e '[.labels[]? | if type == "object" then .name else . end] | index("umbrella") != null' >/dev/null 2>&1; then
      continue
    fi
    closed_date="${closed_at:0:10}"
    [[ "$closed_date" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { log "closure sweep: #$issue has invalid closedAt '$closed_at'"; continue; }
    [[ "$closed_date" < "$window_start" ]] && continue
    closed_at_key="$(iso_utc_sort_key "$closed_at")" || { log "closure sweep: #$issue has invalid closedAt '$closed_at'"; continue; }
    if [[ "$closed_at_key" > "$audit_started_at_key" || "$closed_at_key" == "$audit_started_at_key" ]]; then
      log "closure sweep: #$issue closed at or after this audit started; awaiting a later audit"
      continue
    fi
    sig="$(title_signature "$title")"
    [[ -n "$sig" ]] || continue

    layer="unobservable"
    layer_ran=false
    if [[ "$title" == "[Audit Degraded "*" exact live-bar provenance unavailable" ]]; then
      layer="live-bars"
      [[ "${LIVE_BAR_DEGRADED:-false}" != "true" ]] && layer_ran=true
    elif [[ "$title" == "[Audit Degraded "* ]]; then
      layer="NT-CSV"
      [[ "${CSV_SKIPPED:-false}" != "true" ]] && layer_ran=true
    elif [[ "$title" == "[Post-Market "* ]]; then
      layer="DB/fidelity"
      [[ "${DB_PROBE_OK:-false}" == "true" ]] && layer_ran=true
    fi

    if grep -Fqx -- "$sig" <<< "$TODAY_SIGS"; then
      evidence="$(today_evidence_for_sig "$sig")"
      occurrence_signature="$(today_occurrence_signature_for_title_sig "$sig")"
      [[ -n "$occurrence_signature" ]] || { log "closure sweep: missing canonical occurrence signature for $sig"; continue; }
      # Registry hits belong to the umbrella recurrence path below.  A daily
      # issue closed before promotion must not be revived ahead of that route.
      umbrella_issue="$(recurring_umbrella_issue "$occurrence_signature")"
      if [[ -n "$umbrella_issue" ]]; then
        log "closure sweep: $sig is owned by umbrella #$umbrella_issue; skipping daily reopen"
        continue
      fi
      # This covers both a prior same-day successful reopen rehydrated from the
      # ledger and another sticky closed-list row with the same title signature.
      reopened_issue="$(reopened_issue_for_sig "$sig")"
      if [[ -n "$reopened_issue" ]]; then
        issue_list_add "$reopened_issue"
        log "closure sweep: #$reopened_issue already reopened for recurring $sig"
        continue
      fi
      comment_body="## Closure verification recurrence — [$AUDIT_DATE](https://github.com/$REPO/issues?q=$AUDIT_DATE)

This closed issue's signature recurred in today's post-market audit and has been reopened.

**Signature:** $occurrence_signature

## Today's matching evidence

\`\`\`
$evidence
\`\`\`"
      # gh issue reopen supports --comment. Keep reopen plus the recurrence
      # documentation in one invocation so failure cannot leave a reopened,
      # undocumented issue behind.
      reopen_output="$( $PMAUDIT_GH_CMD issue reopen "$issue" --repo "$REPO" --comment "$comment_body" 2>&1 )"
      reopen_exit=$?
      if [[ "$reopen_exit" -eq 0 ]]; then
        append_occurrence "$AUDIT_DATE" "$occurrence_signature" "reopen" "$issue"
        REOPENED_SIGS+="$sig|$issue"$'\n'
        issue_list_add "$issue"
        log "closure sweep: reopened #$issue for recurring $sig"
      else
        log "closure sweep: reopen-with-comment failed for #$issue: $reopen_output"
        send_recurrence_telegram "CLOSURE-SWEEP-ALARM" "Could not reopen and document #$issue for recurring $sig; fresh filing remains enabled." || true
      fi
    elif closure_watch_has_final "$issue" "$closed_at"; then
      # A final applies only to this exact close event. It is deliberately
      # checked after recurrence, because a later recurrence must reopen a
      # previously finalized watch during the seven-day closed window.
      continue
    elif [[ "$layer_ran" == "true" ]]; then
      # A day-one same-date green write is terminal. If an interrupted old
      # completion ever left a second green row without final, retry the
      # combined completion rather than letting that row suppress repair.
      green_count="$(closure_green_date_count "$issue" "$closed_at")"
      if closure_watch_has_green_date "$issue" "$closed_at" "$AUDIT_DATE"; then
        if [[ "$green_count" -le 1 ]]; then
          log "closure sweep: #$issue already has green evidence for $AUDIT_DATE"
          continue
        fi
        day="$green_count"
      else
        day=$((green_count + 1))
      fi
      green_body="✅ closure-verification: $AUDIT_DATE audit green for this signature (day $day since close)"
      if [[ "$day" -ge 2 ]]; then
        # Day two is one atomic completion: no green/final ledger evidence is
        # durable until the one GitHub comment contains both statements.
        final_body="✅ closure-verification: 2 green trading days — watch ended for this signature."
        if comment_on_github_issue "$issue" "$green_body

$final_body"; then
          if ! append_closure_completion "$AUDIT_DATE" "$issue" "$closed_at" "$sig"; then
            log "closure sweep: could not persist day-2 completion ledger for #$issue"
            send_recurrence_telegram "CLOSURE-SWEEP-ALARM" "Day-2 closure-verification ledger persistence failed for #$issue; retry will resume later." || true
          fi
        else
          log "closure sweep: day-2 completion comment failed for #$issue"
          send_recurrence_telegram "CLOSURE-SWEEP-ALARM" "Day-2 closure-verification completion comment failed for #$issue; retry will resume later." || true
        fi
      elif comment_on_github_issue "$issue" "$green_body"; then
        append_closure_watch "$AUDIT_DATE" "$issue" "$closed_at" "$sig" "closure_green"
      else
        log "closure sweep: green comment failed for #$issue"
        send_recurrence_telegram "CLOSURE-SWEEP-ALARM" "Closure-verification green comment failed for #$issue." || true
      fi
    else
      log "closure sweep: no-data day for $layer on #$issue"
    fi
  done < <(printf '%s\n' "$closed_issues" | /usr/bin/jq -c '.[]')
}

# Return the number of distinct prior dates for this exact signature in the
# inclusive 14-day window. dedup_skip is deliberately excluded: rerunning an
# audit must not manufacture a recurrence.
occurrence_prior_date_count() {
  # Pin C collation so the ISO-date `[[ < ]]` / `[[ > ]]` window comparisons
  # below are locale-independent (bash string operators use strcoll, not fixed
  # ASCII order). YYYY-MM-DD sorts identically under C, but pinning removes the
  # dependency on the ambient cron locale for money-path window math.
  local LC_ALL=C
  local signature="$1"
  local ledger_line parsed_line row_date row_signature action
  local dates=""

  [[ -f "$OCCURRENCE_LEDGER" ]] || { printf '0\n'; return; }

  while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
    [[ -z "$ledger_line" ]] && continue
    parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
      'select((.date? | type) == "string" and
              (.date | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
              (.signature? | type) == "string" and
              (.action? | type) == "string" and
              (.action == "fresh" or .action == "umbrella_comment" or .action == "dedup_skip" or .action == "soak" or .action == "reopen") and
              has("issue") and
              (.issue == null or ((.issue | type) == "number" and .issue == (.issue | floor) and .issue >= 1)))' 2>/dev/null)"
    if [[ $? -ne 0 || -z "$parsed_line" ]]; then
      log "ledger: ignored malformed occurrence row: ${ledger_line:0:200}"
      continue
    fi

    row_date="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.date')"
    row_signature="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.signature')"
    action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
    if [[ "$row_signature" == "$signature" && "$action" != "dedup_skip" &&
          ( "$row_date" == "$OCCURRENCE_WINDOW_START" || "$row_date" > "$OCCURRENCE_WINDOW_START" ) &&
          "$row_date" < "$AUDIT_DATE" ]]; then
      dates+="$row_date"$'\n'
    fi
  done < "$OCCURRENCE_LEDGER"

  if [[ -z "$dates" ]]; then
    printf '0\n'
  else
    printf '%s' "$dates" | sort -u | grep -c .
  fi
}

# The most recent well-formed registry row for a signature identifies its
# umbrella. Malformed rows are observable and ignored rather than trusted.
recurring_umbrella_issue() {
  local signature="$1"
  local registry_line parsed_line row_signature last_issue=""

  [[ -f "$RECURRING_REGISTRY" ]] || return 0
  while IFS= read -r registry_line || [[ -n "$registry_line" ]]; do
    [[ -z "$registry_line" ]] && continue
    # Canonical schema field is `umbrella_issue` (State/recurring_signatures.jsonl
    # and Audit.md §4b both key on it). Reading `.umbrella_issue` — not a private
    # `.issue` field — is what lets the pipeline route recurrences of the 6
    # operator-curated umbrellas (#343/#366/…) instead of re-promoting duplicates.
    parsed_line="$(printf '%s\n' "$registry_line" | /usr/bin/jq -ce \
      'select((.signature? | type) == "string" and
              (.umbrella_issue? | type) == "number" and .umbrella_issue == (.umbrella_issue | floor) and .umbrella_issue >= 1)' 2>/dev/null)"
    if [[ $? -ne 0 || -z "$parsed_line" ]]; then
      log "recurrence registry: ignored malformed row: ${registry_line:0:200}"
      continue
    fi
    row_signature="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.signature')"
    [[ "$row_signature" == "$signature" ]] && last_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.umbrella_issue')"
  done < "$RECURRING_REGISTRY"
  printf '%s\n' "$last_issue"
}

# Append a promotion row in the canonical recurring_signatures.jsonl schema
# ({signature, umbrella_issue, first_seen, occurrence_count, prior_issues, notes})
# so both filing surfaces read/write the same shape. prior_issues + first_seen
# are reconstructed from the in-window fresh-file ledger rows for this signature.
append_recurring_umbrella() {
  local LC_ALL=C  # locale-independent ISO-date window comparisons (see occurrence_prior_date_count)
  local signature="$1"
  local umbrella_issue="$2"
  local occurrence_count="$3"
  local ledger_line parsed_line row_sig row_action row_date row_issue
  local prior_issues="[]" first_seen="$AUDIT_DATE" row
  [[ "$umbrella_issue" =~ ^[0-9]+$ ]] || abort "recurrence registry received non-numeric issue '$umbrella_issue'"
  [[ "$occurrence_count" =~ ^[0-9]+$ ]] || abort "recurrence registry received non-numeric occurrence_count '$occurrence_count'"

  if [[ -f "$OCCURRENCE_LEDGER" ]]; then
    while IFS= read -r ledger_line || [[ -n "$ledger_line" ]]; do
      [[ -z "$ledger_line" ]] && continue
      parsed_line="$(printf '%s\n' "$ledger_line" | /usr/bin/jq -ce \
        'select((.date? | type)=="string" and (.date|test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")) and
                (.signature? | type)=="string" and (.action?|type)=="string" and
                (.issue|type)=="number")' 2>/dev/null)" || parsed_line=""
      [[ -z "$parsed_line" ]] && continue
      row_sig="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.signature')"
      row_action="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.action')"
      row_date="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.date')"
      [[ "$row_sig" == "$signature" && "$row_action" == "fresh" &&
         ( "$row_date" == "$OCCURRENCE_WINDOW_START" || "$row_date" > "$OCCURRENCE_WINDOW_START" ) &&
         "$row_date" < "$AUDIT_DATE" ]] || continue
      row_issue="$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.issue')"
      prior_issues="$(printf '%s\n' "$prior_issues" | /usr/bin/jq -c --argjson i "$row_issue" '. + [$i]')"
      [[ "$row_date" < "$first_seen" ]] && first_seen="$row_date"
    done < "$OCCURRENCE_LEDGER"
  fi

  row="$(/usr/bin/jq -nc --arg signature "$signature" --argjson umbrella_issue "$umbrella_issue" \
    --arg first_seen "$first_seen" --argjson occurrence_count "$occurrence_count" \
    --argjson prior_issues "$prior_issues" \
    --arg notes "Auto-promoted by post_market_audit_pipeline.sh on $AUDIT_DATE after 3 distinct occurrences in the trailing 14 days (#978)." \
    '{signature:$signature, umbrella_issue:$umbrella_issue, first_seen:$first_seen, occurrence_count:$occurrence_count, prior_issues:$prior_issues, notes:$notes}')" \
    || abort "could not build recurring registry JSON row"
  if ! mkdir -p "$(dirname "$RECURRING_REGISTRY")" || ! printf '%s\n' "$row" >> "$RECURRING_REGISTRY"; then
    abort "could not append recurring registry row to $RECURRING_REGISTRY"
  fi
}

create_github_issue() {
  local title="$1"
  local labels="$2"
  local body="$3"
  local body_file output create_exit issue_num

  body_file="$(mktemp -t pmaudit_body.XXXXXX)" || return 1
  if ! printf '%s\n' "$body" > "$body_file"; then
    rm -f "$body_file"
    return 1
  fi
  output="$(
    $PMAUDIT_GH_CMD issue create \
      --repo "$REPO" \
      --title "$title" \
      --label "$labels" \
      --body-file "$body_file" 2>&1
  )"
  create_exit=$?
  # Best-effort temp-file cleanup — MUST NOT be fatal. This function is called
  # inside `created_issue="$(create_github_issue ...)"`, so an `abort` here would
  # only exit the command-substitution subshell: the created GitHub issue would
  # never be printed back, append_recurring_umbrella would never register a just-
  # promoted umbrella, and record_recurrence would file a second orphaned,
  # registry-untracked duplicate. A leaked temp file is harmless; a lost issue
  # number is not.
  rm -f "$body_file" 2>/dev/null || log "warning: could not remove temp body file $body_file (harmless leak)"
  if [[ "$create_exit" -ne 0 ]]; then
    log "gh issue create FAILED for $title (exit=$create_exit): $output"
    return 1
  fi
  issue_num="$(printf '%s' "$output" | grep -oE '#[0-9]+|/[0-9]+$' | head -1 | tr -d '/#')"
  if ! [[ "$issue_num" =~ ^[0-9]+$ ]]; then
    log "gh issue create returned no issue number for $title: $output"
    return 1
  fi
  printf '%s\n' "$issue_num"
}

comment_on_github_issue() {
  local issue="$1"
  local body="$2"
  local body_file output comment_exit
  body_file="$(mktemp -t pmaudit_comment.XXXXXX)" || return 1
  if ! printf '%s\n' "$body" > "$body_file"; then
    rm -f "$body_file"
    return 1
  fi
  output="$(
    $PMAUDIT_GH_CMD issue comment "$issue" --repo "$REPO" --body-file "$body_file" 2>&1
  )"
  comment_exit=$?
  rm -f "$body_file" || abort "could not remove GitHub comment body file"
  if [[ "$comment_exit" -ne 0 ]]; then
    log "gh issue comment FAILED for #$issue (exit=$comment_exit): $output"
    return 1
  fi
}

umbrella_state() {
  local issue="$1"
  local output view_exit state
  output="$(
    $PMAUDIT_GH_CMD issue view "$issue" --repo "$REPO" --json state 2>&1
  )"
  view_exit=$?
  [[ "$view_exit" -eq 0 ]] || return 1
  state="$(printf '%s\n' "$output" | /usr/bin/jq -r 'if type == "object" then .state // empty else . end' 2>/dev/null)"
  printf '%s\n' "$state"
}

send_recurrence_telegram() {
  local event="$1"
  local message="$2"
  local tg_cmd_array=()
  read -ra tg_cmd_array <<<"$PMAUDIT_TELEGRAM_CMD"
  if [[ ${#tg_cmd_array[@]} -eq 0 ]]; then
    log "Telegram recurrence $event could not be sent: PMAUDIT_TELEGRAM_CMD is empty"
    return 1
  fi
  "${tg_cmd_array[@]}" "$event" 0 "$message" 0 0 "$AUDIT_DATE" 1>&2 || {
    log "Telegram recurrence $event send failed"
    return 1
  }
}

# File a fresh occurrence, or promote/comment an umbrella on the third
# distinct date. Callers perform the date-title dedup check before this.
record_recurrence() {
  local signature="$1"
  local fresh_title="$2"
  local fresh_labels="$3"
  local fresh_body="$4"
  local umbrella_title="$5"
  local umbrella_labels="$6"
  local prior_dates occurrence_number umbrella_issue state comment_body created_issue

  prior_dates="$(occurrence_prior_date_count "$signature")"
  occurrence_number=$((prior_dates + 1))

  # A signature already on the recurring registry is a KNOWN recurrence: route
  # to its umbrella immediately, regardless of ledger count. This mirrors
  # Audit.md §4b (registry hit → comment) and is what stops the daily re-file
  # treadmill for the operator-curated umbrellas (#343/#366/…), whose ledger
  # history is empty at rollout. An OPEN umbrella comment short-circuits;
  # CLOSED/unverified/comment-fail falls through to a fresh file + alarm
  # (a duplicate is recoverable; a lost recurrence is not).
  umbrella_issue="$(recurring_umbrella_issue "$signature")"
  if [[ -n "$umbrella_issue" ]]; then
    state="$(umbrella_state "$umbrella_issue")"
    if [[ "$state" == "OPEN" ]]; then
      comment_body="## Recurrence occurrence #$occurrence_number — $AUDIT_DATE

**Signature:** $signature

This recurrence was observed by post_market_audit_pipeline.sh."
      if comment_on_github_issue "$umbrella_issue" "$comment_body"; then
        append_occurrence "$AUDIT_DATE" "$signature" "umbrella_comment" "$umbrella_issue"
        ISSUE_LIST="$ISSUE_LIST #$umbrella_issue"
        return 0
      fi
      send_recurrence_telegram "RECURRENCE-ALARM" "Umbrella #$umbrella_issue comment failed for $signature; filing fresh occurrence." || true
    else
      send_recurrence_telegram "RECURRENCE-ALARM" "Umbrella #$umbrella_issue is ${state:-unverified}, not OPEN, for $signature; filing fresh occurrence." || true
    fi
  elif [[ "$occurrence_number" -ge 3 ]]; then
    # Genuinely new signature crossing the 3rd-distinct-date threshold: promote.
    created_issue="$(create_github_issue "$umbrella_title" "$umbrella_labels" "## Recurring Post-Market Finding

**Signature:** $signature
**Promotion:** occurrence #$occurrence_number on $AUDIT_DATE

This umbrella is the recurrence record for this exact date-free signature.")"
    if [[ -n "$created_issue" ]]; then
      append_recurring_umbrella "$signature" "$created_issue" "$occurrence_number"
      comment_body="## Recurrence occurrence #$occurrence_number — $AUDIT_DATE

**Signature:** $signature

Promotion created this umbrella from the third distinct occurrence date."
      if comment_on_github_issue "$created_issue" "$comment_body"; then
        append_occurrence "$AUDIT_DATE" "$signature" "umbrella_comment" "$created_issue"
        ISSUE_LIST="$ISSUE_LIST #$created_issue"
        send_recurrence_telegram "RECURRENCE-PROMOTED" "Umbrella #$created_issue created for $signature (occurrence #$occurrence_number)." || true
        return 0
      fi
      send_recurrence_telegram "RECURRENCE-ALARM" "New umbrella #$created_issue comment failed for $signature; filing fresh occurrence." || true
    else
      send_recurrence_telegram "RECURRENCE-ALARM" "Umbrella creation failed for $signature; filing fresh occurrence." || true
    fi
  fi

  created_issue="$(create_github_issue "$fresh_title" "$fresh_labels" "$fresh_body")"
  if [[ -n "$created_issue" ]]; then
    append_occurrence "$AUDIT_DATE" "$signature" "fresh" "$created_issue"
    ISSUE_LIST="$ISSUE_LIST #$created_issue"
    log "filed: #$created_issue for $fresh_title"
  else
    GH_FAILED=1
  fi
}

# Return FILE, SOAK <n>, or ARM for a Category F detector. The registry is an
# append-only JSONL log: the last valid row for a detector is authoritative.
arming_decision() {
  local finding_kind="$1"
  local audit_date="$2"
  local grandfathered="F_BUG_ACCOUNT_COLLISION F_BUG_DIRECTION_MISMATCH F_BUG_EXTRA_TRADES F_BUG_PHANTOM_DB_FILL F_BUG_PHANTOM_TRADES F_BUG_RACE_FILL_MISS F_COPY_TRADE_PNL_DIVERGENCE"
  local registry_line parsed_line last_row="" status n sessions_json new_n new_sessions first_seen new_row

  # A missing registry preserves the pre-#980 filing behavior exactly.
  if [[ ! -f "$ARMING_REGISTRY" ]]; then
    echo "FILE"
    return
  fi

  while IFS= read -r registry_line || [[ -n "$registry_line" ]]; do
    [[ -z "$registry_line" ]] && continue
    parsed_line="$(printf '%s\n' "$registry_line" | /usr/bin/jq -ce \
      'select((.finding_type? | type) == "string" and
              (.status? == "soak" or .status? == "armed") and
              (.first_seen? | type) == "string" and
              (.sessions_seen? | type) == "number" and
              (.sessions_seen >= 0 and .sessions_seen == (.sessions_seen | floor)) and
              (.sessions? | type) == "array")' 2>/dev/null)"
    if [[ $? -ne 0 || -z "$parsed_line" ]]; then
      log "arming: skipped malformed registry line: ${registry_line:0:200}"
      continue
    fi

    if [[ "$(printf '%s\n' "$parsed_line" | /usr/bin/jq -r '.finding_type')" == "$finding_kind" ]]; then
      last_row="$parsed_line"
    fi
  done < "$ARMING_REGISTRY"

  # Mature detectors never enter observe-only mode, regardless of any stale
  # or corrupt state that may have been recorded for them.
  if [[ " $grandfathered " == *" $finding_kind "* ]]; then
    echo "FILE"
    return
  fi

  if [[ -n "$last_row" ]]; then
    status="$(printf '%s\n' "$last_row" | /usr/bin/jq -r '.status')"
    if [[ "$status" == "armed" ]]; then
      echo "FILE"
      return
    fi

    # The parse guard above restricts status to soak|armed, so this is the
    # explicit soak state required before any finding can be suppressed.
    n="$(printf '%s\n' "$last_row" | /usr/bin/jq -r '.sessions_seen')"
    sessions_json="$(printf '%s\n' "$last_row" | /usr/bin/jq -c '.sessions')"
    if printf '%s\n' "$sessions_json" | /usr/bin/jq -e --arg date "$audit_date" 'index($date) != null' >/dev/null 2>&1; then
      echo "SOAK $n"
      return
    fi

    new_n=$((n + 1))
    new_sessions="$(printf '%s\n' "$sessions_json" | /usr/bin/jq -c --arg date "$audit_date" '. + [$date]')"
    first_seen="$(printf '%s\n' "$last_row" | /usr/bin/jq -r '.first_seen')"
    if [[ "$new_n" -ge 3 ]]; then
      new_row="$(/usr/bin/jq -nc --arg finding_type "$finding_kind" --arg first_seen "$first_seen" \
        --arg status "armed" --argjson sessions_seen "$new_n" --argjson sessions "$new_sessions" \
        --arg armed_on "$audit_date" '{finding_type:$finding_type, first_seen:$first_seen, status:$status, sessions_seen:$sessions_seen, sessions:$sessions, armed_on:$armed_on}')"
      if ! mkdir -p "$(dirname "$ARMING_REGISTRY")" || ! printf '%s\n' "$new_row" >> "$ARMING_REGISTRY"; then
        log "arming: failed to append armed registry row for $finding_kind"
        echo "FILE"
        return
      fi
      echo "ARM"
      return
    fi

    new_row="$(/usr/bin/jq -nc --arg finding_type "$finding_kind" --arg first_seen "$first_seen" \
      --arg status "soak" --argjson sessions_seen "$new_n" --argjson sessions "$new_sessions" \
      --argjson armed_on null '{finding_type:$finding_type, first_seen:$first_seen, status:$status, sessions_seen:$sessions_seen, sessions:$sessions, armed_on:$armed_on}')"
    if ! mkdir -p "$(dirname "$ARMING_REGISTRY")" || ! printf '%s\n' "$new_row" >> "$ARMING_REGISTRY"; then
      log "arming: failed to append soak registry row for $finding_kind"
      echo "FILE"
      return
    fi
    echo "SOAK $new_n"
    return
  fi

  new_row="$(/usr/bin/jq -nc --arg finding_type "$finding_kind" --arg first_seen "$audit_date" \
    --arg status "soak" --argjson sessions_seen 1 --argjson sessions "[\"$audit_date\"]" \
    --argjson armed_on null '{finding_type:$finding_type, first_seen:$first_seen, status:$status, sessions_seen:$sessions_seen, sessions:$sessions, armed_on:$armed_on}')"
  if ! mkdir -p "$(dirname "$ARMING_REGISTRY")" || ! printf '%s\n' "$new_row" >> "$ARMING_REGISTRY"; then
    log "arming: failed to append initial soak registry row for $finding_kind"
    echo "FILE"
    return
  fi
  echo "SOAK 1"
}

# ────────────────────────────────────────────────────────────────────────
# Step 1 — Run the audit on ralph-live, capture full stdout
# ────────────────────────────────────────────────────────────────────────
log "step1: running audit on ralph-live for $AUDIT_DATE"

# Invoke audit command as argv — no eval reparse. `read -ra` splits
# PMAUDIT_AUDIT_CMD on whitespace into a token array. Pre-#307 the script
# eval'd `$PMAUDIT_AUDIT_CMD`, which silently re-interpreted any embedded
# `;`, `(`, backtick, or single-quote in the constructed string (same
# class of bug #305 fixed for DB_CMD). Default tokens form a clean
# ssh-to-ralph-live invocation; tests substitute `bash $TMPDIR/mock_audit.sh`.
read -ra AUDIT_CMD_ARRAY <<<"$PMAUDIT_AUDIT_CMD"
[[ ${#AUDIT_CMD_ARRAY[@]} -gt 0 ]] || abort "PMAUDIT_AUDIT_CMD is empty — refusing to silently fall through audit step"

AUDIT_OUTPUT="$("${AUDIT_CMD_ARRAY[@]}" 2>&1)" || {
  AUDIT_EXIT=$?
  log "audit script exited $AUDIT_EXIT; output below"
  printf '%s\n' "$AUDIT_OUTPUT" >&2
  abort "audit script failed (exit=$AUDIT_EXIT)"
}

# Sanity: audit output must contain SESSION SUMMARY block; otherwise the
# script bombed silently and we'd silently report 0 bugs.
if ! printf '%s' "$AUDIT_OUTPUT" | grep -q 'SESSION SUMMARY'; then
  log "audit output missing SESSION SUMMARY — refusing to proceed"
  printf '%s\n' "$AUDIT_OUTPUT" >&2
  abort "audit output looks malformed"
fi

# ────────────────────────────────────────────────────────────────────────
# Step 2 — Parse audit output
# ────────────────────────────────────────────────────────────────────────
# Format-stable markers from post_market_audit.py:
#   "  Strategies with trades: N"     ← STRATEGY_COUNT
#   "  Total live trades: N"          ← TRADE_COUNT
#   "AUDIT_CSV_SKIPPED=true"          ← CSV_SKIPPED
#   "  [F_BUG_*] Strategy N (...)" or "[F_COPY_*] Strategy N (...)" ← Cat F findings
#   "  Phantom DB fills (Ralph Filled, no NT exec): N"
#   "  Race-condition misses (NT exec, no Ralph row): N"
log "step2: parsing audit output"

# Strategy count (with trades) — primary fidelity-cohort number.
STRATEGY_COUNT="$(printf '%s' "$AUDIT_OUTPUT" \
  | grep -E '^\s+Strategies with trades:' \
  | head -1 \
  | awk -F': ' '{print $2}' \
  | tr -d ' \n')"
STRATEGY_COUNT="${STRATEGY_COUNT:-0}"

TRADE_COUNT="$(printf '%s' "$AUDIT_OUTPUT" \
  | grep -E '^\s+Total live trades:' \
  | head -1 \
  | awk -F': ' '{print $2}' \
  | tr -d ' \n')"
TRADE_COUNT="${TRADE_COUNT:-0}"

# Cat F bug lines — one per finding under "EXECUTION-LOGIC BUGS (CATEGORY F)".
# The script emits lines like:
#   "  [F_BUG_EXTRA_TRADES] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)"
CAT_F_LINES="$(printf '%s' "$AUDIT_OUTPUT" \
  | grep -E '^\s*\[F_(BUG|COPY)_[A-Z_]+\] Strategy [0-9]+' || true)"
if [[ -z "$CAT_F_LINES" ]]; then
  CAT_F_COUNT=0
else
  CAT_F_COUNT="$(printf '%s\n' "$CAT_F_LINES" | wc -l | tr -d ' ')"
fi

# CSV-skipped marker — same convention as Audit.md Step 3f.
if printf '%s' "$AUDIT_OUTPUT" | grep -q '^AUDIT_CSV_SKIPPED=true$'; then
  CSV_SKIPPED=true
else
  CSV_SKIPPED=false
fi
# #1661: the producer emits this authoritative marker when exact live-bar
# provenance is missing, invalid, stale, or conflicts with the selected source.
# Preserve it through the outer verdict instead of letting zero Category-F
# findings become a false PASS.
if printf '%s' "$AUDIT_OUTPUT" | grep -q '^AUDIT_LIVE_BAR_DEGRADED=true'; then
  LIVE_BAR_DEGRADED=true
  LIVE_BAR_DEGRADED_MARKER="$(printf '%s\n' "$AUDIT_OUTPUT" | grep '^AUDIT_LIVE_BAR_DEGRADED=true' | head -1)"
else
  LIVE_BAR_DEGRADED=false
  LIVE_BAR_DEGRADED_MARKER=""
fi
if printf '%s' "$AUDIT_OUTPUT" | grep -q '^AUDIT_EXECUTION_OUTCOME_DEGRADED=true'; then
  EXECUTION_OUTCOME_DEGRADED=true
else
  EXECUTION_OUTCOME_DEGRADED=false
fi
if printf '%s' "$AUDIT_OUTPUT" | grep -q '^AUDIT_VERDICT=PARTIAL$'; then
  AUDIT_PRODUCER_PARTIAL=true
else
  AUDIT_PRODUCER_PARTIAL=false
fi

# NT cross-reference summary numbers (informational; also rolled into BUG_COUNT
# via the orphan/phantom DB query below).
NT_PHANTOM_FILLS="$(printf '%s' "$AUDIT_OUTPUT" \
  | grep -E 'Phantom DB fills' | head -1 | grep -oE '[0-9]+$' || true)"
NT_RACE_MISSES="$(printf '%s' "$AUDIT_OUTPUT" \
  | grep -E 'Race-condition misses' | head -1 | grep -oE '[0-9]+$' || true)"
NT_PHANTOM_FILLS="${NT_PHANTOM_FILLS:-0}"
NT_RACE_MISSES="${NT_RACE_MISSES:-0}"

log "parsed: strategies=$STRATEGY_COUNT trades=$TRADE_COUNT cat_f=$CAT_F_COUNT csv_skipped=$CSV_SKIPPED live_bar_degraded=$LIVE_BAR_DEGRADED execution_outcome_degraded=$EXECUTION_OUTCOME_DEGRADED producer_partial=$AUDIT_PRODUCER_PARTIAL"

# ────────────────────────────────────────────────────────────────────────
# Step 3 — DB-side orphan + phantom counts (authoritative DB reconciler)
# ────────────────────────────────────────────────────────────────────────
log "step3: querying ralph-live DB for orphan + phantom counts"

# Single SQL block returns "ORPHAN_COUNT|PHANTOM_COUNT" on one line.
# Both queries exclude the bench cohort per Audit.md Step 3b/3c (F6).
DB_SQL="WITH orphans AS (
  SELECT COUNT(*) AS c
  FROM nt_executions
  WHERE nt_time::date = '$AUDIT_DATE'
    AND classification = 'orphan'
    AND EXISTS (
      SELECT 1 FROM sim_accounts sa
      WHERE (LOWER(sa.name) = LOWER(nt_executions.account)
          OR LOWER(sa.broker_account_name) = LOWER(nt_executions.account))
        AND (sa.role <> 'bench' OR sa.role IS NULL)
    )
), phantoms AS (
  SELECT COUNT(*) AS c
  FROM live_orders o
  JOIN live_strategies ls ON ls.id = o.live_strategy_id
  JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  WHERE o.status = 'Filled'
    AND o.created_at::date = '$AUDIT_DATE'
    AND (sa.role <> 'bench' OR sa.role IS NULL)
    AND NOT EXISTS (
      SELECT 1 FROM nt_executions e
      WHERE e.matched_order_id = o.id
    )
)
SELECT orphans.c || '|' || phantoms.c FROM orphans, phantoms;"

# Invoke DB command with SQL on stdin — no eval. `read -ra` splits
# PMAUDIT_DB_CMD on whitespace into a token array, then we pipe SQL
# through. Pre-#305 the script wrapped SQL in `-c "..."` and eval'd a
# constructed string; bash reparsed the multi-line WITH ... SELECT block
# and produced silent failures whenever the inner string contained `(`,
# newlines, or single quotes (which it always did). Default tokens
# (`ssh ralph-live PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -t -A`)
# form an ssh invocation that streams local stdin to remote psql.
#
# Override authors: PMAUDIT_DB_CMD must be whitespace-tokenizable. No
# embedded quoted args like `ssh ralph-live "psql -d foo bar"` — `read -ra`
# splits on whitespace and treats quotes as literal characters.
read -ra DB_CMD_ARRAY <<<"$PMAUDIT_DB_CMD"

# Empty-config guard. Without this, `"${DB_CMD_ARRAY[@]}"` expands to
# nothing, the pipe consumer disappears, printf SIGPIPEs, DB_RAW ends
# up empty, both counts default to 0 — silent PASS on a misconfiguration.
[[ ${#DB_CMD_ARRAY[@]} -gt 0 ]] || abort "PMAUDIT_DB_CMD is empty — refusing to silently default orphan/phantom counts"

# Capture stderr SEPARATELY (not 2>&1). The previous design merged
# stderr into stdout, and the downstream regex defense
# (`[[ ... =~ ^[0-9]+$ ]] || COUNT=0`) silently re-cast warning text
# (psql NOTICEs, ssh connection errors) to 0 — the exact silent-PASS
# class #305 was about, just triggered by a different mechanism.
DB_STDERR_FILE="$(mktemp -t pmaudit_db_stderr.XXXXXX)"
trap 'rm -f "$DB_STDERR_FILE"' EXIT

DB_PROBE_OK=true
DB_RAW="$(printf '%s\n' "$DB_SQL" | "${DB_CMD_ARRAY[@]}" 2>"$DB_STDERR_FILE")" || {
  DB_EXIT=$?
  log "DB probe FAILED (exit=$DB_EXIT)"
  while IFS= read -r line; do log "  db-stderr: $line"; done < "$DB_STDERR_FILE"
  DB_PROBE_OK=false
  DB_RAW=""
}

# Strict parse: stdout must contain a line matching ^[0-9]+\|[0-9]+$
# (the exact format the SQL emits via `SELECT a.c || '|' || b.c`).
# Anything else — empty output, multi-line prose, error text — is a
# probe failure, not a silent zero-cast.
DB_LINE="$(printf '%s\n' "$DB_RAW" | grep -oE '^[0-9]+\|[0-9]+$' | head -1)"
if [[ -z "$DB_LINE" ]]; then
  if [[ "$DB_PROBE_OK" == "true" ]]; then
    log "DB probe returned non-conforming output (expected '<int>|<int>'); raw[0:200]: ${DB_RAW:0:200}"
    DB_PROBE_OK=false
  fi
  ORPHAN_COUNT=0
  PHANTOM_COUNT=0
else
  ORPHAN_COUNT="${DB_LINE%%|*}"
  PHANTOM_COUNT="${DB_LINE##*|}"
fi

# Surface DB stderr even on success — psql NOTICEs / WARNINGs that
# exited 0 but emitted text become observable, not invisible.
if [[ "$DB_PROBE_OK" == "true" && -s "$DB_STDERR_FILE" ]]; then
  log "DB probe succeeded but emitted stderr (informational):"
  while IFS= read -r line; do log "  db-stderr: $line"; done < "$DB_STDERR_FILE"
fi

log "db: orphans=$ORPHAN_COUNT phantoms=$PHANTOM_COUNT db_probe_ok=$DB_PROBE_OK"

# ────────────────────────────────────────────────────────────────────────
# Step 4 — Compute verdict
# ────────────────────────────────────────────────────────────────────────
BUG_COUNT=$(( CAT_F_COUNT + ORPHAN_COUNT + PHANTOM_COUNT ))

# Verdict precedence:
#   FAIL    — any bug count > 0
#   PARTIAL — DB probe did NOT return a parseable answer (counts are
#             unverified, so we cannot claim PASS); OR NT CSV skipped.
#             Critical: a DB-probe failure on a real-orphan day used
#             to silent-PASS pre-#305-hardening.
#   PASS    — everything green
if [[ "$BUG_COUNT" -gt 0 ]]; then
  VERDICT="FAIL"
elif [[ "$DB_PROBE_OK" != "true" ]]; then
  VERDICT="PARTIAL"
elif [[ "$CSV_SKIPPED" == "true" || "$LIVE_BAR_DEGRADED" == "true" || "$EXECUTION_OUTCOME_DEGRADED" == "true" || "$AUDIT_PRODUCER_PARTIAL" == "true" ]]; then
  VERDICT="PARTIAL"
else
  VERDICT="PASS"
fi
log "verdict=$VERDICT bug_count=$BUG_COUNT db_probe_ok=$DB_PROBE_OK"

# ────────────────────────────────────────────────────────────────────────
# Step 5 — File or promote Category F findings (Mac-local, dedup-guarded)
# ────────────────────────────────────────────────────────────────────────
ISSUE_LIST=""
SOAK_LINES=""
SOAK_NL=$'\n'   # explicit newline for the SOAK_LINES join — shell-independent
                # (bash expands $'\n' inside "" but zsh does not; this removes the ambiguity)
GH_FAILED=0
REOPENED_SIGS=""
CATEGORY_I_FILED="none"

# Closed issues are verified before fresh filing. A successful reopen supplies
# the issue list entry and suppresses only the duplicate fresh occurrence.
if [[ "$DRY_RUN" != "1" ]]; then
  closure_verification_sweep
fi

if [[ "$CAT_F_COUNT" -gt 0 && "$DRY_RUN" != "1" ]]; then
  log "step5: filing gh issues for $CAT_F_COUNT Cat F finding(s)"

  # Dedup-list once for the whole date — short-circuit on transient gh failures.
  LIST_OUTPUT="$(
    $PMAUDIT_GH_CMD issue list \
      --repo "$REPO" \
      --label execution-fidelity \
      --search "Post-Market $AUDIT_DATE" \
      --json number,title --limit 50 2>&1
  )"
  LIST_EXIT=$?

  if [[ "$LIST_EXIT" -ne 0 ]]; then
    log "gh issue list FAILED (exit=$LIST_EXIT): $LIST_OUTPUT"
    log "skipping issue creation to avoid duplicate filings"
    GH_FAILED=1
  else
    # Iterate Cat F lines and file one issue per finding.
    # Line format: "  [F_BUG_KIND] Strategy NN (TYPE on INSTR, ACCT)".
    # Copy-trade findings use F_COPY_* and may omit TYPE entirely.
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      FINDING_KIND="$(printf '%s' "$line" | grep -oE 'F_(BUG|COPY)_[A-Z_]+' | head -1)"
      STRATEGY_ID="$(printf '%s' "$line" | grep -oE 'Strategy [0-9]+' | head -1 | awk '{print $2}')"
      INSTRUMENT="$(cat_f_instrument "$line")"

      [[ -z "$FINDING_KIND" || -z "$STRATEGY_ID" ]] && continue

      DECISION="$(arming_decision "$FINDING_KIND" "$AUDIT_DATE")"
      if [[ "$DECISION" == SOAK\ * ]]; then
        SOAK_N="${DECISION#SOAK }"
        SOAK_LINES="${SOAK_LINES:+$SOAK_LINES$SOAK_NL}[SOAK $SOAK_N/3] $line"
        SIGNATURE="$(cat_f_occurrence_signature "$line")"
        append_occurrence "$AUDIT_DATE" "$SIGNATURE" "soak" ""
        continue
      fi
      if [[ "$DECISION" == "ARM" ]]; then
        bash "$HOME/.claude/PAI/TOOLS/notify.sh" "🔫 [PMC arming] $FINDING_KIND auto-armed after 3 clean sessions — now auto-filing." || true
      fi

      TITLE="[Post-Market $AUDIT_DATE] $FINDING_KIND: Strategy $STRATEGY_ID $INSTRUMENT"
      SIGNATURE="$(cat_f_occurrence_signature "$line")"

      # Dedup check against listed prior issues.
      EXISTING_NUM="$(printf '%s' "$LIST_OUTPUT" \
        | jq -r --arg t "$TITLE" '.[] | select(.title == $t) | .number // empty' 2>/dev/null \
        | head -1)"
      if [[ -n "$EXISTING_NUM" ]]; then
        log "dedup: already filed #$EXISTING_NUM for $TITLE"
        append_occurrence "$AUDIT_DATE" "$SIGNATURE" "dedup_skip" "$EXISTING_NUM"
        ISSUE_LIST="$ISSUE_LIST #$EXISTING_NUM"
        continue
      fi

      BODY="## Execution Fidelity Bug — $AUDIT_DATE

**Finding:** $FINDING_KIND
**Strategy:** $STRATEGY_ID ($INSTRUMENT)

## Evidence

\`\`\`
$line
\`\`\`

## Context

- Audit run: $AUDIT_STARTED_AT
- Cohort: fidelity-alarm (bench-excluded)
- Reported by: post_market_audit_pipeline.sh (closes dora-cc#93)

*Auto-filed. Full report: MEMORY/REPORTS/post-market/$AUDIT_DATE.md*"

      tsig="$(title_signature "$TITLE")"
      reopened_issue="$(reopened_issue_for_sig "$tsig")"
      if [[ -n "$reopened_issue" ]]; then
        log "reopened #$reopened_issue for this signature; skipping fresh file"
        issue_list_add "$reopened_issue"
        continue
      fi

      record_recurrence \
        "$SIGNATURE" \
        "$TITLE" \
        "execution-fidelity,bug" \
        "$BODY" \
        "[Post-Market Umbrella] $SIGNATURE" \
        "execution-fidelity,bug,umbrella"
    done <<< "$CAT_F_LINES"
  fi
fi

# Audit-degraded runs use the same date-free recurrence path as Cat F.
if [[ "$CSV_SKIPPED" == "true" && "$DRY_RUN" != "1" && "$GH_FAILED" -eq 0 ]]; then
  DEGRADED_TITLE="[Audit Degraded $AUDIT_DATE] NT CSV cross-reference skipped"
  DEGRADED_SIGNATURE="AUDIT_DEGRADED NT_CSV"
  DEGRADED_LIST="$(
    $PMAUDIT_GH_CMD issue list \
      --repo "$REPO" \
      --label audit-degraded \
      --search "in:title \"$DEGRADED_TITLE\"" \
      --state all \
      --json number,title --limit 1 2>&1
  )"
  DEGRADED_EXIT=$?

  if [[ "$DEGRADED_EXIT" -ne 0 ]]; then
    log "audit-degraded gh issue list FAILED (exit=$DEGRADED_EXIT): $DEGRADED_LIST"
    GH_FAILED=1
  else
    EXISTING_DEGRADED="$(printf '%s' "$DEGRADED_LIST" | jq -r '.[] | select(.title == $title) | .number // empty' --arg title "$DEGRADED_TITLE" 2>/dev/null | head -1)"
    if [[ -n "$EXISTING_DEGRADED" ]]; then
      append_occurrence "$AUDIT_DATE" "$DEGRADED_SIGNATURE" "dedup_skip" "$EXISTING_DEGRADED"
      ISSUE_LIST="$ISSUE_LIST #$EXISTING_DEGRADED"
    else
      DEGRADED_BODY="## Audit-Degraded Run — $AUDIT_DATE

The post-market audit on $AUDIT_DATE shipped without an NT CSV cross-reference.
The DB-side reconciler returned its verdict, but the second layer (NinjaTrader Grid CSV)
was missing or skipped. Verdict was downgraded to ⚠️ PARTIAL.
Auto-filed by post_market_audit_pipeline.sh (closes dora-cc#93)."
      degraded_tsig="$(title_signature "$DEGRADED_TITLE")"
      reopened_issue="$(reopened_issue_for_sig "$degraded_tsig")"
      if [[ -n "$reopened_issue" ]]; then
        log "reopened #$reopened_issue for this signature; skipping fresh file"
        issue_list_add "$reopened_issue"
      else
      record_recurrence \
        "$DEGRADED_SIGNATURE" \
        "$DEGRADED_TITLE" \
        "audit-degraded" \
        "$DEGRADED_BODY" \
        "[Audit Degraded Umbrella] $DEGRADED_SIGNATURE" \
        "audit-degraded,umbrella"
      fi
    fi
  fi
fi

# #1988: unavailable/unattested exact live bars close the Category-I HARD gate,
# but that uncertainty must remain durable and actionable.  File a distinct
# audit-degraded occurrence rather than allowing a PARTIAL marker to exist only
# in transient stdout/MEMORY output.
if [[ "$LIVE_BAR_DEGRADED" == "true" && "$DRY_RUN" != "1" && "$GH_FAILED" -eq 0 ]]; then
  LIVE_DEGRADED_TITLE="[Audit Degraded $AUDIT_DATE] exact live-bar provenance unavailable"
  LIVE_DEGRADED_SIGNATURE="AUDIT_DEGRADED LIVE_BARS"
  LIVE_DEGRADED_LIST="$(
    $PMAUDIT_GH_CMD issue list \
      --repo "$REPO" \
      --label audit-degraded \
      --search "in:title \"$LIVE_DEGRADED_TITLE\"" \
      --state all \
      --json number,title --limit 1 2>&1
  )"
  LIVE_DEGRADED_EXIT=$?

  if [[ "$LIVE_DEGRADED_EXIT" -ne 0 ]]; then
    log "live-bar audit-degraded gh issue list FAILED (exit=$LIVE_DEGRADED_EXIT): $LIVE_DEGRADED_LIST"
    GH_FAILED=1
  else
    EXISTING_LIVE_DEGRADED="$(printf '%s' "$LIVE_DEGRADED_LIST" | jq -r '.[] | select(.title == $title) | .number // empty' --arg title "$LIVE_DEGRADED_TITLE" 2>/dev/null | head -1)"
    if [[ -n "$EXISTING_LIVE_DEGRADED" ]]; then
      append_occurrence "$AUDIT_DATE" "$LIVE_DEGRADED_SIGNATURE" "dedup_skip" "$EXISTING_LIVE_DEGRADED"
      ISSUE_LIST="$ISSUE_LIST #$EXISTING_LIVE_DEGRADED"
    else
      LIVE_DEGRADED_BODY="## Audit-Degraded Run — $AUDIT_DATE

The post-market audit could not attest the exact live-bar source used for
signal-parity reconstruction. Category-I HARD classification was closed rather
than treating fallback parquet freshness as executor-input proof. The residual
counts remain diagnostic, and the overall verdict is ⚠️ PARTIAL.

Producer marker:

\`\`\`
$LIVE_BAR_DEGRADED_MARKER
\`\`\`

Auto-filed by post_market_audit_pipeline.sh (#1988)."
      live_degraded_tsig="$(title_signature "$LIVE_DEGRADED_TITLE")"
      reopened_issue="$(reopened_issue_for_sig "$live_degraded_tsig")"
      if [[ -n "$reopened_issue" ]]; then
        log "reopened #$reopened_issue for this signature; skipping fresh file"
        issue_list_add "$reopened_issue"
      else
        record_recurrence \
          "$LIVE_DEGRADED_SIGNATURE" \
          "$LIVE_DEGRADED_TITLE" \
          "audit-degraded" \
          "$LIVE_DEGRADED_BODY" \
          "[Audit Degraded Umbrella] $LIVE_DEGRADED_SIGNATURE" \
          "audit-degraded,umbrella"
      fi
    fi
  fi
fi

# Step 5b — File Category I suppression-divergence tracker (Mac-local, dedup-guarded)
CATEGORY_I_LINES="$(parse_category_i_findings "$AUDIT_OUTPUT")"
if [[ -n "$CATEGORY_I_LINES" ]]; then
  CATEGORY_I_COUNT=0
  CATEGORY_I_SIDS=""
  CATEGORY_I_QUALIFYING_SIDS=""
  CATEGORY_I_TABLE_ROWS=""
  CATEGORY_I_EVIDENCE=""
  CATEGORY_I_CHECKLIST=""

  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    if ! [[ "$line" =~ $CATEGORY_I_FINDING_RE ]]; then
      continue
    fi

    CATEGORY_I_SUBKIND="${BASH_REMATCH[1]}"
    CATEGORY_I_SID="${BASH_REMATCH[2]}"
    CATEGORY_I_GAP_COUNT="${BASH_REMATCH[3]}"
    CATEGORY_I_TOP_GATE="${BASH_REMATCH[4]}"
    CATEGORY_I_COUNT=$((CATEGORY_I_COUNT + 1))

    if [[ -n "$CATEGORY_I_SIDS" ]]; then
      CATEGORY_I_SIDS+=$'\n'
    fi
    CATEGORY_I_SIDS+="$CATEGORY_I_SID"

    CATEGORY_I_QUALIFIES="no"
    if category_i_qualifies "$CATEGORY_I_GAP_COUNT" "$CATEGORY_I_TOP_GATE"; then
      CATEGORY_I_QUALIFIES="yes"
      if [[ -n "$CATEGORY_I_QUALIFYING_SIDS" ]]; then
        CATEGORY_I_QUALIFYING_SIDS+=$'\n'
      fi
      CATEGORY_I_QUALIFYING_SIDS+="$CATEGORY_I_SID"
    fi

    CATEGORY_I_TABLE_ROWS+="| $CATEGORY_I_SID | $CATEGORY_I_SUBKIND | $CATEGORY_I_GAP_COUNT | $CATEGORY_I_TOP_GATE | $CATEGORY_I_QUALIFIES |"$'\n'
    CATEGORY_I_EVIDENCE_ENTRY="$(category_i_evidence_for_line "$AUDIT_OUTPUT" "$line")"
    if [[ -z "$CATEGORY_I_EVIDENCE_ENTRY" ]]; then
      log "step5b: evidence lookup empty for sid $CATEGORY_I_SID; using raw finding line"
      CATEGORY_I_EVIDENCE_ENTRY="$line"
    fi
    if [[ -n "$CATEGORY_I_EVIDENCE" ]]; then
      CATEGORY_I_EVIDENCE+=$'\n'
    fi
    CATEGORY_I_EVIDENCE+="$CATEGORY_I_EVIDENCE_ENTRY"
    CATEGORY_I_CHECKLIST+="- [ ] sid $CATEGORY_I_SID: root-caused | demoted-explainable | deferred → #issue"$'\n'
  done <<< "$CATEGORY_I_LINES"

  if [[ "$CATEGORY_I_COUNT" -gt 0 && -n "$CATEGORY_I_QUALIFYING_SIDS" ]]; then
    CATEGORY_I_SORTED_SIDS="$(printf '%s\n' "$CATEGORY_I_SIDS" | sort -n | awk '
      BEGIN { separator = "" }
      { printf "%s%s", separator, $0; separator = ", " }
      END { print "" }
    ')"
    CATEGORY_I_QUALIFYING_SIDS="$(printf '%s\n' "$CATEGORY_I_QUALIFYING_SIDS" | sort -nu)"
    CATEGORY_I_TITLE="[Category I $AUDIT_DATE] $CATEGORY_I_COUNT strategies suppression divergence ($CATEGORY_I_SORTED_SIDS)"
    CATEGORY_I_BODY="## Category I — Suppression Divergence Tracker — $AUDIT_DATE

Engine emitted signals that did not reach the broker. Each strategy below MUST be
dispositioned before this tracker is closed.

| sid | subkind | emit_gap (count) | top_gate | qualifies |
|-----|---------|------------------|----------|-----------|
${CATEGORY_I_TABLE_ROWS}
### Evidence

\`\`\`
$CATEGORY_I_EVIDENCE
\`\`\`

### Per-sid disposition checklist (ALL must be checked before closing)
${CATEGORY_I_CHECKLIST}
## Context
- Audit run: $AUDIT_STARTED_AT
- Filing rule: count>=2 OR unknown/empty top_gate (deterministic, #982)
- Reported by: post_market_audit_pipeline.sh (#982)

*This tracker must not be closed until every sid above is dispositioned.*"

    if [[ "$DRY_RUN" == "1" ]]; then
      log "step5b: DRY_RUN — Category I tracker for ($CATEGORY_I_SORTED_SIDS) not filed"
      CATEGORY_I_FILED="dry_run"
    elif [[ "$GH_FAILED" -ne 0 ]]; then
      log "step5b: CRITICAL — Category I qualifying finding(s) for sids ($CATEGORY_I_SORTED_SIDS) NOT filed because an earlier gh call failed this run (GH_FAILED=1); will retry next audit"
      CATEGORY_I_FILED="skipped_gh_failed"
    else
      log "step5b: checking Category I tracker dedup for $CATEGORY_I_COUNT finding(s)"
      CATEGORY_I_LIST="$($PMAUDIT_GH_CMD issue list \
        --repo "$REPO" \
        --search "Category I $AUDIT_DATE" \
        --state all \
        --json number,title --limit 50 2>&1)"
      CATEGORY_I_LIST_EXIT=$?

      if [[ "$CATEGORY_I_LIST_EXIT" -ne 0 ]]; then
        log "Category I gh issue list FAILED (exit=$CATEGORY_I_LIST_EXIT): $CATEGORY_I_LIST"
        log "skipping Category I issue creation to avoid duplicate filings"
        GH_FAILED=1
        CATEGORY_I_FILED="skipped_gh_failed"
      elif ! printf '%s' "$CATEGORY_I_LIST" | /usr/bin/jq -e 'type == "array"' >/dev/null 2>&1; then
        log "Category I gh issue list returned malformed JSON; skipping creation to avoid duplicate filings"
        GH_FAILED=1
        CATEGORY_I_FILED="skipped_gh_failed"
      else
        CATEGORY_I_EXISTING_NUM="$(printf '%s' "$CATEGORY_I_LIST" \
          | /usr/bin/jq -r --arg prefix "[Category I $AUDIT_DATE]" \
            '.[] | select((.title | type == "string") and (.title | startswith($prefix))) | .number // empty' 2>/dev/null \
          | sort -n | head -1)"
        CATEGORY_I_ACTION=""
        CATEGORY_I_ISSUE=""

        if [[ -n "$CATEGORY_I_EXISTING_NUM" && ! "$CATEGORY_I_EXISTING_NUM" =~ ^[0-9]+$ ]]; then
          log "Category I dedup returned non-numeric issue '$CATEGORY_I_EXISTING_NUM'; skipping creation"
          GH_FAILED=1
          CATEGORY_I_FILED="skipped_gh_failed"
        elif [[ -n "$CATEGORY_I_EXISTING_NUM" ]]; then
          log "dedup: already filed #$CATEGORY_I_EXISTING_NUM for $CATEGORY_I_TITLE"
          CATEGORY_I_ACTION="dedup_skip"
          CATEGORY_I_ISSUE="$CATEGORY_I_EXISTING_NUM"
        elif CATEGORY_I_CREATED_ISSUE="$(create_github_issue "$CATEGORY_I_TITLE" "execution-fidelity" "$CATEGORY_I_BODY")"; then
          CATEGORY_I_ACTION="fresh"
          CATEGORY_I_ISSUE="$CATEGORY_I_CREATED_ISSUE"
        else
          log "Category I issue creation failed; skipping occurrence ledger writes"
          GH_FAILED=1
          CATEGORY_I_FILED="skipped_gh_failed"
        fi

        if [[ -n "$CATEGORY_I_ACTION" && -n "$CATEGORY_I_ISSUE" ]]; then
          CATEGORY_I_FILED="#$CATEGORY_I_ISSUE"
          ISSUE_LIST="$ISSUE_LIST #$CATEGORY_I_ISSUE"
          while IFS= read -r CATEGORY_I_QUALIFYING_SID; do
            [[ -z "$CATEGORY_I_QUALIFYING_SID" ]] && continue
            if ! CATEGORY_I_OCCURRENCE_SIGNATURE="$(category_i_signature "$CATEGORY_I_QUALIFYING_SID")"; then
              log "Category I occurrence skipped for invalid sid '$CATEGORY_I_QUALIFYING_SID'"
              continue
            fi
            append_occurrence "$AUDIT_DATE" "$CATEGORY_I_OCCURRENCE_SIGNATURE" "$CATEGORY_I_ACTION" "$CATEGORY_I_ISSUE"
          done <<< "$CATEGORY_I_QUALIFYING_SIDS"
        fi
      fi
    fi
  else
    log "step5b: Category I findings present but none qualify for filing"
  fi
fi

ISSUE_LIST="$(printf '%s' "$ISSUE_LIST" | sed 's/^ *//')"

# ────────────────────────────────────────────────────────────────────────
# Step 6 — Write MEMORY report (Mac-local fs write — the whole reason
# this script exists, since the cron-session sandbox blocks ~/.claude writes).
# ────────────────────────────────────────────────────────────────────────
log "step6: writing MEMORY report to $REPORT_PATH"
mkdir -p "$REPORT_DIR" || abort "could not mkdir $REPORT_DIR"

case "$VERDICT" in
  PASS)    VERDICT_ICON="✅ PASS" ;;
  PARTIAL) VERDICT_ICON="⚠️ PARTIAL" ;;
  FAIL)    VERDICT_ICON="⚠️ FAIL" ;;
esac

DEGRADED_NOTES=""
[[ "$CSV_SKIPPED" == "true" ]] && DEGRADED_NOTES+="NT CSV cross-reference skipped (single-layer attestation); "
[[ "$LIVE_BAR_DEGRADED" == "true" ]] && DEGRADED_NOTES+="exact live_bars provenance was unavailable, invalid, stale, or conflicted with the selected source (signal parity partial); "
[[ "$EXECUTION_OUTCOME_DEGRADED" == "true" ]] && DEGRADED_NOTES+="terminal UNKNOWN/Discarded order outcome evidence was degraded (execution outcome partial); "
[[ "$AUDIT_PRODUCER_PARTIAL" == "true" ]] && DEGRADED_NOTES+="audit producer explicitly reported PARTIAL; "
[[ "$DB_PROBE_OK" != "true" ]] && DEGRADED_NOTES+="DB-side reconciler did not return parseable output (orphan/phantom counts unverified); "
DEGRADED_NOTE="${DEGRADED_NOTES%; }"
[[ -z "$DEGRADED_NOTE" ]] && DEGRADED_NOTE="none"

ISSUES_NOTE="$ISSUE_LIST"
[[ -z "$ISSUES_NOTE" ]] && ISSUES_NOTE="none — clean day"

# Cat F findings block — either the raw lines, or "None — clean day."
if [[ "$CAT_F_COUNT" -gt 0 ]]; then
  BUGS_BLOCK="$(printf '%s\n' "$CAT_F_LINES" | sed 's/^/- /')"
else
  BUGS_BLOCK="None — clean day."
fi

if [[ -z "$SOAK_LINES" ]]; then
  SOAK_COUNT=0
else
  SOAK_COUNT="$(printf '%s\n' "$SOAK_LINES" | wc -l | tr -d ' ')"
fi

# Use a heredoc but escape the audit output to keep it inside the <details>
# block. mktemp + heredoc keeps the substitution loud-fail if something is
# unset.
{
  printf '# Post-Market Audit — %s\n\n' "$AUDIT_DATE"
  printf '**Verdict:** %s  \n' "$VERDICT_ICON"
  printf '**Audit run:** %s (source=%s, pipeline=post_market_audit_pipeline.sh)  \n' "$AUDIT_STARTED_AT" "$INVOKED_BY"
  printf '**Degraded layers:** %s  \n' "$DEGRADED_NOTE"
  printf '**GitHub issues filed:** %s\n\n' "$ISSUES_NOTE"
  printf -- '---\n\n'
  printf '## Execution Fidelity (the ISC)\n\n'
  printf '| Check | Count | Verdict |\n'
  printf '|-------|-------|---------|\n'
  if [[ "$CAT_F_COUNT" -gt 0 ]]; then F_VERDICT=FAIL; else F_VERDICT=PASS; fi
  if [[ "$ORPHAN_COUNT" -gt 0 ]]; then O_VERDICT=FAIL; else O_VERDICT=PASS; fi
  if [[ "$PHANTOM_COUNT" -gt 0 ]]; then P_VERDICT=FAIL; else P_VERDICT=PASS; fi
  printf '| Category F (execution-logic) | %s | %s |\n' "$CAT_F_COUNT" "$F_VERDICT"
  printf '| NT orphan fills (DB reconciler) | %s | %s |\n' "$ORPHAN_COUNT" "$O_VERDICT"
  printf '| NT phantom DB fills | %s | %s |\n' "$PHANTOM_COUNT" "$P_VERDICT"
  printf '| **Overall** | | **%s** |\n\n' "$VERDICT_ICON"
  printf '### Bugs Found\n\n%s\n\n' "$BUGS_BLOCK"
  if [[ -n "$SOAK_LINES" ]]; then
    printf '### Soaking (observe-only, not yet filed)\n\n'
    printf '%s\n\n' "$SOAK_LINES" | sed 's/^/- /'
  fi
  printf '### GitHub Issues Filed\n\n'
  if [[ -n "$ISSUE_LIST" ]]; then
    printf '%s\n\n' "$ISSUE_LIST" | tr ' ' '\n' | grep -v '^$' | sed 's|^|- https://github.com/'"$REPO"'/issues/|; s|#||'
    printf '\n'
  else
    printf 'None — no execution bugs found.\n\n'
  fi
  printf -- '---\n\n'
  printf '## NT Cross-Reference Summary (script-reported)\n\n'
  printf '- Phantom DB fills: %s\n' "$NT_PHANTOM_FILLS"
  printf '- Race-condition misses: %s\n\n' "$NT_RACE_MISSES"
  printf -- '---\n\n'
  printf '## Operational Context\n\n'
  printf '- Strategies with trades: %s\n' "$STRATEGY_COUNT"
  printf '- Total live trades: %s\n\n' "$TRADE_COUNT"
  printf -- '---\n\n'
  printf '## Full Audit Script Output\n\n'
  printf '<details>\n'
  printf '<summary>Expand full output from post_market_audit.py</summary>\n\n'
  printf '```\n'
  printf '%s\n' "$AUDIT_OUTPUT"
  printf '```\n\n'
  printf '</details>\n\n'
  printf -- '---\n\n'
  printf '*Auto-generated by post_market_audit_pipeline.sh (closes dora-cc#93). Pipeline is the canonical surface; this report supersedes any prior cron-session Claude run that silently failed at Step 5.*\n'
} > "$REPORT_PATH"

# ────────────────────────────────────────────────────────────────────────
# Step 7 — Attestation: verify the MEMORY file actually landed (loud-fail).
# This is the explicit check the issue demands — without it, "Step 5
# silently failed" is the exact regression we're closing.
# ────────────────────────────────────────────────────────────────────────
log "step7: attesting MEMORY report landed"

REPORT_LANDED=false
if [[ -f "$REPORT_PATH" && -s "$REPORT_PATH" ]]; then
  REPORT_LANDED=true
  REPORT_SIZE="$(wc -c < "$REPORT_PATH" | tr -d ' ')"
  log "MEMORY report landed: $REPORT_PATH ($REPORT_SIZE bytes)"
else
  log "CRITICAL: MEMORY report MISSING or EMPTY at $REPORT_PATH"
fi

# ────────────────────────────────────────────────────────────────────────
# Step 8 — Telegram notification (uses the existing wrapper).
# ────────────────────────────────────────────────────────────────────────
# Tokenize PMAUDIT_TELEGRAM_CMD once for reuse — the verdict send and the
# anti-regression MEMORY-MISSING alert both invoke it. Same argv-array
# pattern as AUDIT_CMD / DB_CMD: args pass verbatim, no eval reparse on
# `;`, `(`, backtick, or single-quote.
read -ra TG_CMD_ARRAY <<<"$PMAUDIT_TELEGRAM_CMD"
[[ ${#TG_CMD_ARRAY[@]} -gt 0 ]] || abort "PMAUDIT_TELEGRAM_CMD is empty — refusing to silently swallow Telegram alerts"

TELEGRAM_SENT=false
if [[ "$DRY_RUN" != "1" ]]; then
  log "step8: sending Telegram notification ($VERDICT)"

  TELEGRAM_ISSUES="$ISSUE_LIST"
  [[ -z "$TELEGRAM_ISSUES" ]] && TELEGRAM_ISSUES="none"
  if [[ "$SOAK_COUNT" -gt 0 ]]; then
    TELEGRAM_ISSUES="${TELEGRAM_ISSUES}; ${SOAK_COUNT} soaking"
  fi

  if "${TG_CMD_ARRAY[@]}" "$VERDICT" "$BUG_COUNT" "$TELEGRAM_ISSUES" "$STRATEGY_COUNT" "$TRADE_COUNT" "$AUDIT_DATE" 1>&2; then
    TELEGRAM_SENT=true
  else
    log "WARN: Telegram send failed; continuing (verdict is durable in MEMORY + JSONL)"
  fi
else
  log "step8: SKIP (dry-run)"
fi

# Loud-fail-Telegram if the MEMORY write didn't land — this is the issue
# #93 anti-regression. Sends an alert so a silent failure here becomes
# observable instead of repeating today's "lastStatus=ok but no report" trap.
if [[ "$REPORT_LANDED" != "true" && "$DRY_RUN" != "1" ]]; then
  log "issuing missing-MEMORY-report alert via Telegram (anti-regression for #93)"
  "${TG_CMD_ARRAY[@]}" FAIL 999 MEMORY-MISSING-ALERT "$STRATEGY_COUNT" "$TRADE_COUNT" "$AUDIT_DATE" 1>&2 || true
fi

# ────────────────────────────────────────────────────────────────────────
# Step 9 — Durable JSONL audit log on ralph-live (Audit.md Step 7b).
# ────────────────────────────────────────────────────────────────────────
JSONL_LOGGED=false
if [[ "$DRY_RUN" != "1" ]]; then
  log "step9: appending JSONL audit log on ralph-live"

  case "$VERDICT" in
    PASS)    JSONL_RESULT="pass" ;;
    PARTIAL) JSONL_RESULT="partial" ;;
    *)       JSONL_RESULT="fail" ;;
  esac

  JSONL_SUMMARY="$BUG_COUNT execution bug(s); $STRATEGY_COUNT strategies, $TRADE_COUNT trades; pipeline=preExec"
  JSONL_ISSUES="$ISSUE_LIST"

  # Tokenize PMAUDIT_LOG_CMD into argv form — no eval reparse. JSONL_SUMMARY
  # contains `(s)` and `;`; under the pre-#307 eval form bash re-evaluated
  # those (the `(` opening a subshell, `;` ending the statement) and could
  # silently break the call if the format ever shifted. The argv pattern
  # passes each value as a single token regardless of contents.
  #
  # NOTE on ssh-side flattening: PMAUDIT_LOG_CMD_DEFAULT goes through ssh,
  # which still joins remote argv with spaces — so a multi-word JSONL_SUMMARY
  # arrives at log_audit_run.sh fragmented today (pre-existing behavior, not
  # introduced here). The eval form had the same ssh-flattening since the
  # single-quote layer evaporates at the bash→ssh boundary. Filing a
  # follow-up for ssh-side %q quoting; out of scope for #307 which only
  # closes the eval surface.
  read -ra LOG_CMD_ARRAY <<<"$PMAUDIT_LOG_CMD"
  [[ ${#LOG_CMD_ARRAY[@]} -gt 0 ]] || abort "PMAUDIT_LOG_CMD is empty — refusing to silently skip audit JSONL log"

  if "${LOG_CMD_ARRAY[@]}" post_market "$INVOKED_BY" "$JSONL_RESULT" "$JSONL_SUMMARY" "$JSONL_ISSUES" "" "$AUDIT_STARTED_AT" 1>&2; then
    JSONL_LOGGED=true
  else
    log "WARN: JSONL audit log write failed; the reverse-check cron will fire"
  fi
else
  log "step9: SKIP (dry-run)"
fi

# ────────────────────────────────────────────────────────────────────────
# Final summary on stdout — consumed by cron `{{PREEXEC_OUTPUT}}` template.
# ────────────────────────────────────────────────────────────────────────
cat <<EOF
=== PIPELINE STATUS ===
verdict=$VERDICT
audit_date=$AUDIT_DATE
strategies=$STRATEGY_COUNT
trades=$TRADE_COUNT
cat_f_bugs=$CAT_F_COUNT
category_i_filed=$CATEGORY_I_FILED
soaking=$SOAK_COUNT
orphans=$ORPHAN_COUNT
phantoms=$PHANTOM_COUNT
db_probe_ok=$DB_PROBE_OK
live_bar_degraded=$LIVE_BAR_DEGRADED
execution_outcome_degraded=$EXECUTION_OUTCOME_DEGRADED
producer_partial=$AUDIT_PRODUCER_PARTIAL
issues=$ISSUE_LIST
report_path=$REPORT_PATH
report_landed=$REPORT_LANDED
telegram_sent=$TELEGRAM_SENT
jsonl_logged=$JSONL_LOGGED
EOF

if [[ "$REPORT_LANDED" != "true" ]]; then
  exit 1
fi
exit 0
