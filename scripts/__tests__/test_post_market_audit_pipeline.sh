#!/usr/bin/env bash
# test_post_market_audit_pipeline.sh — stub-harness tests for the new
# post-market audit pipeline (closes dora-cc#93).
#
# Mocks every external dependency (ssh, gh, telegram, jsonl-log, db-probe)
# via PMAUDIT_*_CMD env vars and asserts:
#   - PASS path: 0 bugs → verdict=PASS, no gh issues filed, MEMORY report landed
#   - FAIL path: 1 Cat F bug → verdict=FAIL, gh issue filed, MEMORY report landed
#   - PARTIAL path: CSV-skipped, 0 bugs → verdict=PARTIAL, MEMORY report landed
#   - MEMORY-MISSING anti-regression: tmpdir non-writable → exit 1
#
# Usage: bash scripts/__tests__/test_post_market_audit_pipeline.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PIPELINE="$(dirname "$SCRIPT_DIR")/post_market_audit_pipeline.sh"

PASS=0
FAIL=0

assert() {
  local name="$1"
  local expr="$2"
  if eval "$expr"; then
    printf '  PASS  %s\n' "$name"
    PASS=$((PASS+1))
  else
    printf '  FAIL  %s  [expr: %s]\n' "$name" "$expr"
    FAIL=$((FAIL+1))
  fi
}

setup_tmp() {
  TMPDIR="$(mktemp -d)"
  export PMAUDIT_REPORT_DIR="$TMPDIR/reports"
  # Sentinel files so mocks can record what they were called with.
  export PMAUDIT_TG_LOG="$TMPDIR/telegram.log"
  export PMAUDIT_GH_LOG="$TMPDIR/gh.log"
  export PMAUDIT_GH_BODY_LOG="$TMPDIR/gh_body.log"
  export PMAUDIT_LOG_LOG="$TMPDIR/jsonl.log"
  export PMAUDIT_OCCURRENCE_LEDGER="$TMPDIR/occurrences.jsonl"
  export PMAUDIT_CLOSURE_WATCH_LEDGER="$TMPDIR/closure_watch.jsonl"
  export PMAUDIT_RECURRING_REGISTRY="$TMPDIR/recurring.jsonl"
  # An existing, empty registry enables the #980 soak gate. A truly missing
  # registry is intentionally fail-open and covered by production behavior.
  export PMAUDIT_ARMING_REGISTRY="$TMPDIR/arming.jsonl"
  : > "$PMAUDIT_TG_LOG"
  : > "$PMAUDIT_GH_LOG"
  : > "$PMAUDIT_GH_BODY_LOG"
  : > "$PMAUDIT_LOG_LOG"
  : > "$PMAUDIT_ARMING_REGISTRY"
  : > "$PMAUDIT_OCCURRENCE_LEDGER"
  : > "$PMAUDIT_CLOSURE_WATCH_LEDGER"
  : > "$PMAUDIT_RECURRING_REGISTRY"
}

cleanup_tmp() {
  rm -rf "$TMPDIR"
  unset TMPDIR
  unset PMAUDIT_OCCURRENCE_LEDGER PMAUDIT_CLOSURE_WATCH_LEDGER PMAUDIT_RECURRING_REGISTRY PMAUDIT_GH_COUNTER
  unset PMAUDIT_CLOSURE_FIDELITY_JSON PMAUDIT_CLOSURE_DEGRADED_JSON
  unset PMAUDIT_CLOSURE_LIST_FAIL PMAUDIT_CLOSURE_LIST_STDERR PMAUDIT_CLOSURE_REOPEN_FAIL
  unset PMAUDIT_STARTED_AT PMAUDIT_GH_COMMENT_FAIL PMAUDIT_GH_LIST_JSON PMAUDIT_GH_LIST_FAIL
  unset PMAUDIT_GH_BODY_LOG
}

# ────────────────────────────────────────────────────────────────────────
# Sample audit outputs — match the post_market_audit.py print format
# ────────────────────────────────────────────────────────────────────────
SAMPLE_PASS_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $3,969.01

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-05-19: 213
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0

PER-STRATEGY SUMMARY
   ID  Type             Instrument    Trades  P&L       Rejections  Category
'

SAMPLE_FAIL_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies
 ⚠ F_BUG_EXTRA_TRADES             1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_EXTRA_TRADES] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)
    BT 6 trades, Live 10 — 4 extras
      BT: Buy @ 09:30:00
      Live: Buy @ 09:30:00 pnl=120.50

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 4
'

# Copy-trade parity findings are emitted without a strategy type. This is the
# production-compatible parenthesized form whose first payload token is the
# instrument, rather than "TYPE on INSTRUMENT".
SAMPLE_COPY_TRADE_NO_TYPE_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
 ⚠ F_COPY_TRADE_PNL_DIVERGENCE    1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_COPY_TRADE_PNL_DIVERGENCE] Strategy 278 (RTY.v.0, SimRalph-1)
    copy-trade parity failure: source SimRalph-1 $100.00 vs mirror APEX-1 $0.00

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

SAMPLE_NEWTYPE_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies
 ⚠ F_BUG_TEST_NEWTYPE             1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_TEST_NEWTYPE] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)
    BT 6 trades, Live 10 — 4 extras
      BT: Buy @ 09:30:00
      Live: Buy @ 09:30:00 pnl=120.50

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 4
'

SAMPLE_PARTIAL_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies

NT EXECUTION CROSS-REFERENCE: no CSV for 2026-05-19 found; pass --nt-csv PATH or place export in ~/live/ninjatrader/backtests/
AUDIT_CSV_SKIPPED=true
'

# #1661 regression: live-bars source degradation is retained even after an
# Unknown/Discarded terminal-order result selects G_EXECUTION_OUTCOME_DEGRADED.
SAMPLE_1661_COMBINED_PARTIAL_OUTPUT='Auditing 2026-09-01

SESSION SUMMARY
  Enabled strategies: 1
  Strategies with trades: 0
  Total live trades: 0

DIVERGENCE CLASSIFICATION
 ⚠ G_EXECUTION_OUTCOME_DEGRADED    1 strategies

AUDIT_CAT_F_COUNT=0
AUDIT_LIVE_BAR_DEGRADED=true strategies=[1661] reason=daily-parquet-absent-live-unattested
AUDIT_VERDICT=PARTIAL
AUDIT_EXECUTION_OUTCOME_DEGRADED=true strategies=[1661]

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-09-01: 0
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

SAMPLE_ZERO_ACTIVITY_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 0
  Strategies with trades: 0
  Total live trades: 0
  Total live P&L: $0.00

DIVERGENCE CLASSIFICATION
   A_MATCH                        0 strategies

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-05-19: 0
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

SAMPLE_CATEGORY_I_FILES_OUTPUT='Auditing 2026-07-10

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies

  ⚠ CATEGORY I — SUPPRESSION DIVERGENCE: 2 finding(s)
    [I/emitted_but_not_executed] strategy_id=227 count=1 top_gate=None
      Engine emitted 1 signal(s) but only 0 reached the broker. Top gate: unknown.
    [I/emitted_but_not_executed] strategy_id=278 count=2 top_gate=sl_bar_overlap
      Engine emitted 7 signal(s) but only 5 reached the broker. Top gate: sl_bar_overlap.

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-07-10: 213
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

SAMPLE_CATEGORY_I_GH_FAILED_OUTPUT='Auditing 2026-07-10

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies
 ⚠ F_BUG_EXTRA_TRADES             1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_EXTRA_TRADES] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)
    BT 6 trades, Live 10 — 4 extras
      BT: Buy @ 09:30:00
      Live: Buy @ 09:30:00 pnl=120.50

  ⚠ CATEGORY I — SUPPRESSION DIVERGENCE: 2 finding(s)
    [I/emitted_but_not_executed] strategy_id=227 count=1 top_gate=None
      Engine emitted 1 signal(s) but only 0 reached the broker. Top gate: unknown.
    [I/emitted_but_not_executed] strategy_id=278 count=2 top_gate=sl_bar_overlap
      Engine emitted 7 signal(s) but only 5 reached the broker. Top gate: sl_bar_overlap.

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-07-10: 213
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 4
'

SAMPLE_CATEGORY_I_NO_FILE_OUTPUT='Auditing 2026-07-10

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies

  ⚠ CATEGORY I — SUPPRESSION DIVERGENCE: 1 finding(s)
    [I/emitted_but_not_executed] strategy_id=999 count=1 top_gate=firm_floor_stale_snapshot
      Engine emitted 1 signal(s) but only 0 reached the broker. Top gate: firm_floor_stale_snapshot.

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-07-10: 213
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

SAMPLE_CATEGORY_I_EMPTY_OUTPUT='Auditing 2026-07-10

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
   B_DATA_SOURCE                  8 strategies
   D_RISK_GATE                   13 strategies

  ✓ No Category I findings

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  NT executions for 2026-07-10: 213
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'

# ────────────────────────────────────────────────────────────────────────
# Mock factories — write to a per-test tmpdir so we can inspect calls
# ────────────────────────────────────────────────────────────────────────
write_mock_audit() {
  local output_var="$1"
  cat > "$TMPDIR/mock_audit.sh" <<EOF
#!/usr/bin/env bash
cat <<'AUDIT_EOF'
${!output_var}
AUDIT_EOF
EOF
  chmod +x "$TMPDIR/mock_audit.sh"
  export PMAUDIT_AUDIT_CMD="bash $TMPDIR/mock_audit.sh"
}

write_mock_db() {
  local orphans="$1"
  local phantoms="$2"
  cat > "$TMPDIR/mock_db.sh" <<EOF
#!/usr/bin/env bash
# Ignore all args; emit fixed orphan|phantom line.
echo "${orphans}|${phantoms}"
EOF
  chmod +x "$TMPDIR/mock_db.sh"
  export PMAUDIT_DB_CMD="bash $TMPDIR/mock_db.sh"
}

write_mock_gh() {
  cat > "$TMPDIR/mock_gh.sh" <<'EOF'
#!/usr/bin/env bash
# Records every invocation to $PMAUDIT_GH_LOG.
echo "gh $*" >> "$PMAUDIT_GH_LOG"
case "$1" in
  issue)
    case "$2" in
      list)
        # Always return empty JSON list (no prior issues for this date).
        echo "[]"
        ;;
      create)
        # Emit a fake issue URL on stdout.
        echo "https://github.com/jdrolls/ralph-trades-v3/issues/999"
        ;;
    esac
    ;;
esac
exit 0
EOF
  chmod +x "$TMPDIR/mock_gh.sh"
  export PMAUDIT_GH_CMD="bash $TMPDIR/mock_gh.sh"
}

