#!/bin/bash
# End-to-end stub fixture for funnel_matching_coverage_audit.sh (#986).
# Frozen blocker shape adapted to the 2026-07-15 matched<10 operator threshold:
# 12 sample-count blockers, 3 unmatched-live, 1
# coverage, 2 regime = 18 current primary blockers. A separate fixture models
# the all-bench historical no-ground-truth universe, which must not be limited
# to the enabled verifying cohort.

set -uo pipefail

AUDIT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/funnel_matching_coverage_audit.sh"
WORK="$(mktemp -d)"; BIN="$WORK/bin"; mkdir -p "$BIN"
PASS=0; FAIL=0
pass() { echo "  ✅ $1"; PASS=$((PASS+1)); }
fail() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

cat > "$BIN/psql" <<'STUB'
#!/bin/bash
[ "${STUB_PSQL_RC:-0}" -eq 0 ] || { echo "stub psql failure" >&2; exit "$STUB_PSQL_RC"; }
printf '%s\n' "$STUB_PSQL_OUT"
STUB
chmod +x "$BIN/psql"

# kind|id|primary blocker|overlapping ground-truth attribution|matched|t0|t1|regimes|closed|linked|candidates|reason
FIXTURE='meta|18|0
seat|1|matched_below_minimum|no_closed_live_signal|0|0|0|2|0|0|0|need evidence
seat|2|matched_below_minimum|no_closed_live_signal|1|0|1|2|0|0|0|need evidence
seat|3|matched_below_minimum|no_closed_live_signal|2|0|2|2|0|0|0|need evidence
seat|4|matched_below_minimum|nt_export_miss_heuristic|3|0|3|2|3|0|0|need evidence
seat|5|matched_below_minimum|nt_export_miss_heuristic|4|0|4|2|3|0|0|need evidence
seat|6|matched_below_minimum|nt_export_miss_heuristic|5|0|5|2|3|0|0|need evidence
seat|7|matched_below_minimum|linker_gap_heuristic|6|0|6|2|3|0|3|need evidence
seat|8|matched_below_minimum|linker_gap_heuristic|7|0|7|2|3|0|3|need evidence
seat|9|matched_below_minimum|linker_gap_heuristic|8|0|8|2|3|0|3|need evidence
seat|10|matched_below_minimum|window_expiry_or_reset_90d|9|0|9|2|0|0|0|need evidence
seat|11|matched_below_minimum|window_expiry_or_reset_90d|9|0|9|2|0|0|0|need evidence
seat|12|matched_below_minimum|window_expiry_or_reset_90d|9|0|9|2|0|0|0|need evidence
seat|13|unmatched_live_over_50pct_or_replay_signal_rate_mismatch|ground_truth_present|25|0|10|2|3|3|3|defer unmatched live
seat|14|unmatched_live_over_50pct_or_replay_signal_rate_mismatch|ground_truth_present|25|0|10|2|3|3|3|defer unmatched live
seat|15|unmatched_live_over_50pct_or_replay_signal_rate_mismatch|ground_truth_present|25|0|10|2|3|3|3|defer unmatched live
seat|16|coverage_below_0_1|ground_truth_present|25|0|10|2|3|3|3|defer coverage 0.05
seat|17|regime_floor|ground_truth_present|25|0|10|1|3|3|3|need regimes
seat|18|regime_floor|ground_truth_present|25|0|10|1|3|3|3|need regimes
ground_truth|no_closed_live_signal|0
ground_truth|nt_export_miss_heuristic|0
ground_truth|linker_gap_heuristic|0
ground_truth|window_expiry_or_reset_90d|0
ground_truth|ground_truth_recovered_after_defer|0'

ENV="$WORK/env"; printf 'POSTGRES_DB=fixture\n' > "$ENV"
PATH="$BIN:$PATH" RALPH_PSQL_BIN="$BIN/psql" RALPH_ENV_FILE="$ENV" STUB_PSQL_OUT="$FIXTURE" \
  bash "$AUDIT" > "$WORK/out" 2> "$WORK/err"
