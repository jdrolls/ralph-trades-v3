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
  export PMAUDIT_LOG_LOG="$TMPDIR/jsonl.log"
  : > "$PMAUDIT_TG_LOG"
  : > "$PMAUDIT_GH_LOG"
  : > "$PMAUDIT_LOG_LOG"
}

cleanup_tmp() {
  rm -rf "$TMPDIR"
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
# Test 4b: real-dora DB integration (manual gate, RUN_LIVE_DB_TEST=1)
# ────────────────────────────────────────────────────────────────────────
# Skipped by default. Exercises the actual production-style invocation
# (no mock — uses the default `ssh dora PGPASSWORD=ralph psql ...` path).
# The mock-based TEST 4 above covers the eval-quoting regression (#305);
# this test covers the rest of the contract: the default invocation
# actually reaches dora and returns a parseable `orphan|phantom` line.
#
# Run manually:
#   RUN_LIVE_DB_TEST=1 bash scripts/__tests__/test_post_market_audit_pipeline.sh
#
# Requirements:
#   - `ssh dora` works without password (key auth)
#   - dora's postgres is reachable at localhost with ralph/ralph
if [[ "${RUN_LIVE_DB_TEST:-0}" == "1" ]]; then
  echo
  echo "=== TEST 4b: real-dora DB integration (gated by RUN_LIVE_DB_TEST=1) ==="

  # Precondition: ssh dora reachable. If not, SKIP loudly — never silent-pass.
  if ! ssh -o BatchMode=yes -o ConnectTimeout=5 dora 'true' 2>/dev/null; then
    echo "  SKIP  T4b: ssh dora unreachable — skipping to avoid silent pass"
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
  echo "=== TEST 4b: real-dora DB integration (SKIPPED — set RUN_LIVE_DB_TEST=1 to run) ==="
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
echo "ssh: connect to host dora: Connection refused" >&2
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