# Stateful gh stub for recurrence tests. It deliberately accepts the same
# issue list/view/comment/create shapes that the production recurrence route
# uses, while every external effect stays inside TMPDIR.
write_mock_gh_recurrence() {
  export PMAUDIT_GH_COUNTER="$TMPDIR/gh_counter"
  : > "$PMAUDIT_GH_COUNTER"
  cat > "$TMPDIR/mock_gh_recurrence.sh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >> "$PMAUDIT_GH_LOG"
case "$1 $2" in
  "issue list")
    if [[ " $* " == *" --state closed "* ]]; then
      if [[ "${PMAUDIT_CLOSURE_LIST_FAIL:-0}" == "1" ]]; then
        echo "simulated closure list failure" >&2
        exit 1
      fi
      if [[ "${PMAUDIT_CLOSURE_LIST_STDERR:-0}" == "1" ]]; then
        echo "simulated closure list stderr noise" >&2
      fi
      if [[ " $* " == *" --label execution-fidelity "* ]]; then
        printf '%s\n' "${PMAUDIT_CLOSURE_FIDELITY_JSON:-[]}"
      else
        printf '%s\n' "${PMAUDIT_CLOSURE_DEGRADED_JSON:-[]}"
      fi
      exit 0
    fi
    if [[ "${PMAUDIT_GH_LIST_FAIL:-0}" == "1" ]]; then
      echo "simulated list failure" >&2
      exit 1
    fi
    printf '%s\n' "${PMAUDIT_GH_LIST_JSON:-[]}"
    ;;
  "issue view")
    if [[ "${PMAUDIT_GH_VIEW_FAIL:-0}" == "1" ]]; then
      echo "simulated view failure" >&2
      exit 1
    fi
    printf '{"state":"%s"}\n' "${PMAUDIT_GH_UMBRELLA_STATE:-OPEN}"
    ;;
  "issue comment")
    if [[ "${PMAUDIT_GH_COMMENT_FAIL:-0}" == "1" ]]; then
      echo "simulated comment failure" >&2
      exit 1
    fi
    args=("$@")
    for ((i=0; i < ${#args[@]} - 1; i++)); do
      if [[ "${args[i]}" == "--body-file" ]]; then
        printf 'comment-body: ' >> "$PMAUDIT_GH_LOG"
        cat "${args[i+1]}" >> "$PMAUDIT_GH_LOG"
        printf '\n' >> "$PMAUDIT_GH_LOG"
        break
      fi
    done
    ;;
  "issue reopen")
    if [[ " $* " != *" --comment "* ]]; then
      echo "reopen must include its comment" >&2
      exit 1
    fi
    if [[ "${PMAUDIT_CLOSURE_REOPEN_FAIL:-0}" == "1" ]]; then
      echo "simulated reopen failure" >&2
      exit 1
    fi
    ;;
  "issue create")
    args=("$@")
    for ((i=0; i < ${#args[@]} - 1; i++)); do
      if [[ "${args[i]}" == "--body-file" ]]; then
        cat "${args[i+1]}" >> "$PMAUDIT_GH_BODY_LOG"
        printf '\n' >> "$PMAUDIT_GH_BODY_LOG"
        break
      fi
    done
    n="$(wc -l < "$PMAUDIT_GH_COUNTER" | tr -d ' ')"
    n=$((900 + n + 1))
    printf '%s\n' "$n" >> "$PMAUDIT_GH_COUNTER"
    printf 'https://github.com/jdrolls/ralph-trades-v3/issues/%s\n' "$n"
    ;;
esac
exit 0
EOF
  chmod +x "$TMPDIR/mock_gh_recurrence.sh"
  export PMAUDIT_GH_CMD="bash $TMPDIR/mock_gh_recurrence.sh"
}

write_mock_telegram() {
  cat > "$TMPDIR/mock_telegram.sh" <<'EOF'
#!/usr/bin/env bash
echo "telegram $*" >> "$PMAUDIT_TG_LOG"
exit 0
EOF
  chmod +x "$TMPDIR/mock_telegram.sh"
  export PMAUDIT_TELEGRAM_CMD="bash $TMPDIR/mock_telegram.sh"
}

write_mock_log() {
  cat > "$TMPDIR/mock_log.sh" <<'EOF'
#!/usr/bin/env bash
echo "log_audit_run $*" >> "$PMAUDIT_LOG_LOG"
exit 0
EOF
  chmod +x "$TMPDIR/mock_log.sh"
  export PMAUDIT_LOG_CMD="bash $TMPDIR/mock_log.sh"
}

# ────────────────────────────────────────────────────────────────────────
# Test 1: PASS path — 0 bugs everywhere
# ────────────────────────────────────────────────────────────────────────
echo "=== TEST 1: PASS path (0 Cat F, 0 orphan, 0 phantom, CSV present) ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_1="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_1=$?

assert "T1.exit==0" "[ $EXIT_1 -eq 0 ]"
assert "T1.verdict=PASS" "printf '%s' \"\$OUTPUT_1\" | grep -q '^verdict=PASS$'"
assert "T1.strategies=25" "printf '%s' \"\$OUTPUT_1\" | grep -q '^strategies=25$'"
assert "T1.trades=79" "printf '%s' \"\$OUTPUT_1\" | grep -q '^trades=79$'"
assert "T1.cat_f_bugs=0" "printf '%s' \"\$OUTPUT_1\" | grep -q '^cat_f_bugs=0$'"
assert "T1.orphans=0" "printf '%s' \"\$OUTPUT_1\" | grep -q '^orphans=0$'"
assert "T1.phantoms=0" "printf '%s' \"\$OUTPUT_1\" | grep -q '^phantoms=0$'"
assert "T1.report_landed=true" "printf '%s' \"\$OUTPUT_1\" | grep -q '^report_landed=true$'"
assert "T1.MEMORY file exists" "[ -f \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
assert "T1.MEMORY non-empty" "[ -s \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
assert "T1.MEMORY contains PASS marker" "grep -q '✅ PASS' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T1.no gh issue create" "! grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T1.telegram fired" "grep -q '^telegram PASS' \"$PMAUDIT_TG_LOG\""
assert "T1.jsonl fired pass" "grep -q 'post_market cron pass' \"$PMAUDIT_LOG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 2: FAIL path — 1 Cat F bug
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 2: FAIL path (1 Cat F bug) ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_2="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_2=$?

assert "T2.exit==0" "[ $EXIT_2 -eq 0 ]"
assert "T2.verdict=FAIL" "printf '%s' \"\$OUTPUT_2\" | grep -q '^verdict=FAIL$'"
assert "T2.cat_f_bugs=1" "printf '%s' \"\$OUTPUT_2\" | grep -q '^cat_f_bugs=1$'"
assert "T2.MEMORY file exists" "[ -f \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
assert "T2.MEMORY contains FAIL marker" "grep -q '⚠️ FAIL' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T2.MEMORY contains F_BUG_EXTRA_TRADES" "grep -q 'F_BUG_EXTRA_TRADES' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T2.MEMORY contains Strategy 85" "grep -q 'Strategy 85' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T2.gh issue list called" "grep -q 'issue list' \"$PMAUDIT_GH_LOG\""
assert "T2.gh issue create called" "grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T2.telegram FAIL" "grep -q '^telegram FAIL' \"$PMAUDIT_TG_LOG\""
assert "T2.jsonl fail" "grep -q 'post_market cron fail' \"$PMAUDIT_LOG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 3: PARTIAL path — CSV skipped, no bugs
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 3: PARTIAL path (CSV skipped, 0 bugs) ==="
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_3="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_3=$?

assert "T3.exit==0" "[ $EXIT_3 -eq 0 ]"
assert "T3.verdict=PARTIAL" "printf '%s' \"\$OUTPUT_3\" | grep -q '^verdict=PARTIAL$'"
assert "T3.cat_f_bugs=0" "printf '%s' \"\$OUTPUT_3\" | grep -q '^cat_f_bugs=0$'"
assert "T3.MEMORY file exists" "[ -f \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
assert "T3.MEMORY contains PARTIAL marker" "grep -q '⚠️ PARTIAL' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T3.MEMORY contains single-layer note" "grep -q 'single-layer' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T3.audit-degraded gh issue filed" "grep -q 'audit-degraded' \"$PMAUDIT_GH_LOG\""
assert "T3.telegram PARTIAL" "grep -q '^telegram PARTIAL' \"$PMAUDIT_TG_LOG\""
assert "T3.jsonl partial" "grep -q 'post_market cron partial' \"$PMAUDIT_LOG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 3b: #1661 combined live-bars-unattested + Unknown/Discarded outcome
# must be PARTIAL, not PASS, with clean DB/CSV probes and no F findings.
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 3b: #1661 combined source/outcome degradation is PARTIAL ==="
setup_tmp
write_mock_audit SAMPLE_1661_COMBINED_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_3B="$(bash "$PIPELINE" 2026-09-01 2>"$TMPDIR/stderr.log")"
EXIT_3B=$?

assert "T3b.exit==0" "[ $EXIT_3B -eq 0 ]"
assert "T3b.verdict=PARTIAL (NOT PASS)" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^verdict=PARTIAL$'"
assert "T3b.no Category F findings" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^cat_f_bugs=0$'"
assert "T3b.live-bar degradation propagated" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^live_bar_degraded=true$'"
assert "T3b.execution-outcome degradation propagated" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^execution_outcome_degraded=true$'"
assert "T3b.generic producer PARTIAL propagated" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^producer_partial=true$'"
assert "T3b.clean DB probe remains verified" "printf '%s' \"\$OUTPUT_3B\" | grep -q '^db_probe_ok=true$'"
assert "T3b.live-bar degradation files durable audit issue" \
  "grep -q 'issue create.*exact live-bar provenance unavailable.*--label audit-degraded' \"\$PMAUDIT_GH_LOG\""
assert "T3b.live-bar degradation records recurrence" \
  "jq -e 'select(.signature == \"AUDIT_DEGRADED LIVE_BARS\" and .action == \"fresh\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# Same-day reruns must recognize the already-filed live-bar degradation issue
# instead of creating duplicate tracker/recurrence rows.
echo
echo "=== TEST 3c: live-bar degradation same-day dedup ==="
setup_tmp
write_mock_audit SAMPLE_1661_COMBINED_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_GH_LIST_JSON='[{"number":991,"title":"[Audit Degraded 2026-09-01] exact live-bar provenance unavailable"}]'
OUTPUT_3C="$(bash "$PIPELINE" 2026-09-01 2>"$TMPDIR/stderr.log")"
EXIT_3C=$?
unset PMAUDIT_GH_LIST_JSON
assert "T3c.exit==0" "[ $EXIT_3C -eq 0 ]"
assert "T3c.no duplicate issue create" "! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
assert "T3c.records same-day dedup" \
  "jq -e 'select(.signature == \"AUDIT_DEGRADED LIVE_BARS\" and .action == \"dedup_skip\" and .issue == 991)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 4: orphan/phantom from DB — drives verdict to FAIL
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 4: DB-side orphan triggers FAIL ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT  # No Cat F in script output
write_mock_db 2 0  # But 2 orphans in DB
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_4="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_4=$?

assert "T4.exit==0" "[ $EXIT_4 -eq 0 ]"
assert "T4.verdict=FAIL" "printf '%s' \"\$OUTPUT_4\" | grep -q '^verdict=FAIL$'"
assert "T4.orphans=2" "printf '%s' \"\$OUTPUT_4\" | grep -q '^orphans=2$'"
assert "T4.cat_f_bugs=0" "printf '%s' \"\$OUTPUT_4\" | grep -q '^cat_f_bugs=0$'"
assert "T4.db_probe_ok=true" "printf '%s' \"\$OUTPUT_4\" | grep -q '^db_probe_ok=true$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 4b: real ralph-live DB integration (manual gate, RUN_LIVE_DB_TEST=1)
# ────────────────────────────────────────────────────────────────────────
# Skipped by default. Exercises the actual production-style invocation
# (no mock — uses the default `ssh ralph-live PGPASSWORD=ralph psql ...` path).
# The mock-based TEST 4 above covers the eval-quoting regression (#305);
# this test covers the rest of the contract: the default invocation
# actually reaches ralph-live and returns a parseable `orphan|phantom` line.
#
# Run manually:
#   RUN_LIVE_DB_TEST=1 bash scripts/__tests__/test_post_market_audit_pipeline.sh
#
# Requirements:
#   - `ssh ralph-live` works without password (key auth)
#   - ralph-live's postgres is reachable at 127.0.0.1 with ralph/ralph
if [[ "${RUN_LIVE_DB_TEST:-0}" == "1" ]]; then
  echo
  echo "=== TEST 4b: real ralph-live DB integration (gated by RUN_LIVE_DB_TEST=1) ==="

  # Precondition: ssh ralph-live reachable. If not, SKIP loudly — never silent-pass.
  if ! ssh -o BatchMode=yes -o ConnectTimeout=5 ralph-live 'true' 2>/dev/null; then
    echo "  SKIP  T4b: ssh ralph-live unreachable — skipping to avoid silent pass"
  else
    setup_tmp
    write_mock_audit SAMPLE_PASS_OUTPUT
    # Intentionally DO NOT write_mock_db — let pipeline use the real default.
    unset PMAUDIT_DB_CMD
    write_mock_gh
    write_mock_telegram
    write_mock_log

    # Yesterday's UTC date as a known-quiet window (any well-formed YYYY-MM-DD works).
    LIVE_TEST_DATE="$(date -u -v-1d +%Y-%m-%d 2>/dev/null || date -u -d 'yesterday' +%Y-%m-%d)"
    [[ -n "$LIVE_TEST_DATE" ]] || LIVE_TEST_DATE="$(date -u +%Y-%m-%d)"

    OUTPUT_4B="$(bash "$PIPELINE" "$LIVE_TEST_DATE" 2>"$TMPDIR/stderr.log")"
    EXIT_4B=$?

    assert "T4b.exit==0" "[ $EXIT_4B -eq 0 ]"
    assert "T4b.orphans is integer" "printf '%s' \"\$OUTPUT_4B\" | grep -qE '^orphans=[0-9]+$'"
    assert "T4b.phantoms is integer" "printf '%s' \"\$OUTPUT_4B\" | grep -qE '^phantoms=[0-9]+$'"
    assert "T4b.db_probe_ok=true (real ssh succeeded)" "printf '%s' \"\$OUTPUT_4B\" | grep -q '^db_probe_ok=true$'"
    assert "T4b.no DB probe FAILED in stderr" "! grep -q 'DB probe FAILED' \"$TMPDIR/stderr.log\""
    cleanup_tmp
  fi
else
  echo
  echo "=== TEST 4b: real ralph-live DB integration (SKIPPED — set RUN_LIVE_DB_TEST=1 to run) ==="
fi

# ────────────────────────────────────────────────────────────────────────
# Test 4c: DB-side phantom-only triggers FAIL (verifies phantoms != orphans)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 4c: DB-side phantom-only triggers FAIL ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 3
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_4C="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_4C=$?

assert "T4c.exit==0" "[ $EXIT_4C -eq 0 ]"
assert "T4c.verdict=FAIL" "printf '%s' \"\$OUTPUT_4C\" | grep -q '^verdict=FAIL$'"
assert "T4c.orphans=0" "printf '%s' \"\$OUTPUT_4C\" | grep -q '^orphans=0$'"
assert "T4c.phantoms=3" "printf '%s' \"\$OUTPUT_4C\" | grep -q '^phantoms=3$'"
assert "T4c.cat_f_bugs=0" "printf '%s' \"\$OUTPUT_4C\" | grep -q '^cat_f_bugs=0$'"
assert "T4c.db_probe_ok=true" "printf '%s' \"\$OUTPUT_4C\" | grep -q '^db_probe_ok=true$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 4d: whitespace-only PMAUDIT_DB_CMD aborts (no silent PASS on misconfig)
# ────────────────────────────────────────────────────────────────────────
# Bash `${VAR:-default}` treats an *empty* PMAUDIT_DB_CMD as unset and
# falls back to the default — that path is fine. The dangerous case is
# whitespace-only (e.g. a config file that wrote "  " when something
# upstream got truncated): `${VAR:-default}` does NOT trigger the
# fallback, `read -ra` produces a zero-element array, and pre-hardening
# the pipeline would silently pipe SQL to nothing → DB_RAW empty →
# counts default to 0 → verdict=PASS. Empty-array guard must fire.
echo
echo "=== TEST 4d: whitespace-only PMAUDIT_DB_CMD aborts (no silent PASS) ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
# Whitespace-only — bypasses ${:-default} substitution.
export PMAUDIT_DB_CMD="   "
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_4D="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_4D=$?

assert "T4d.exit!=0 (refuses to silent-pass on misconfig)" "[ $EXIT_4D -ne 0 ]"
assert "T4d.stderr mentions empty PMAUDIT_DB_CMD" "grep -q 'PMAUDIT_DB_CMD is empty' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_DB_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 4e: DB probe failure (ssh down) downgrades verdict to PARTIAL
# ────────────────────────────────────────────────────────────────────────
# Pre-#305-hardening, an unreachable DB returned DB_RAW="|" via the ||
# fallback, both counts defaulted to 0, and verdict was PASS — silent
# failure on a day where the orphan check was effectively skipped.
echo
echo "=== TEST 4e: DB probe failure downgrades verdict to PARTIAL ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT

cat > "$TMPDIR/mock_db_fail.sh" <<'EOF'
#!/usr/bin/env bash
echo "ssh: connect to host ralph-live: Connection refused" >&2
exit 1
EOF
chmod +x "$TMPDIR/mock_db_fail.sh"
export PMAUDIT_DB_CMD="bash $TMPDIR/mock_db_fail.sh"

write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_4E="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_4E=$?

assert "T4e.exit==0 (report still lands)" "[ $EXIT_4E -eq 0 ]"
assert "T4e.verdict=PARTIAL (NOT PASS)" "printf '%s' \"\$OUTPUT_4E\" | grep -q '^verdict=PARTIAL$'"
assert "T4e.db_probe_ok=false" "printf '%s' \"\$OUTPUT_4E\" | grep -q '^db_probe_ok=false$'"
assert "T4e.MEMORY notes DB degradation" "grep -q 'DB-side reconciler did not return parseable output' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
cleanup_tmp
unset PMAUDIT_DB_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 4f: stderr noise (psql NOTICE) does NOT poison DB_RAW
# ────────────────────────────────────────────────────────────────────────
# Pre-#305-hardening, stderr was merged into stdout via 2>&1. A psql
# NOTICE landed on the first line, `head -1` grabbed it, the regex
# defense `[[ ... =~ ^[0-9]+$ ]] || COUNT=0` silently re-cast it to 0,
# and verdict was PASS — silent failure on a day with real orphans.
echo
echo "=== TEST 4f: stderr noise does not poison parsed counts ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT

cat > "$TMPDIR/mock_db_noisy.sh" <<'EOF'
#!/usr/bin/env bash
# Emit a psql-style NOTICE on stderr, then valid data on stdout. Pre-#305
# hardening would have ingested the NOTICE as DB_RAW's first line.
echo "NOTICE:  function pg_stat_clear_snapshot deprecation pending" >&2
echo "2|0"
EOF
chmod +x "$TMPDIR/mock_db_noisy.sh"
export PMAUDIT_DB_CMD="bash $TMPDIR/mock_db_noisy.sh"

write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_4F="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_4F=$?

assert "T4f.exit==0" "[ $EXIT_4F -eq 0 ]"
assert "T4f.verdict=FAIL (orphans parsed correctly despite stderr)" "printf '%s' \"\$OUTPUT_4F\" | grep -q '^verdict=FAIL$'"
assert "T4f.orphans=2 (not silenced to 0 by stderr)" "printf '%s' \"\$OUTPUT_4F\" | grep -q '^orphans=2$'"
assert "T4f.db_probe_ok=true" "printf '%s' \"\$OUTPUT_4F\" | grep -q '^db_probe_ok=true$'"
assert "T4f.stderr NOTICE surfaced in logs" "grep -q 'NOTICE:  function pg_stat_clear_snapshot' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_DB_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 5: MEMORY-missing anti-regression — read-only report dir → exit 1
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 5: MEMORY-missing anti-regression (read-only report dir) ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

# Force a non-writable report dir to simulate the original sandbox failure.
NONWRITABLE="$TMPDIR/nonwritable"
mkdir -p "$NONWRITABLE"
chmod 555 "$NONWRITABLE"
export PMAUDIT_REPORT_DIR="$NONWRITABLE"

OUTPUT_5="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_5=$?

# Restore so cleanup can rm.
chmod 755 "$NONWRITABLE"

assert "T5.exit==1 (anti-regression — pipeline refuses to claim success)" "[ $EXIT_5 -eq 1 ]"
assert "T5.report_landed=false" "printf '%s' \"\$OUTPUT_5\" | grep -q '^report_landed=false$'"
assert "T5.MEMORY-MISSING-ALERT telegram fired" "grep -q 'MEMORY-MISSING-ALERT' \"$PMAUDIT_TG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 6: dry-run mode — no gh, no telegram, no jsonl, but MEMORY still written
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 6: --dry-run mode ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 1 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_6="$(bash "$PIPELINE" --dry-run 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_6=$?

assert "T6.exit==0" "[ $EXIT_6 -eq 0 ]"
assert "T6.MEMORY file written" "[ -f \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
assert "T6.no gh calls" "! [ -s \"$PMAUDIT_GH_LOG\" ]"
assert "T6.no telegram calls" "! [ -s \"$PMAUDIT_TG_LOG\" ]"
assert "T6.no jsonl calls" "! [ -s \"$PMAUDIT_LOG_LOG\" ]"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 8: AUDIT_CMD argv preserves special characters verbatim (#307)
# ────────────────────────────────────────────────────────────────────────
# Pre-#307 the script eval'd "$PMAUDIT_AUDIT_CMD" — any `;`, `(`, `\``,
# single-quote, or `$(...)` in the command string or its expanded value
# would re-parse. The argv-array refactor passes the command as tokens;
# the test asserts a mock audit binary receives args verbatim and the
# special-character payload reaches downstream stages intact.
echo
echo "=== TEST 8: AUDIT_CMD argv passes special chars verbatim (#307) ==="
setup_tmp

# Audit output containing every character the issue calls out: semicolon,
# parens, single quote, backtick. Pre-#307 these could trigger eval reparse
# inside the AUDIT_CMD invocation surface; post-#307 they flow as data.
SAMPLE_SPECIAL_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $1,234.56; was previously (parens) `backtick` test `'\''quoted'\''`

DIVERGENCE CLASSIFICATION
   A_MATCH                       25 strategies

NT EXECUTION CROSS-REFERENCE
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'
write_mock_audit SAMPLE_SPECIAL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_8="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_8=$?

assert "T8.exit==0" "[ $EXIT_8 -eq 0 ]"
assert "T8.verdict=PASS (no eval reparse on special chars)" "printf '%s' \"\$OUTPUT_8\" | grep -q '^verdict=PASS$'"
assert "T8.strategies=25 parsed correctly" "printf '%s' \"\$OUTPUT_8\" | grep -q '^strategies=25$'"
assert "T8.MEMORY contains literal backtick from audit output" "grep -q 'backtick' \"$PMAUDIT_REPORT_DIR/2026-05-19.md\""
assert "T8.no eval-related stderr error" "! grep -qE 'syntax error|unexpected|unbound variable' \"$TMPDIR/stderr.log\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 9: TELEGRAM_CMD argv preserves special chars verbatim (#307)
# ────────────────────────────────────────────────────────────────────────
# Pre-#307: `eval "$PMAUDIT_TELEGRAM_CMD \"$VERDICT\" \"$BUG_COUNT\" ..."`
# would re-parse any `;`, `(`, backtick, or single quote in the issue list
# (gh issue titles can contain arbitrary text). The argv refactor passes
# each value as a single argv token to the telegram binary.
echo
echo "=== TEST 9: TELEGRAM_CMD argv passes special chars verbatim (#307) ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0

# Custom gh mock — synthesizes a fake issue URL where the title would have
# included problematic characters in a real gh server response. The mock
# emits a URL with `#NNN`; the script extracts NNN via grep -oE '#[0-9]+'.
# We then verify the telegram mock records the issue list verbatim.
write_mock_gh

# Telegram mock that records each argv token on its own line so we can
# assert exact boundary preservation (the bug class #307 closes).
cat > "$TMPDIR/mock_telegram_argv.sh" <<'EOF'
#!/usr/bin/env bash
{
  printf 'BEGIN_ARGV\n'
  for arg in "$@"; do
    printf 'ARG: %s\n' "$arg"
  done
  printf 'END_ARGV\n'
} >> "$PMAUDIT_TG_LOG"
exit 0
EOF
chmod +x "$TMPDIR/mock_telegram_argv.sh"
export PMAUDIT_TELEGRAM_CMD="bash $TMPDIR/mock_telegram_argv.sh"

write_mock_log

OUTPUT_9="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_9=$?

assert "T9.exit==0" "[ $EXIT_9 -eq 0 ]"
assert "T9.verdict=FAIL" "printf '%s' \"\$OUTPUT_9\" | grep -q '^verdict=FAIL$'"
# Verify each known argv landed as a discrete token:
#   verdict=FAIL  bug_count=1  issues=#999  strategies=25  trades=79  date=2026-05-19
assert "T9.argv: VERDICT is its own token" "grep -qE '^ARG: FAIL$' \"$PMAUDIT_TG_LOG\""
assert "T9.argv: BUG_COUNT is its own token" "grep -qE '^ARG: 1$' \"$PMAUDIT_TG_LOG\""
assert "T9.argv: STRATEGIES is its own token" "grep -qE '^ARG: 25$' \"$PMAUDIT_TG_LOG\""
assert "T9.argv: TRADES is its own token" "grep -qE '^ARG: 79$' \"$PMAUDIT_TG_LOG\""
assert "T9.argv: AUDIT_DATE is its own token" "grep -qE '^ARG: 2026-05-19$' \"$PMAUDIT_TG_LOG\""
assert "T9.argv: 6 args per telegram call (FAIL invocation)" "[ \"\$(grep -c '^ARG: ' \"$PMAUDIT_TG_LOG\")\" -ge 6 ]"
cleanup_tmp
unset PMAUDIT_TELEGRAM_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 10: MEMORY-MISSING-ALERT passes as single argv token (#307)
# ────────────────────────────────────────────────────────────────────────
# Pre-#307: `eval "$PMAUDIT_TELEGRAM_CMD FAIL 999 'MEMORY-MISSING-ALERT' ..."`
# — the single quotes were eval-time grouping, easy to break by future
# format change. argv pattern guarantees the sentinel arrives as one arg.
echo
echo "=== TEST 10: MEMORY-MISSING-ALERT is a single argv token (#307) ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh

cat > "$TMPDIR/mock_telegram_argv.sh" <<'EOF'
#!/usr/bin/env bash
{
  printf 'BEGIN_ARGV\n'
  for arg in "$@"; do
    printf 'ARG: %s\n' "$arg"
  done
  printf 'END_ARGV\n'
} >> "$PMAUDIT_TG_LOG"
exit 0
EOF
chmod +x "$TMPDIR/mock_telegram_argv.sh"
export PMAUDIT_TELEGRAM_CMD="bash $TMPDIR/mock_telegram_argv.sh"

write_mock_log

# Force the MEMORY-MISSING path: read-only report dir.
NONWRITABLE_10="$TMPDIR/nonwritable10"
mkdir -p "$NONWRITABLE_10"
chmod 555 "$NONWRITABLE_10"
export PMAUDIT_REPORT_DIR="$NONWRITABLE_10"

OUTPUT_10="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_10=$?

chmod 755 "$NONWRITABLE_10"

assert "T10.exit==1 (MEMORY missing)" "[ $EXIT_10 -eq 1 ]"
assert "T10.sentinel landed as ONE argv token" "grep -qE '^ARG: MEMORY-MISSING-ALERT$' \"$PMAUDIT_TG_LOG\""
# Anti-test: the sentinel must NOT have been split (no token containing literal `'`).
assert "T10.sentinel not surrounded by literal single-quotes" "! grep -qE \"ARG: 'MEMORY\" \"$PMAUDIT_TG_LOG\""
cleanup_tmp
unset PMAUDIT_TELEGRAM_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 11: LOG_CMD argv preserves special chars verbatim (#307)
# ────────────────────────────────────────────────────────────────────────
# Pre-#307: `eval "$PMAUDIT_LOG_CMD ... '$JSONL_SUMMARY' ..."` — the
# production JSONL_SUMMARY value contains `(s)` and `;` already
# (`1 execution bug(s); 25 strategies, ...`); the single-quote layer was
# the only thing preventing eval reparse. argv pattern eliminates that
# fragility — the value passes as a single token regardless of contents.
echo
echo "=== TEST 11: LOG_CMD argv passes special chars verbatim (#307) ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram

# Replace mock_log with argv-recording variant.
cat > "$TMPDIR/mock_log_argv.sh" <<'EOF'
#!/usr/bin/env bash
{
  printf 'BEGIN_ARGV\n'
  for arg in "$@"; do
    printf 'ARG: %s\n' "$arg"
  done
  printf 'END_ARGV\n'
} >> "$PMAUDIT_LOG_LOG"
exit 0
EOF
chmod +x "$TMPDIR/mock_log_argv.sh"
export PMAUDIT_LOG_CMD="bash $TMPDIR/mock_log_argv.sh"

OUTPUT_11="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_11=$?

assert "T11.exit==0" "[ $EXIT_11 -eq 0 ]"
# The production JSONL_SUMMARY has `(s); ` — was the eval-reparse landmine.
# Under argv it MUST arrive as a single ARG line with the parens and semicolons intact.
# The integer fields (bug count, strategy count, trade count) are parameterized
# rather than hardcoded so future SAMPLE_FAIL_OUTPUT changes don't false-fail
# this assertion (per pr-test-analyzer Finding 2). The boundary check — that
# `(s);` is preserved INSIDE one token, no fragmentation across tokens — is
# preserved by anchoring on `^ARG: ` / `$` and the literal `execution bug(s);`
# substring.
assert "T11.JSONL_SUMMARY arrives as ONE argv token (parens + semicolon intact)" \
  "grep -qE '^ARG: [0-9]+ execution bug\\(s\\); [0-9]+ strategies, [0-9]+ trades; pipeline=preExec$' \"$PMAUDIT_LOG_LOG\""
assert "T11.check_type=post_market is its own token" "grep -qE '^ARG: post_market$' \"$PMAUDIT_LOG_LOG\""
assert "T11.source=cron is its own token" "grep -qE '^ARG: cron$' \"$PMAUDIT_LOG_LOG\""
assert "T11.result=fail is its own token" "grep -qE '^ARG: fail$' \"$PMAUDIT_LOG_LOG\""
# Anti-test: the summary must NOT have been split — no `ARG: ` line of just
# a bare integer (would mean ssh fragmented the summary across multiple tokens).
assert "T11.summary not fragmented (no bare-integer arg)" "! grep -qE '^ARG: [0-9]+$' \"$PMAUDIT_LOG_LOG\""
# Anti-test: the literal `(` did NOT open a subshell (no error trace in stderr).
assert "T11.no subshell error in stderr" "! grep -qE 'unexpected|syntax error|command not found' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_LOG_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 12: Empty-array guards — each refactored *_CMD aborts on whitespace-only (#307)
# ────────────────────────────────────────────────────────────────────────
# Mirror Test 4d's PMAUDIT_DB_CMD whitespace-only check for the three new
# argv vars. `${VAR:-default}` does not trigger on whitespace-only — `read
# -ra` produces a zero-element array — silent default to noop without
# the guard. Each guard message names the offending var.
echo
echo "=== TEST 12a: PMAUDIT_AUDIT_CMD whitespace-only aborts (no silent skip) ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log
export PMAUDIT_AUDIT_CMD="   "

OUTPUT_12A="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_12A=$?

assert "T12a.exit!=0" "[ $EXIT_12A -ne 0 ]"
assert "T12a.stderr names PMAUDIT_AUDIT_CMD" "grep -q 'PMAUDIT_AUDIT_CMD is empty' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_AUDIT_CMD

echo
echo "=== TEST 12b: PMAUDIT_TELEGRAM_CMD whitespace-only aborts ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_log
export PMAUDIT_TELEGRAM_CMD="   "

OUTPUT_12B="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_12B=$?

assert "T12b.exit!=0" "[ $EXIT_12B -ne 0 ]"
assert "T12b.stderr names PMAUDIT_TELEGRAM_CMD" "grep -q 'PMAUDIT_TELEGRAM_CMD is empty' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_TELEGRAM_CMD

echo
echo "=== TEST 12c: PMAUDIT_LOG_CMD whitespace-only aborts ==="
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
export PMAUDIT_LOG_CMD="   "

OUTPUT_12C="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_12C=$?

assert "T12c.exit!=0" "[ $EXIT_12C -ne 0 ]"
assert "T12c.stderr names PMAUDIT_LOG_CMD" "grep -q 'PMAUDIT_LOG_CMD is empty' \"$TMPDIR/stderr.log\""
cleanup_tmp
unset PMAUDIT_LOG_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 13: zero `eval` invocations remain in pipeline.sh (#307 ISC-3)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 13: pipeline.sh has zero eval invocations (#307) ==="
EVAL_HITS="$(grep -cE '^[[:space:]]*eval\b|eval "' "$PIPELINE" || true)"
assert "T13.no eval in pipeline.sh" "[ \"$EVAL_HITS\" -eq 0 ]"

# ────────────────────────────────────────────────────────────────────────
# Test 7: malformed audit output (missing SESSION SUMMARY) → abort
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 7: malformed audit output aborts loudly ==="
setup_tmp
MALFORMED_OUTPUT='some random garbage with no markers'
write_mock_audit MALFORMED_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_7="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_7=$?

assert "T7.exit!=0 (refuses to silent-pass on malformed input)" "[ $EXIT_7 -ne 0 ]"
assert "T7.MEMORY file NOT written" "[ ! -f \"$PMAUDIT_REPORT_DIR/2026-05-19.md\" ]"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 14: new detector types soak for three distinct audit sessions
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 14: detector arming soak ==="
setup_tmp
write_mock_audit SAMPLE_NEWTYPE_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_SOAK_1="$(bash "$PIPELINE" 2026-06-01 2>"$TMPDIR/stderr.log")"
EXIT_SOAK_1=$?
assert "T14.soak1.exit==0" "[ $EXIT_SOAK_1 -eq 0 ]"
assert "T14.soak1.stdout=1" "printf '%s' \"\$OUTPUT_SOAK_1\" | grep -q '^soaking=1$'"
assert "T14.soak1.no gh create" "! grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T14.soak1.report marker" "grep -q '\[SOAK 1/3\]' \"$PMAUDIT_REPORT_DIR/2026-06-01.md\""
assert "T14.soak1.registry row" "grep -q '\"finding_type\":\"F_BUG_TEST_NEWTYPE\".*\"status\":\"soak\".*\"sessions_seen\":1' \"$PMAUDIT_ARMING_REGISTRY\""

: > "$PMAUDIT_GH_LOG"
OUTPUT_SOAK_2="$(bash "$PIPELINE" 2026-06-02 2>"$TMPDIR/stderr.log")"
EXIT_SOAK_2=$?
assert "T14.soak2.exit==0" "[ $EXIT_SOAK_2 -eq 0 ]"
assert "T14.soak2.stdout=1" "printf '%s' \"\$OUTPUT_SOAK_2\" | grep -q '^soaking=1$'"
assert "T14.soak2.no gh create" "! grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T14.soak2.report marker" "grep -q '\[SOAK 2/3\]' \"$PMAUDIT_REPORT_DIR/2026-06-02.md\""

: > "$PMAUDIT_GH_LOG"
OUTPUT_ARM_3="$(bash "$PIPELINE" 2026-06-03 2>"$TMPDIR/stderr.log")"
EXIT_ARM_3=$?
assert "T14.arm3.exit==0" "[ $EXIT_ARM_3 -eq 0 ]"
assert "T14.arm3.gh create" "grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T14.arm3.stdout=0" "printf '%s' \"\$OUTPUT_ARM_3\" | grep -q '^soaking=0$'"
assert "T14.arm3.no soak marker" "! grep -q '\[SOAK' \"$PMAUDIT_REPORT_DIR/2026-06-03.md\""
assert "T14.arm3.registry armed" "grep -q '\"finding_type\":\"F_BUG_TEST_NEWTYPE\".*\"status\":\"armed\"' \"$PMAUDIT_ARMING_REGISTRY\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 15: grandfathered types always file, including a corrupt registry
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 15: grandfathered detector filing ==="
setup_tmp
printf '%s\n' '{"finding_type":"F_BUG_EXTRA_TRADES","first_seen":"2026-01-01","status":"armed","sessions_seen":3,"sessions":["2026-01-01","2026-01-02","2026-01-03"],"armed_on":"2026-01-03"}' > "$PMAUDIT_ARMING_REGISTRY"
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_GRANDFATHERED="$(bash "$PIPELINE" 2026-06-04 2>"$TMPDIR/stderr.log")"
EXIT_GRANDFATHERED=$?
assert "T15.grandfathered.exit==0" "[ $EXIT_GRANDFATHERED -eq 0 ]"
assert "T15.grandfathered.gh create" "grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T15.grandfathered.soaking=0" "printf '%s' \"\$OUTPUT_GRANDFATHERED\" | grep -q '^soaking=0$'"
cleanup_tmp

echo
echo "=== TEST 16: corrupt registry fails toward grandfathered filing ==="
setup_tmp
printf '%s\n' '{not json' > "$PMAUDIT_ARMING_REGISTRY"
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_CORRUPT="$(bash "$PIPELINE" 2026-06-05 2>"$TMPDIR/stderr.log")"
EXIT_CORRUPT=$?
assert "T16.corrupt.exit==0" "[ $EXIT_CORRUPT -eq 0 ]"
assert "T16.corrupt.gh create" "grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T16.corrupt.stderr warning" "grep -q 'skipped malformed registry line' \"$TMPDIR/stderr.log\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 17: TWO distinct new types soaking in one run — exercises the
# SOAK_LINES multi-line join, which the single-finding soak tests never
# reach. Locks in correct soaking= count + one report bullet per finding,
# and guards the join against a shell-dependent separator regression.
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 17: multiple simultaneous soaking findings ==="
setup_tmp
SAMPLE_TWO_NEWTYPES_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
 ⚠ F_BUG_TEST_NEWTYPE             1 strategies
 ⚠ F_BUG_TEST_OTHERTYPE          1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_TEST_NEWTYPE] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)
    BT 6 trades, Live 10 — 4 extras
  [F_BUG_TEST_OTHERTYPE] Strategy 90 (bb_squeeze on NQ.v.0, SimRalph-2)
    BT 3 trades, Live 5 — 2 extras

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'
write_mock_audit SAMPLE_TWO_NEWTYPES_OUTPUT
write_mock_db 0 0
write_mock_gh
write_mock_telegram
write_mock_log

OUTPUT_TWO="$(bash "$PIPELINE" 2026-06-06 2>"$TMPDIR/stderr.log")"
EXIT_TWO=$?
assert "T17.two.exit==0" "[ $EXIT_TWO -eq 0 ]"
assert "T17.two.soaking=2 (not undercounted)" "printf '%s' \"\$OUTPUT_TWO\" | grep -q '^soaking=2$'"
assert "T17.two.no gh create" "! grep -q 'issue create' \"$PMAUDIT_GH_LOG\""
assert "T17.two.report has 2 distinct SOAK bullets" "[ \$(grep -c '^- \[SOAK 1/3\]' \"$PMAUDIT_REPORT_DIR/2026-06-06.md\") -eq 2 ]"
assert "T17.two.telegram says 2 soaking" "grep -q '2 soaking' \"$PMAUDIT_TG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 18: evidence body survives byte-identical via --body-file (#984)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 18: evidence body survives byte-identical via --body-file (#984) ==="
setup_tmp
export TMPDIR
SAMPLE_DOLLAR_OUTPUT='Auditing 2026-05-19

SESSION SUMMARY
  Enabled strategies: 30
  Strategies with trades: 25
  Total live trades: 79
  Total live P&L: $441.25

DIVERGENCE CLASSIFICATION
   A_MATCH                        7 strategies
 ⚠ F_BUG_EXTRA_TRADES             1 strategies

EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX
  [F_BUG_EXTRA_TRADES] Strategy 77 (trend_mtf on ES.v.0, SimRalph-9) net=$-125.00 $0.00 `bt` $(pwd) bundle.timeline=$(printf bundle-shell-must-remain-data)

NT EXECUTION CROSS-REFERENCE
  Source: /tmp/nt.csv
  Phantom DB fills (Ralph Filled, no NT exec): 0
  Race-condition misses (NT exec, no Ralph row): 0
'
printf '%s\n' '{"finding_type":"F_BUG_EXTRA_TRADES","first_seen":"2026-01-01","status":"armed","sessions_seen":3,"sessions":["2026-01-01","2026-01-02","2026-01-03"],"armed_on":"2026-01-03"}' > "$PMAUDIT_ARMING_REGISTRY"
write_mock_audit SAMPLE_DOLLAR_OUTPUT
write_mock_db 0 0
cat > "$TMPDIR/mock_gh_capture.sh" <<'EOF'
#!/usr/bin/env bash
printf 'gh %s\n' "$*" >> "$PMAUDIT_GH_LOG"
case "$1" in
  issue)
    case "$2" in
      list)
        printf '[]\n'
        ;;
      create)
        shift 2
        while [[ $# -gt 0 ]]; do
          if [[ "$1" == "--body-file" ]]; then
            [[ $# -ge 2 ]] || exit 2
            cat "$2" > "$TMPDIR/created_body.txt" || exit 2
            break
          fi
          shift
        done
        [[ -f "$TMPDIR/created_body.txt" ]] || exit 2
        printf 'https://github.com/jdrolls/ralph-trades-v3/issues/999\n'
        ;;
    esac
    ;;
esac
exit 0
EOF
chmod +x "$TMPDIR/mock_gh_capture.sh"
export PMAUDIT_GH_CMD="bash $TMPDIR/mock_gh_capture.sh"
write_mock_telegram
write_mock_log

OUTPUT_18="$(bash "$PIPELINE" 2026-05-19 2>"$TMPDIR/stderr.log")"
EXIT_18=$?
LITERAL_NET='net=$-125.00'
LITERAL_ZERO='$0.00'
LITERAL_BACKTICKS='`bt`'
LITERAL_PWD='$(pwd)'
LITERAL_BUNDLE='bundle.timeline=$(printf bundle-shell-must-remain-data)'
REAL_CWD="$PWD"

assert "T18.exit==0" "[ \$EXIT_18 -eq 0 ]"
assert "T18.verdict=FAIL" "printf '%s' \"\$OUTPUT_18\" | grep -q '^verdict=FAIL$'"
assert "T18.created body exists" "[ -f \"\$TMPDIR/created_body.txt\" ]"
assert "T18.gh uses --body-file" "grep -q -- '--body-file' \"\$PMAUDIT_GH_LOG\""
assert "T18.literal net dollar survives" "grep -qF \"\$LITERAL_NET\" \"\$TMPDIR/created_body.txt\""
assert "T18.literal zero dollar survives" "grep -qF \"\$LITERAL_ZERO\" \"\$TMPDIR/created_body.txt\""
assert "T18.literal backticks survive" "grep -qF \"\$LITERAL_BACKTICKS\" \"\$TMPDIR/created_body.txt\""
assert "T18.literal command substitution survives" "grep -qF \"\$LITERAL_PWD\" \"\$TMPDIR/created_body.txt\""
assert "T18.literal bundle timeline survives" "grep -qF \"\$LITERAL_BUNDLE\" \"\$TMPDIR/created_body.txt\""
assert "T18.bundle shell text was not evaluated" "! grep -Fxq 'bundle-shell-must-remain-data' \"\$TMPDIR/created_body.txt\""
assert "T18.no expanded working directory" "! grep -qF \"\$REAL_CWD\" \"\$TMPDIR/created_body.txt\""
assert "T18.no worktree path" "! grep -q '/ralph-worktrees/' \"\$TMPDIR/created_body.txt\""
cleanup_tmp
unset PMAUDIT_GH_CMD

# ────────────────────────────────────────────────────────────────────────
# Test 19: recurrence ledger signatures and promotion lifecycle (#978)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 19: recurrence signature + July promotion lifecycle ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log

for recurrence_date in 2026-07-01 2026-07-02 2026-07-03 2026-07-04; do
  OUTPUT_RECURRENCE="$(bash "$PIPELINE" "$recurrence_date" 2>"$TMPDIR/stderr.log")"
  EXIT_RECURRENCE=$?
  assert "T19.$recurrence_date.exit==0" "[ $EXIT_RECURRENCE -eq 0 ]"
done

SIGNATURE_19='F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0'
assert "T19.signature has identity type instrument and no date" \
  "jq -e --arg s \"\$SIGNATURE_19\" 'select(.signature == \$s)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T19.first two dates fresh" \
  "[ \"\$(jq -r 'select(.action == \"fresh\") | .date' \"\$PMAUDIT_OCCURRENCE_LEDGER\" | sort | tr '\\n' ' ')\" = '2026-07-01 2026-07-02 ' ]"
assert "T19.third date creates umbrella and comments occurrence #3" \
  "jq -e 'select(.date == \"2026-07-03\" and .action == \"umbrella_comment\" and .issue == 903)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T19.fourth date comments existing open umbrella" \
  "jq -e 'select(.date == \"2026-07-04\" and .action == \"umbrella_comment\" and .issue == 903)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T19.registry records umbrella signature" \
  "jq -e --arg s \"\$SIGNATURE_19\" 'select(.signature == \$s and .umbrella_issue == 903 and .occurrence_count == 3 and (.prior_issues == [901,902]))' \"\$PMAUDIT_RECURRING_REGISTRY\" >/dev/null"
assert "T19.exactly fresh fresh umbrella create" "[ \$(grep -c 'issue create' \"\$PMAUDIT_GH_LOG\") -eq 3 ]"
assert "T19.umbrella is labeled" "grep -q 'umbrella' \"\$PMAUDIT_GH_LOG\""
assert "T19.promotion announcement sent" "grep -q '^telegram RECURRENCE-PROMOTED' \"\$PMAUDIT_TG_LOG\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 20: date window, same-day dedup, and initial-list fail-closed (#978)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 20: recurrence window + dedup + fail-closed list ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log

SIGNATURE_20='F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0'
printf '%s\n' "$(jq -nc --arg date 2026-06-15 --arg signature "$SIGNATURE_20" --arg action fresh --argjson issue 700 '{date:$date,signature:$signature,action:$action,issue:$issue}')" >> "$PMAUDIT_OCCURRENCE_LEDGER"
OUTPUT_WINDOW="$(bash "$PIPELINE" 2026-07-01 2>"$TMPDIR/stderr.log")"
EXIT_WINDOW=$?
assert "T20.old (>14-day) row ignored, so first date is fresh" "[ $EXIT_WINDOW -eq 0 ] && jq -e 'select(.date == \"2026-07-01\" and .action == \"fresh\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
printf '%s\n' \
  "$(jq -nc --arg date 2026-07-01 --arg signature "$SIGNATURE_20" --arg action fresh --argjson issue 701 '{date:$date,signature:$signature,action:$action,issue:$issue}')" \
  "$(jq -nc --arg date 2026-07-02 --arg signature "$SIGNATURE_20" --arg action fresh --argjson issue 702 '{date:$date,signature:$signature,action:$action,issue:$issue}')" \
  > "$PMAUDIT_OCCURRENCE_LEDGER"
export PMAUDIT_GH_LIST_JSON='[{"number":888,"title":"[Post-Market 2026-07-03] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0"}]'
OUTPUT_DEDUP="$(bash "$PIPELINE" 2026-07-03 2>"$TMPDIR/stderr.log")"
EXIT_DEDUP=$?
unset PMAUDIT_GH_LIST_JSON
OUTPUT_AFTER_DEDUP="$(bash "$PIPELINE" 2026-07-04 2>"$TMPDIR/stderr.log")"
EXIT_AFTER_DEDUP=$?
assert "T20.same-day dedup logged with existing issue" "[ $EXIT_DEDUP -eq 0 ] && jq -e 'select(.date == \"2026-07-03\" and .action == \"dedup_skip\" and .issue == 888)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T20.dedup skip does not inflate count; next date promotes" "[ $EXIT_AFTER_DEDUP -eq 0 ] && jq -e 'select(.date == \"2026-07-04\" and .action == \"umbrella_comment\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_GH_LIST_FAIL=1
OUTPUT_LIST_FAIL="$(bash "$PIPELINE" 2026-07-01 2>"$TMPDIR/stderr.log")"
EXIT_LIST_FAIL=$?
unset PMAUDIT_GH_LIST_FAIL
assert "T20.initial list failure files/comments nothing" "[ $EXIT_LIST_FAIL -eq 0 ] && ! grep -qE 'issue (create|comment)' \"\$PMAUDIT_GH_LOG\""
assert "T20.initial list failure appends no filing action" "! [ -s \"\$PMAUDIT_OCCURRENCE_LEDGER\" ]"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 21: unavailable umbrella recovery and audit-degraded promotion (#978)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 21: recurrence recovery + degraded promotion ==="
for failure_mode in closed comment; do
  setup_tmp
  write_mock_audit SAMPLE_FAIL_OUTPUT
  write_mock_db 0 0
  write_mock_gh_recurrence
  write_mock_telegram
  write_mock_log
  printf '%s\n' \
    "$(jq -nc --arg date 2026-07-01 --arg signature "$SIGNATURE_20" --arg action fresh --argjson issue 701 '{date:$date,signature:$signature,action:$action,issue:$issue}')" \
    "$(jq -nc --arg date 2026-07-02 --arg signature "$SIGNATURE_20" --arg action fresh --argjson issue 702 '{date:$date,signature:$signature,action:$action,issue:$issue}')" \
    > "$PMAUDIT_OCCURRENCE_LEDGER"
  printf '%s\n' "$(jq -nc --arg signature "$SIGNATURE_20" --argjson umbrella_issue 777 '{signature:$signature,umbrella_issue:$umbrella_issue,first_seen:"2026-07-01",occurrence_count:3,prior_issues:[701,702],notes:"seed"}')" > "$PMAUDIT_RECURRING_REGISTRY"
  if [[ "$failure_mode" == "closed" ]]; then
    export PMAUDIT_GH_UMBRELLA_STATE=CLOSED
  else
    export PMAUDIT_GH_COMMENT_FAIL=1
  fi
  OUTPUT_RECOVERY="$(bash "$PIPELINE" 2026-07-03 2>"$TMPDIR/stderr.log")"
  EXIT_RECOVERY=$?
  unset PMAUDIT_GH_UMBRELLA_STATE PMAUDIT_GH_COMMENT_FAIL
  assert "T21.$failure_mode umbrella falls through to fresh plus alarm" \
    "[ $EXIT_RECOVERY -eq 0 ] && jq -e 'select(.date == \"2026-07-03\" and .action == \"fresh\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null && grep -q '^telegram RECURRENCE-ALARM' \"\$PMAUDIT_TG_LOG\""
  cleanup_tmp
done

setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
for degraded_date in 2026-07-01 2026-07-02 2026-07-03; do
  OUTPUT_DEGRADED="$(bash "$PIPELINE" "$degraded_date" 2>"$TMPDIR/stderr.log")"
  EXIT_DEGRADED=$?
  assert "T21.degraded.$degraded_date.exit==0" "[ $EXIT_DEGRADED -eq 0 ]"
done
assert "T21.degraded signature promotes through umbrella" \
  "jq -e 'select(.signature == \"AUDIT_DEGRADED NT_CSV\" and .date == \"2026-07-03\" and .action == \"umbrella_comment\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T21.degraded registry row exists" \
  "jq -e 'select(.signature == \"AUDIT_DEGRADED NT_CSV\")' \"\$PMAUDIT_RECURRING_REGISTRY\" >/dev/null"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 22: pre-existing OPEN umbrella routes on occurrence #1 (#978) — the
# treadmill-stop for operator-curated umbrellas (#343/#366) whose ledger
# history is empty at rollout. A registry hit must route immediately, NOT
# wait for 3 ledger occurrences, and must NOT create a duplicate umbrella.
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 22: known OPEN umbrella routes immediately (no re-file, no dup) ==="
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
SIGNATURE_22='F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0'
# Canonical operator-curated umbrella row (rich schema, as State/recurring_signatures.jsonl holds).
printf '%s\n' "$(jq -nc --arg s "$SIGNATURE_22" '{signature:$s,umbrella_issue:343,first_seen:"2026-05-13",occurrence_count:4,prior_issues:[221,243,270,335],notes:"seed"}')" > "$PMAUDIT_RECURRING_REGISTRY"
OUTPUT_22="$(bash "$PIPELINE" 2026-07-05 2>"$TMPDIR/stderr.log")"
EXIT_22=$?
assert "T22.exit==0" "[ $EXIT_22 -eq 0 ]"
assert "T22.first occurrence routes to existing umbrella (no fresh file)" \
  "jq -e 'select(.date == \"2026-07-05\" and .action == \"umbrella_comment\" and .issue == 343)' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T22.no umbrella-comment fresh file created" "! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
assert "T22.commented on the existing umbrella" "grep -q 'issue comment 343' \"\$PMAUDIT_GH_LOG\""
assert "T22.no duplicate registry row appended" "[ \$(grep -c '\"umbrella_issue\":343' \"\$PMAUDIT_RECURRING_REGISTRY\") -eq 1 ]"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 23: closed-issue closure-verification sweep (#979)
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 23: closure-verification sweep ==="

# Unit-test the pure comparison transform without running the pipeline body.
TITLE_SIGNATURE_FUNCTION="$(sed -n '/^title_signature() {/,/^}$/p' "$PIPELINE")"
run_title_signature() {
  local signature_script
  signature_script="${TITLE_SIGNATURE_FUNCTION}"$'\n''title_signature "$1"'
  bash -c "$signature_script" -- "$1"
}
CAT_F_INSTRUMENT_FUNCTION="$(sed -n '/^cat_f_instrument() {/,/^}$/p' "$PIPELINE")"
CAT_F_SIGNATURE_FUNCTION="$(sed -n '/^cat_f_occurrence_signature() {/,/^}$/p' "$PIPELINE")"
run_cat_f_occurrence_signature() {
  local signature_script
  signature_script="${CAT_F_INSTRUMENT_FUNCTION}"$'\n'"${CAT_F_SIGNATURE_FUNCTION}"$'\n''cat_f_occurrence_signature "$1"'
  bash -c "$signature_script" -- "$1"
}
SIG_POST="$(run_title_signature '[Post-Market 2026-07-10] F_COPY_TRADE_PNL_DIVERGENCE: Strategy 278 RTY.v.0')"
SIG_DEGRADED="$(run_title_signature '[Audit Degraded 2026-07-10] NT CSV cross-reference skipped')"
SIG_CATEGORY_I="$(run_title_signature '[Category I tracker] Foo')"
SIG_UMBRELLA="$(run_title_signature '[Post-Market Umbrella] X')"
assert "T23.title_signature Post-Market title" "[ \"\$SIG_POST\" = 'PM|F_COPY_TRADE_PNL_DIVERGENCE: Strategy 278 RTY.v.0' ]"
assert "T23.title_signature Audit Degraded title" "[ \"\$SIG_DEGRADED\" = 'AD|NT CSV cross-reference skipped' ]"
SIG_LIVE_DEGRADED="$(run_title_signature '[Audit Degraded 2026-07-10] exact live-bar provenance unavailable')"
assert "T23.title_signature live-bar Audit Degraded title" "[ \"\$SIG_LIVE_DEGRADED\" = 'AD|exact live-bar provenance unavailable' ]"
assert "T23.title_signature Category I title" "[ \"\$SIG_CATEGORY_I\" = 'CI|Foo' ]"
assert "T23.title_signature excludes umbrella" "[ -z \"\$SIG_UMBRELLA\" ]"

# Keep the recurrence-ledger key byte-for-byte compatible with the pre-#979
# copy-trade history, while ordinary F_BUG findings retain their strategy type.
COPY_TRADE_NO_TYPE_LINE='  [F_COPY_TRADE_PNL_DIVERGENCE] Strategy 278 (RTY.v.0, SimRalph-1)'
COPY_TRADE_ON_LINE='  [F_COPY_TRADE_PNL_DIVERGENCE] Strategy 278 (unknown on RTY.v.0, SimRalph-1)'
NORMAL_BUG_LINE='  [F_BUG_EXTRA_TRADES] Strategy 85 (trend_mtf on ES.v.0, SimRalph-7)'
COPY_TRADE_SIGNATURE="$(run_cat_f_occurrence_signature "$COPY_TRADE_NO_TYPE_LINE")"
COPY_TRADE_ON_SIGNATURE="$(run_cat_f_occurrence_signature "$COPY_TRADE_ON_LINE")"
NORMAL_BUG_SIGNATURE="$(run_cat_f_occurrence_signature "$NORMAL_BUG_LINE")"
assert "T23.copy no-type fixture falls back to parenthesized instrument" "[ \"\$COPY_TRADE_SIGNATURE\" = 'F_COPY_TRADE_PNL_DIVERGENCE Strategy 278 RTY.v.0' ]"
assert "T23.copy on-form fixture keeps canonical no-type signature" "[ \"\$COPY_TRADE_ON_SIGNATURE\" = 'F_COPY_TRADE_PNL_DIVERGENCE Strategy 278 RTY.v.0' ]"
assert "T23.normal F_BUG fixture retains strategy type" "[ \"\$NORMAL_BUG_SIGNATURE\" = 'F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0' ]"

# Fresh copy-trade filings must use the same historical occurrence key.
setup_tmp
write_mock_audit SAMPLE_COPY_TRADE_NO_TYPE_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
OUTPUT_COPY_FRESH="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_COPY_FRESH=$?
assert "T23.copy fresh occurrence keeps historical signature" "[ $EXIT_COPY_FRESH -eq 0 ] && jq -e 'select(.action == \"fresh\" and .signature == \"F_COPY_TRADE_PNL_DIVERGENCE Strategy 278 RTY.v.0\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null && grep -q 'Strategy 278 RTY.v.0' \"\$PMAUDIT_GH_LOG\" && ! grep -q 'Strategy 278 unknown' \"\$PMAUDIT_GH_LOG\""
cleanup_tmp

# A matching closed copy-trade issue reopens with that same historical key.
setup_tmp
write_mock_audit SAMPLE_COPY_TRADE_NO_TYPE_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":837,"title":"[Post-Market 2026-07-01] F_COPY_TRADE_PNL_DIVERGENCE: Strategy 278 RTY.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_COPY_REOPEN="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_COPY_REOPEN=$?
assert "T23.copy reopen occurrence keeps historical signature" "[ $EXIT_COPY_REOPEN -eq 0 ] && grep -q '^gh issue reopen 837 ' \"\$PMAUDIT_GH_LOG\" && jq -e 'select(.issue == 837 and .action == \"reopen\" and .signature == \"F_COPY_TRADE_PNL_DIVERGENCE Strategy 278 RTY.v.0\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
cleanup_tmp

# A successful reopen disappears from the next closed-list query, but its
# same-day reopen ledger evidence still suppresses a fresh dated filing.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":838,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_REOPEN_REHYDRATE_1="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_REHYDRATE_1=$?
export PMAUDIT_CLOSURE_FIDELITY_JSON='[]'
OUTPUT_REOPEN_REHYDRATE_2="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_REHYDRATE_2=$?
assert "T23.reopen rehydrates after closed list empties" "[ $EXIT_REOPEN_REHYDRATE_1 -eq 0 ] && [ $EXIT_REOPEN_REHYDRATE_2 -eq 0 ] && [ \"\$(grep -c '^gh issue reopen 838 ' \"\$PMAUDIT_GH_LOG\")\" -eq 1 ] && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\" && [ \"\$(jq -s '[.[] | select(.issue == 838 and .action == \"reopen\")] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\")\" -eq 1 ]"
cleanup_tmp

# A stale closed-list response may still include the reopened issue.  The
# rehydrated signature must suppress both a second reopen and a duplicate row.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":839,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_REOPEN_STICKY_1="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_STICKY_1=$?
OUTPUT_REOPEN_STICKY_2="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_STICKY_2=$?
assert "T23.reopen sticky closed list is idempotent" "[ $EXIT_REOPEN_STICKY_1 -eq 0 ] && [ $EXIT_REOPEN_STICKY_2 -eq 0 ] && [ \"\$(grep -c '^gh issue reopen 839 ' \"\$PMAUDIT_GH_LOG\")\" -eq 1 ] && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\" && [ \"\$(jq -s '[.[] | select(.issue == 839 and .action == \"reopen\")] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\")\" -eq 1 ]"
cleanup_tmp

# Multiple recently closed daily issues can share a title signature.  Reopen
# only the oldest deterministic candidate and suppress the rest.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":841,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-07T18:00:00Z","labels":[{"name":"execution-fidelity"}]},{"number":840,"title":"[Post-Market 2026-07-02] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_REOPEN_DUPLICATES="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_DUPLICATES=$?
assert "T23.reopen chooses one oldest duplicate title signature" "[ $EXIT_REOPEN_DUPLICATES -eq 0 ] && grep -q '^gh issue reopen 841 ' \"\$PMAUDIT_GH_LOG\" && ! grep -q '^gh issue reopen 840 ' \"\$PMAUDIT_GH_LOG\" && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\" && [ \"\$(jq -s '[.[] | select(.action == \"reopen\")] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\")\" -eq 1 ]"
cleanup_tmp

# Once the canonical signature has an umbrella, recurrence routing owns it:
# do not reopen a pre-promotion daily issue ahead of the umbrella comment.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
printf '%s\n' "$(jq -nc '{signature:"F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0",umbrella_issue:343,first_seen:"2026-07-01",occurrence_count:3,prior_issues:[701,702],notes:"seed"}')" > "$PMAUDIT_RECURRING_REGISTRY"
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":842,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_REOPEN_UMBRELLA="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_UMBRELLA=$?
assert "T23.registry hit comments umbrella without reopening daily" "[ $EXIT_REOPEN_UMBRELLA -eq 0 ] && ! grep -q '^gh issue reopen 842 ' \"\$PMAUDIT_GH_LOG\" && grep -q '^gh issue comment 343 ' \"\$PMAUDIT_GH_LOG\" && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\" && jq -e 'select(.issue == 343 and .action == \"umbrella_comment\" and .signature == \"F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# Green on the first independently observed clean day.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":824,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
export PMAUDIT_CLOSURE_LIST_STDERR=1
OUTPUT_GREEN="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_GREEN=$?
assert "T23.green.exit==0" "[ $EXIT_GREEN -eq 0 ]"
assert "T23.green parses success JSON despite list stderr noise" "grep -q 'simulated closure list stderr noise' \"\$TMPDIR/stderr.log\" && grep -q 'issue comment 824' \"\$PMAUDIT_GH_LOG\""
assert "T23.green posts day-1 comment" "grep -q 'issue comment 824' \"\$PMAUDIT_GH_LOG\""
assert "T23.green appends cycle-keyed closure_green" "jq -e 'select(.issue == 824 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_green\" and .date == \"2026-07-10\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
cleanup_tmp

# The second green day ends the watch; a later run makes no further comment.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":825,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
printf '%s\n' "$(jq -nc '{date:"2026-07-10",issue:825,closedAt:"2026-07-08T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_green"}')" > "$PMAUDIT_CLOSURE_WATCH_LEDGER"
OUTPUT_DAY2="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_DAY2=$?
COMMENTS_AFTER_DAY2="$(grep -c 'issue comment 825' "$PMAUDIT_GH_LOG")"
OUTPUT_DAY2_RERUN="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_DAY2_RERUN=$?
OUTPUT_DAY3="$(bash "$PIPELINE" 2026-07-14 2>"$TMPDIR/stderr.log")"
EXIT_DAY3=$?
assert "T23.green-day2 posts one combined completion comment" "[ $EXIT_DAY2 -eq 0 ] && [ \"\$COMMENTS_AFTER_DAY2\" -eq 1 ] && grep -q 'day 2 since close' \"\$PMAUDIT_GH_LOG\" && grep -q '2 green trading days — watch ended' \"\$PMAUDIT_GH_LOG\""
assert "T23.green-day2 appends both cycle-keyed completion rows" "[ \"\$(jq -s '[.[] | select(.issue == 825 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_green\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 2 ] && [ \"\$(jq -s '[.[] | select(.issue == 825 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_final\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 1 ]"
assert "T23.green-day2 rerun appends neither green nor final" "[ $EXIT_DAY2_RERUN -eq 0 ] && [ \"\$(grep -c 'issue comment 825' \"\$PMAUDIT_GH_LOG\")\" -eq \"\$COMMENTS_AFTER_DAY2\" ] && [ \"\$(jq -s '[.[] | select(.issue == 825 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_green\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 2 ] && [ \"\$(jq -s '[.[] | select(.issue == 825 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_final\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 1 ]"
assert "T23.green-day3 skips finalized watch" "[ $EXIT_DAY3 -eq 0 ] && [ \"\$(grep -c 'issue comment 825' \"\$PMAUDIT_GH_LOG\")\" -eq \"\$COMMENTS_AFTER_DAY2\" ]"
cleanup_tmp

# Same-date reruns cannot append another green row or finalize the watch.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":831,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_SAME_DAY_1="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_SAME_DAY_1=$?
OUTPUT_SAME_DAY_2="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_SAME_DAY_2=$?
assert "T23.same-day green is idempotent" "[ $EXIT_SAME_DAY_1 -eq 0 ] && [ $EXIT_SAME_DAY_2 -eq 0 ] && [ \"\$(grep -c 'issue comment 831' \"\$PMAUDIT_GH_LOG\")\" -eq 1 ] && [ \"\$(jq -s '[.[] | select(.issue == 831 and .action == \"closure_green\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 1 ] && ! jq -e 'select(.issue == 831 and .action == \"closure_final\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
cleanup_tmp

# Weekend audit dates must bypass the closure sweep before it can list, comment,
# or reopen any issue.
for weekend_day in 2026-07-11 2026-07-12; do
  setup_tmp
  write_mock_audit SAMPLE_PASS_OUTPUT
  write_mock_db 0 0
  write_mock_gh_recurrence
  write_mock_telegram
  write_mock_log
  export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":832,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
  OUTPUT_WEEKEND="$(bash "$PIPELINE" "$weekend_day" 2>"$TMPDIR/stderr.log")"
  EXIT_WEEKEND=$?
  assert "T23.weekend $weekend_day skips all closure gh actions" "[ $EXIT_WEEKEND -eq 0 ] && ! [ -s \"\$PMAUDIT_GH_LOG\" ] && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
  cleanup_tmp
done

# A weekday with no active strategy and no live trade is not evidence for
# either fidelity or recurrence. It must fail closed before any closure-list
# query or mutation.
setup_tmp
write_mock_audit SAMPLE_ZERO_ACTIVITY_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":843,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_ZERO_ACTIVITY="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_ZERO_ACTIVITY=$?
assert "T23.zero-data weekday fails closed before any closure action" "[ $EXIT_ZERO_ACTIVITY -eq 0 ] && ! [ -s \"\$PMAUDIT_GH_LOG\" ] && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
cleanup_tmp

# A close that happened at (or after) an audit's start cannot be attributed to
# that audit. The time guard suppresses both recurrence reopening and clean
# green-watch mutation; an audit started later can perform each action.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":844,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-13T14:25:00Z","labels":[{"name":"execution-fidelity"}]}]'
export PMAUDIT_STARTED_AT='2026-07-13T14:25:00Z'
OUTPUT_START_EQUAL_REOPEN="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_START_EQUAL_REOPEN=$?
CREATES_BEFORE_LATER_START="$(grep -c '^gh issue create' "$PMAUDIT_GH_LOG")"
assert "T23.closedAt=audit-start skips recurrence reopen and closure mutation" "[ $EXIT_START_EQUAL_REOPEN -eq 0 ] && ! grep -q '^gh issue reopen 844 ' \"\$PMAUDIT_GH_LOG\" && ! grep -q '^gh issue comment 844 ' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
export PMAUDIT_STARTED_AT='2026-07-13T14:25:01Z'
OUTPUT_START_LATER_REOPEN="$(bash "$PIPELINE" 2026-07-13 2>>"$TMPDIR/stderr.log")"
EXIT_START_LATER_REOPEN=$?
assert "T23.later audit start permits recurrence reopen without another fresh file" "[ $EXIT_START_LATER_REOPEN -eq 0 ] && grep -q '^gh issue reopen 844 ' \"\$PMAUDIT_GH_LOG\" && [ \"\$(grep -c '^gh issue create' \"\$PMAUDIT_GH_LOG\")\" -eq \"\$CREATES_BEFORE_LATER_START\" ]"
cleanup_tmp

setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":845,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-13T14:25:00Z","labels":[{"name":"execution-fidelity"}]}]'
export PMAUDIT_STARTED_AT='2026-07-13T14:25:00Z'
OUTPUT_START_EQUAL_GREEN="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_START_EQUAL_GREEN=$?
assert "T23.closedAt=audit-start skips green comment and watch row" "[ $EXIT_START_EQUAL_GREEN -eq 0 ] && ! grep -q '^gh issue comment 845 ' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
export PMAUDIT_STARTED_AT='2026-07-13T14:25:01Z'
OUTPUT_START_LATER_GREEN="$(bash "$PIPELINE" 2026-07-13 2>>"$TMPDIR/stderr.log")"
EXIT_START_LATER_GREEN=$?
assert "T23.later audit start permits green comment and watch row" "[ $EXIT_START_LATER_GREEN -eq 0 ] && grep -q '^gh issue comment 845 ' \"\$PMAUDIT_GH_LOG\" && jq -e 'select(.issue == 845 and .action == \"closure_green\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
cleanup_tmp

# Preserve the literal #824 outage history: Sunday cannot reopen the closed
# degraded issue, while the next trading audit can reopen it from the skipped
# CSV marker and suppress a second fresh issue filing.
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":824,"title":"[Audit Degraded 2026-07-01] NT CSV cross-reference skipped","closedAt":"2026-07-03T18:00:00Z","labels":[{"name":"audit-degraded"}]}]'
OUTPUT_824_SUNDAY="$(bash "$PIPELINE" 2026-07-05 2>"$TMPDIR/stderr.log")"
EXIT_824_SUNDAY=$?
FRESH_824_BEFORE_MONDAY="$(grep -c '^gh issue create' "$PMAUDIT_GH_LOG")"
assert "T23.#824 Sunday 2026-07-05 has no closure action" "[ $EXIT_824_SUNDAY -eq 0 ] && ! grep -qE '^gh issue (reopen|comment) 824 ' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
OUTPUT_824_MONDAY="$(bash "$PIPELINE" 2026-07-06 2>>"$TMPDIR/stderr.log")"
EXIT_824_MONDAY=$?
assert "T23.#824 Monday CSV-skipped audit reopens and does not fresh-file" "[ $EXIT_824_MONDAY -eq 0 ] && grep -q '^gh issue reopen 824 ' \"\$PMAUDIT_GH_LOG\" && jq -e 'select(.issue == 824 and .date == \"2026-07-06\" and .action == \"reopen\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null && [ \"\$(grep -c '^gh issue create' \"\$PMAUDIT_GH_LOG\")\" -eq \"\$FRESH_824_BEFORE_MONDAY\" ]"
cleanup_tmp

# A quiet weekday is still a real audit run. Parsed pipeline output proves the
# current run; the Audit.md scheduler check owns exact audit-run validation.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":836,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
printf '%s\n' "$(jq -nc '{date:"2026-07-10",issue:836,closedAt:"2026-07-08T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_green"}')" > "$PMAUDIT_CLOSURE_WATCH_LEDGER"
export PMAUDIT_GH_COMMENT_FAIL=1
OUTPUT_DAY2_COMMENT_FAIL="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_DAY2_COMMENT_FAIL=$?
assert "T23.day2 comment failure appends neither completion row and alarms" "[ $EXIT_DAY2_COMMENT_FAIL -eq 0 ] && grep -q 'CLOSURE-SWEEP-ALARM' \"\$PMAUDIT_TG_LOG\" && [ \"\$(jq -s '[.[] | select(.issue == 836 and .action == \"closure_green\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 1 ] && ! jq -e 'select(.issue == 836 and .action == \"closure_final\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
unset PMAUDIT_GH_COMMENT_FAIL
OUTPUT_DAY2_RETRY="$(bash "$PIPELINE" 2026-07-13 2>>"$TMPDIR/stderr.log")"
EXIT_DAY2_RETRY=$?
assert "T23.day2 comment failure retries as one combined completion" "[ $EXIT_DAY2_RETRY -eq 0 ] && [ \"\$(grep -c '^gh issue comment 836' \"\$PMAUDIT_GH_LOG\")\" -eq 2 ] && [ \"\$(jq -s '[.[] | select(.issue == 836 and .action == \"closure_green\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 2 ] && [ \"\$(jq -s '[.[] | select(.issue == 836 and .action == \"closure_final\")] | length' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\")\" -eq 1 ] && grep -q 'day 2 since close' \"\$PMAUDIT_GH_LOG\" && grep -q '2 green trading days — watch ended' \"\$PMAUDIT_GH_LOG\""
cleanup_tmp

# Rows from an older close of the same issue cannot finalize or count toward a
# later closedAt cycle.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":833,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
printf '%s\n' \
  "$(jq -nc '{date:"2026-07-02",issue:833,closedAt:"2026-07-01T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_green"}')" \
  "$(jq -nc '{date:"2026-07-03",issue:833,closedAt:"2026-07-01T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_final"}')" \
  > "$PMAUDIT_CLOSURE_WATCH_LEDGER"
OUTPUT_PRIOR_CYCLE="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_PRIOR_CYCLE=$?
assert "T23.prior-cycle rows do not contaminate reclosed issue" "[ $EXIT_PRIOR_CYCLE -eq 0 ] && [ \"\$(grep -c 'issue comment 833' \"\$PMAUDIT_GH_LOG\")\" -eq 1 ] && jq -e 'select(.issue == 833 and .closedAt == \"2026-07-08T18:00:00Z\" and .date == \"2026-07-10\" and .action == \"closure_green\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null && ! jq -e 'select(.issue == 833 and .closedAt == \"2026-07-08T18:00:00Z\" and .action == \"closure_final\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
cleanup_tmp

# A closed degraded issue recurs: reopen plus its evidence comment is one gh
# command, and its canonical recurrence signature is recorded in the existing
# occurrence ledger (not the green/final closure-watch ledger).
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":824,"title":"[Audit Degraded 2026-07-01] NT CSV cross-reference skipped","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"audit-degraded"}]}]'
OUTPUT_REOPEN="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN=$?
assert "T23.reopen combines reopen and comment #824" "[ $EXIT_REOPEN -eq 0 ] && grep -q '^gh issue reopen 824 --repo jdrolls/ralph-trades-v3 --comment ' \"\$PMAUDIT_GH_LOG\" && ! grep -q '^gh issue comment 824' \"\$PMAUDIT_GH_LOG\""
assert "T23.reopen records degraded canonical signature in occurrence ledger" "jq -e 'select(.issue == 824 and .action == \"reopen\" and .signature == \"AUDIT_DEGRADED NT_CSV\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null && ! grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
assert "T23.reopen leaves closure watch for green/final only" "! jq -e 'select(.action == \"reopen\")' \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" >/dev/null"
cleanup_tmp

# A finalized watch still reopens when its signature recurs during the same
# seven-day closed window; final status only suppresses further green checks.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":834,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
printf '%s\n' \
  "$(jq -nc '{date:"2026-07-09",issue:834,closedAt:"2026-07-08T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_green"}')" \
  "$(jq -nc '{date:"2026-07-10",issue:834,closedAt:"2026-07-08T18:00:00Z",signature:"PM|F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0",action:"closure_final"}')" \
  > "$PMAUDIT_CLOSURE_WATCH_LEDGER"
OUTPUT_REOPEN_AFTER_FINAL="$(bash "$PIPELINE" 2026-07-13 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_AFTER_FINAL=$?
assert "T23.recurrence reopens after prior final" "[ $EXIT_REOPEN_AFTER_FINAL -eq 0 ] && grep -q '^gh issue reopen 834 --repo jdrolls/ralph-trades-v3 --comment ' \"\$PMAUDIT_GH_LOG\" && jq -e 'select(.issue == 834 and .action == \"reopen\" and .date == \"2026-07-13\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# Cat-F reopen evidence uses the richer canonical occurrence signature, which
# includes finding kind, strategy id, strategy type, and instrument.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":829,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_REOPEN_CAT_F="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_CAT_F=$?
assert "T23.cat-f reopen records full canonical occurrence signature" "[ $EXIT_REOPEN_CAT_F -eq 0 ] && jq -e 'select(.issue == 829 and .action == \"reopen\" and .signature == \"F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# Reopen rows are recurrence evidence: the ledger reader must count one with
# an earlier fresh occurrence toward promotion on the next distinct date.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
REOPEN_SIGNATURE='F_BUG_EXTRA_TRADES Strategy 85 trend_mtf ES.v.0'
printf '%s\n' \
  "$(jq -nc --arg s "$REOPEN_SIGNATURE" '{date:"2026-07-09",signature:$s,action:"fresh",issue:830}')" \
  "$(jq -nc --arg s "$REOPEN_SIGNATURE" '{date:"2026-07-10",signature:$s,action:"reopen",issue:829}')" \
  > "$PMAUDIT_OCCURRENCE_LEDGER"
OUTPUT_REOPEN_EVIDENCE="$(bash "$PIPELINE" 2026-07-11 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_EVIDENCE=$?
assert "T23.reopen ledger row is counted as recurrence evidence" "[ $EXIT_REOPEN_EVIDENCE -eq 0 ] && jq -e 'select(.date == \"2026-07-11\" and .action == \"umbrella_comment\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# A failed DB layer is a no-data day for a closed fidelity finding, never a
# false green verification.
setup_tmp
write_mock_audit SAMPLE_PASS_OUTPUT
cat > "$TMPDIR/mock_db_fail.sh" <<'EOF'
#!/usr/bin/env bash
exit 1
EOF
chmod +x "$TMPDIR/mock_db_fail.sh"
export PMAUDIT_DB_CMD="bash $TMPDIR/mock_db_fail.sh"
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_FIDELITY_JSON='[{"number":826,"title":"[Post-Market 2026-07-01] F_BUG_EXTRA_TRADES: Strategy 85 ES.v.0","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"execution-fidelity"}]}]'
OUTPUT_LAYER_SKIP="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_LAYER_SKIP=$?
assert "T23.layer-skipped does not green without DB layer" "[ $EXIT_LAYER_SKIP -eq 0 ] && ! grep -q 'issue comment 826' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
cleanup_tmp
unset PMAUDIT_DB_CMD

# CSV-skipped audits are not green evidence for a closed audit-degraded
# finding. A matching recurrence may reopen it, but must not write a green
# closure comment or closure-watch row.
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":835,"title":"[Audit Degraded 2026-07-01] NT CSV cross-reference skipped","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"audit-degraded"}]}]'
OUTPUT_DEGRADED_LAYER_SKIP="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_DEGRADED_LAYER_SKIP=$?
assert "T23.csv-skipped audit-degraded recurrence never posts green closure comment" "[ $EXIT_DEGRADED_LAYER_SKIP -eq 0 ] && grep -q '^gh issue reopen 835 ' \"\$PMAUDIT_GH_LOG\" && ! grep -q '^gh issue comment 835 ' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
cleanup_tmp