RC=$?
[ "$RC" = 0 ] && pass "audit exits 0 for frozen fixture" || fail "audit exit $RC: $(cat "$WORK/err")"

assert_line() {
  local needle="$1" label="$2"
  grep -Fqx "$needle" "$WORK/out" && pass "$label" || fail "$label missing: $needle"
}
assert_line 'coverage_audit|summary|primary_blocker_count=18|ground_truth_count=0|min_matched=10|min_regimes=2' 'reports 18-seat historical primary-blocker shape'
assert_line 'coverage_audit|class_count|class=matched_below_minimum|count=12' 'counts 12 matched below configured minimum'
assert_line 'coverage_audit|class_count|class=unmatched_live_over_50pct_or_replay_signal_rate_mismatch|count=3' 'counts 3 unmatched-live/replay mismatch'
assert_line 'coverage_audit|class_count|class=coverage_below_0_1|count=1' 'counts 1 coverage blocker'
assert_line 'coverage_audit|class_count|class=regime_floor|count=2' 'counts 2 regime blockers'
assert_line 'coverage_audit|ground_truth_class_count|class=no_closed_live_signal|count=0' 'emits stable zero no-closed aggregate'
grep -Fq 'primary blocker cohort' "$WORK/out" && pass 'human summary distinguishes cohorts' || fail 'missing cohort summary'

# The 105 historical no-ground-truth rows are a different universe from the
# 18 current primary blockers. The fixture keeps primary seats empty and proves
# the total and each required attribution subtotal are emitted independently.
GROUND_FIXTURE='meta|0|105
ground_truth|no_closed_live_signal|20
ground_truth|nt_export_miss_heuristic|25
ground_truth|linker_gap_heuristic|30
ground_truth|window_expiry_or_reset_90d|30
ground_truth|ground_truth_recovered_after_defer|0'
PATH="$BIN:$PATH" RALPH_PSQL_BIN="$BIN/psql" RALPH_ENV_FILE="$ENV" STUB_PSQL_OUT="$GROUND_FIXTURE" \
  bash "$AUDIT" > "$WORK/ground-out" 2> "$WORK/ground-err"
RC=$?
[ "$RC" = 0 ] && pass 'ground-truth universe fixture exits 0' || fail "ground-truth fixture exit $RC: $(cat "$WORK/ground-err")"
assert_ground_line() {
  local needle="$1" label="$2"
  grep -Fqx "$needle" "$WORK/ground-out" && pass "$label" || fail "$label missing: $needle"
}
assert_ground_line 'coverage_audit|summary|primary_blocker_count=0|ground_truth_count=105|min_matched=10|min_regimes=2' 'reports separate 105-row ground-truth universe'
assert_ground_line 'coverage_audit|ground_truth_class_count|class=no_closed_live_signal|count=20' 'counts no closed live signal in ground-truth universe'
assert_ground_line 'coverage_audit|ground_truth_class_count|class=nt_export_miss_heuristic|count=25' 'counts NT export miss in ground-truth universe'
assert_ground_line 'coverage_audit|ground_truth_class_count|class=linker_gap_heuristic|count=30' 'counts linker gap in ground-truth universe'
assert_ground_line 'coverage_audit|ground_truth_class_count|class=window_expiry_or_reset_90d|count=30' 'counts 90d/reset expiry in ground-truth universe'

grep -Fq "WHERE is_enabled = TRUE AND execution_status = 'verifying'" "$AUDIT" \
  && ! grep -Fq "execution_status IN ('pending', 'verifying')" "$AUDIT" \
  && pass 'pending seats are excluded from the primary fixture contract' \
  || fail 'primary cohort does not prove pending exclusion'

PATH="$BIN:$PATH" RALPH_PSQL_BIN="$BIN/psql" RALPH_ENV_FILE="$ENV" STUB_PSQL_OUT='' \
  bash "$AUDIT" > "$WORK/empty-out" 2> "$WORK/empty-err"
RC=$?
[ "$RC" != 0 ] && grep -Fq 'report impaired' "$WORK/empty-err" && pass 'blank psql output fails loudly' || fail 'blank psql output was silently green'

rm -rf "$WORK"
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