# Live-bar degradation has its own closure identity/layer. A matching closed
# issue must reopen with the canonical LIVE_BARS recurrence signature, never
# be treated as an NT-CSV green day.
setup_tmp
SAMPLE_LIVE_DEGRADED_ACTIVITY_OUTPUT="${SAMPLE_1661_COMBINED_PARTIAL_OUTPUT/Strategies with trades: 0/Strategies with trades: 1}"
SAMPLE_LIVE_DEGRADED_ACTIVITY_OUTPUT="${SAMPLE_LIVE_DEGRADED_ACTIVITY_OUTPUT/Total live trades: 0/Total live trades: 1}"
write_mock_audit SAMPLE_LIVE_DEGRADED_ACTIVITY_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":836,"title":"[Audit Degraded 2026-09-01] exact live-bar provenance unavailable","closedAt":"2026-09-08T18:00:00Z","labels":[{"name":"audit-degraded"}]}]'
OUTPUT_LIVE_DEGRADED_REOPEN="$(bash "$PIPELINE" 2026-09-10 2>"$TMPDIR/stderr.log")"
EXIT_LIVE_DEGRADED_REOPEN=$?
assert "T23.live-bar audit-degraded recurrence reopens" \
  "[ $EXIT_LIVE_DEGRADED_REOPEN -eq 0 ] && grep -q '^gh issue reopen 836 ' \"\$PMAUDIT_GH_LOG\""
assert "T23.live-bar reopen records canonical signature" \
  "jq -e 'select(.issue == 836 and .action == \"reopen\" and .signature == \"AUDIT_DEGRADED LIVE_BARS\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T23.live-bar recurrence is not greened" \
  "! grep -q '^gh issue comment 836 ' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
cleanup_tmp

# Closed-list failure is fail-closed for sweep actions, but ordinary fresh
# filing continues so an active recurrence is never lost.
setup_tmp
write_mock_audit SAMPLE_FAIL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_LIST_FAIL=1
OUTPUT_CLOSED_FAIL="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_CLOSED_FAIL=$?
assert "T23.fail-closed alarms without sweep mutation" "[ $EXIT_CLOSED_FAIL -eq 0 ] && grep -q 'CLOSURE-SWEEP-FAIL' \"\$PMAUDIT_TG_LOG\" && ! grep -qE 'issue (reopen|comment)' \"\$PMAUDIT_GH_LOG\""
assert "T23.fail-closed still files fresh recurrence" "grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
cleanup_tmp

# A reopen failure raises an alarm and deliberately leaves fresh filing on.
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":827,"title":"[Audit Degraded 2026-07-01] NT CSV cross-reference skipped","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"audit-degraded"}]}]'
export PMAUDIT_CLOSURE_REOPEN_FAIL=1
OUTPUT_REOPEN_FAIL="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_REOPEN_FAIL=$?
assert "T23.reopen-fail alarms and files fresh" "[ $EXIT_REOPEN_FAIL -eq 0 ] && grep -q 'CLOSURE-SWEEP-ALARM' \"\$PMAUDIT_TG_LOG\" && grep -q 'issue create' \"\$PMAUDIT_GH_LOG\""
assert "T23.reopen-fail writes no occurrence reopen ledger row" "! jq -e 'select(.action == \"reopen\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
cleanup_tmp

# Umbrellas are aggregation records and must never be reopened or greened.
setup_tmp
write_mock_audit SAMPLE_PARTIAL_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_CLOSURE_DEGRADED_JSON='[{"number":828,"title":"[Audit Degraded 2026-07-01] NT CSV cross-reference skipped","closedAt":"2026-07-08T18:00:00Z","labels":[{"name":"audit-degraded"},{"name":"umbrella"}]}]'
OUTPUT_UMBRELLA="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_UMBRELLA=$?
assert "T23.umbrella-excluded has no closure action" "[ $EXIT_UMBRELLA -eq 0 ] && ! grep -qE 'issue (reopen|comment) 828' \"\$PMAUDIT_GH_LOG\" && ! [ -s \"\$PMAUDIT_CLOSURE_WATCH_LEDGER\" ]"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 24: Category I FILES case — real 2026-07-10 fixture
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 24: Category I FILES case (real 2026-07-10 fixture) ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_FILES_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
OUTPUT_24="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_24=$?
assert "T24.files.exit==0" "[ $EXIT_24 -eq 0 ]"
assert "T24.files.one Category I create" "[ \$(grep -c '^gh issue create ' \"\$PMAUDIT_GH_LOG\") -eq 1 ]"
assert "T24.files.exact title" "grep -Fq -- '--title [Category I 2026-07-10] 2 strategies suppression divergence (227, 278)' \"\$PMAUDIT_GH_LOG\""
assert "T24.files.body sid 227 disposition" "grep -Fq -- '- [ ] sid 227: root-caused | demoted-explainable | deferred → #issue' \"\$PMAUDIT_GH_BODY_LOG\""
assert "T24.files.body sid 278 disposition" "grep -Fq -- '- [ ] sid 278: root-caused | demoted-explainable | deferred → #issue' \"\$PMAUDIT_GH_BODY_LOG\""
assert "T24.files.ledger fresh qualifying sids" "[ \$(/usr/bin/jq -s '[.[] | select(.action == \"fresh\" and (.signature == \"CATEGORY_I Strategy 227\" or .signature == \"CATEGORY_I Strategy 278\"))] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\") -eq 2 ]"
assert "T24.files.summary issue" "printf '%s\n' \"\$OUTPUT_24\" | grep -q '^category_i_filed=#901$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 25: Category I NO-FILE case — no sid qualifies
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 25: Category I NO-FILE case (no sid qualifies) ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_NO_FILE_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
OUTPUT_25="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_25=$?
assert "T25.no-file.exit==0" "[ $EXIT_25 -eq 0 ]"
assert "T25.no-file.no Category I create" "! grep -Fq 'gh issue create --repo jdrolls/ralph-trades-v3 --title [Category I' \"\$PMAUDIT_GH_LOG\""
assert "T25.no-file.summary none" "printf '%s\n' \"\$OUTPUT_25\" | grep -q '^category_i_filed=none$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 26: Category I EMPTY case — explicit no-findings line
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 26: Category I EMPTY case (explicit no-findings line) ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_EMPTY_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
OUTPUT_26="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_26=$?
assert "T26.empty.exit==0" "[ $EXIT_26 -eq 0 ]"
assert "T26.empty.no Category I create" "! grep -Fq 'gh issue create --repo jdrolls/ralph-trades-v3 --title [Category I' \"\$PMAUDIT_GH_LOG\""
assert "T26.empty.summary none" "printf '%s\n' \"\$OUTPUT_26\" | grep -q '^category_i_filed=none$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 27: Category I DEDUP case — exact same-day tracker exists
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 27: Category I DEDUP case (exact same-day tracker exists) ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_FILES_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_GH_LIST_JSON='[{"number":9821,"title":"[Category I 2026-07-10] 2 strategies suppression divergence (227, 278)"}]'
OUTPUT_27="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_27=$?
assert "T27.dedup.exit==0" "[ $EXIT_27 -eq 0 ]"
assert "T27.dedup.no duplicate create" "! grep -Fq 'gh issue create --repo jdrolls/ralph-trades-v3 --title [Category I 2026-07-10]' \"\$PMAUDIT_GH_LOG\""
assert "T27.dedup.ledger actions" "[ \$(/usr/bin/jq -s '[.[] | select(.action == \"dedup_skip\" and .issue == 9821 and (.signature == \"CATEGORY_I Strategy 227\" or .signature == \"CATEGORY_I Strategy 278\"))] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\") -eq 2 ] && ! /usr/bin/jq -e 'select(.action == \"fresh\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T27.dedup.summary issue" "printf '%s\n' \"\$OUTPUT_27\" | grep -q '^category_i_filed=#9821$'"
assert "T27.dedup.issues includes existing" "printf '%s\n' \"\$OUTPUT_27\" | grep -q '^issues=#9821$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 28: Category I qualifying findings remain loud after an earlier gh failure
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 28: Category I GH_FAILED skip is loud, not silent ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_GH_FAILED_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_GH_LIST_FAIL=1
OUTPUT_28="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_28=$?
assert "T28.gh-failed.exit==0" "[ $EXIT_28 -eq 0 ]"
assert "T28.gh-failed.no Category I create" "! grep -Fq 'gh issue create --repo jdrolls/ralph-trades-v3 --title [Category I' \"\$PMAUDIT_GH_LOG\""
assert "T28.gh-failed.summary skipped" "printf '%s\n' \"\$OUTPUT_28\" | grep -q '^category_i_filed=skipped_gh_failed$'"
assert "T28.gh-failed.CRITICAL log" "grep -q 'CRITICAL.*NOT filed because an earlier gh call failed' \"\$TMPDIR/stderr.log\""
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Test 29: Closed same-day tracker with different sid composition dedups
# ────────────────────────────────────────────────────────────────────────
echo
echo "=== TEST 29: Category I closed different-composition tracker dedups ==="
setup_tmp
write_mock_audit SAMPLE_CATEGORY_I_FILES_OUTPUT
write_mock_db 0 0
write_mock_gh_recurrence
write_mock_telegram
write_mock_log
export PMAUDIT_GH_LIST_JSON='[{"number":9911,"title":"[Category I 2026-07-10] 3 strategies suppression divergence (100, 200, 300)"}]'
OUTPUT_29="$(bash "$PIPELINE" 2026-07-10 2>"$TMPDIR/stderr.log")"
EXIT_29=$?
assert "T29.prefix-dedup.exit==0" "[ $EXIT_29 -eq 0 ]"
assert "T29.prefix-dedup.queries all states" "grep -Fq -- '--search Category I 2026-07-10 --state all' \"\$PMAUDIT_GH_LOG\""
assert "T29.prefix-dedup.no Category I create" "! grep -Fq 'gh issue create --repo jdrolls/ralph-trades-v3 --title [Category I 2026-07-10]' \"\$PMAUDIT_GH_LOG\""
assert "T29.prefix-dedup.ledger today's sids" "[ \$(/usr/bin/jq -s '[.[] | select(.action == \"dedup_skip\" and .issue == 9911 and (.signature == \"CATEGORY_I Strategy 227\" or .signature == \"CATEGORY_I Strategy 278\"))] | length' \"\$PMAUDIT_OCCURRENCE_LEDGER\") -eq 2 ] && ! /usr/bin/jq -e 'select(.action == \"fresh\")' \"\$PMAUDIT_OCCURRENCE_LEDGER\" >/dev/null"
assert "T29.prefix-dedup.summary issue" "printf '%s\n' \"\$OUTPUT_29\" | grep -q '^category_i_filed=#9911$'"
assert "T29.prefix-dedup.issues includes existing" "printf '%s\n' \"\$OUTPUT_29\" | grep -q '^issues=#9911$'"
cleanup_tmp

# ────────────────────────────────────────────────────────────────────────
# Summary
# ────────────────────────────────────────────────────────────────────────
echo
echo "============================================================"
echo "post_market_audit_pipeline.sh test summary"
echo "  PASS: $PASS"
echo "  FAIL: $FAIL"
echo "============================================================"

if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
