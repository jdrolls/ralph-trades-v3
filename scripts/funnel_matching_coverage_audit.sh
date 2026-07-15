#!/bin/bash
# Read-only matching-coverage audit (#986).
#
# The report has two deliberately separate cohorts in one read-only query:
#
# * Primary blockers: enabled role=bench seats with execution_status='verifying'.
#   These are the current per-seat promotion blockers.
# * Ground-truth attribution: every bench row carrying execution_verify's
#   no-matched-nt-executions coverage-gap fail reason, regardless of enablement
#   or current execution status. This preserves the historical no-ground-truth
#   universe rather than pretending it is the current promotion cohort.
#
# One stable machine row is emitted for every primary seat, followed by stable
# aggregate ground-truth rows. Candidate NT fills are matched by account,
# instrument base symbol, and a +/- 24h closed-position window, so exporter and
# linker classifications remain heuristics rather than causal claims.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
PSQL_BIN="${RALPH_PSQL_BIN:-psql}"

PGHOST_VAL="127.0.0.1"; PGPORT_VAL="5432"; PGUSER_VAL="ralph"; PGPASS_VAL="ralph"; PGDB_VAL="ralph"
if [[ -f "$ENV_FILE" ]]; then
    PGHOST_VAL=$(grep '^POSTGRES_HOST=' "$ENV_FILE" | cut -d= -f2- || echo "$PGHOST_VAL")
    PGPORT_VAL=$(grep '^POSTGRES_PORT=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPORT_VAL")
    PGUSER_VAL=$(grep '^POSTGRES_USER=' "$ENV_FILE" | cut -d= -f2- || echo "$PGUSER_VAL")
    PGPASS_VAL=$(grep '^POSTGRES_PASSWORD=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPASS_VAL")
    PGDB_VAL=$(grep '^POSTGRES_DB=' "$ENV_FILE" | cut -d= -f2- || echo "$PGDB_VAL")
fi
PGHOST_VAL="${PGHOST_VAL:-127.0.0.1}"; PGPORT_VAL="${PGPORT_VAL:-5432}"; PGUSER_VAL="${PGUSER_VAL:-ralph}"
PGPASS_VAL="${PGPASS_VAL:-ralph}"; PGDB_VAL="${PGDB_VAL:-ralph}"

# The values mirror execution_verify's current gates.  They are report knobs,
# not schema/status literals, and make historical audits reproducible.
MIN_MATCHED="${RALPH_FUNNEL_AUDIT_MIN_MATCHED:-10}"
MIN_REGIMES="${RALPH_FUNNEL_AUDIT_MIN_REGIMES:-2}"
if ! [[ "$MIN_MATCHED" =~ ^[0-9]+$ && "$MIN_REGIMES" =~ ^[0-9]+$ ]]; then
    echo "funnel-matching-coverage-audit ERROR: audit thresholds must be non-negative integers" >&2
    exit 1
fi

read -r -d '' QUERY <<SQL || true
WITH bench_rows AS (
  SELECT ls.id, ls.sim_account_id, ls.winner_id, ls.execution_evidence_reset_at,
         ls.is_enabled, ls.execution_status,
         COALESCE(ls.matched_trades, 0) AS matched_trades,
         COALESCE(ls.t0_count, 0) AS t0_count,
         COALESCE(ls.t1_count, 0) AS t1_count,
         COALESCE(ls.regime_buckets_covered, 0) AS regimes,
         COALESCE(ls.fail_reason, '') AS fail_reason,
         COALESCE(sa.name, '') AS account_name,
         COALESCE(sa.broker_account_name, '') AS broker_account_name,
         regexp_replace(COALESCE(w.instrument_id, ''), '\.v\.0$', '', 'i') AS instrument_base,
         GREATEST(
           now() - interval '90 days',
           COALESCE(ls.execution_evidence_reset_at, '-infinity'::timestamp),
           COALESCE((SELECT max(ftb.enrolled_at) FROM forward_test_bench ftb
                     WHERE ftb.winner_id = ls.winner_id AND ftb.sim_account_id = ls.sim_account_id), '-infinity'::timestamp)
         ) AS effective_start
  FROM live_strategies ls
  LEFT JOIN winners w ON w.id = ls.winner_id
  LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  WHERE ls.role = 'bench'
), primary_seats AS (
  SELECT * FROM bench_rows
  WHERE is_enabled = TRUE AND execution_status = 'verifying'
), ground_truth_seats AS (
  SELECT * FROM bench_rows
  WHERE fail_reason ILIKE 'defer: no matched nt_executions ground-truth fills in window%'
), audit_seats AS (
  SELECT id FROM primary_seats
  UNION
  SELECT id FROM ground_truth_seats
), evidence AS (
  SELECT s.id,
    count(DISTINCT lp.id) FILTER (WHERE lp.closed_at >= s.effective_start)::bigint AS closed_current,
    count(DISTINCT lp.id) FILTER (WHERE lp.closed_at < s.effective_start)::bigint AS closed_historical,
    count(DISTINCT lp.id) FILTER (WHERE lp.closed_at >= s.effective_start AND EXISTS (
      SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id
        AND COALESCE(ne.classification, '') <> 'pre_session_test'
    ))::bigint AS linked_current,
    count(DISTINCT lp.id) FILTER (WHERE lp.closed_at < s.effective_start AND EXISTS (
      SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id
        AND COALESCE(ne.classification, '') <> 'pre_session_test'
    ))::bigint AS linked_historical,
    count(DISTINCT lp.id) FILTER (WHERE lp.closed_at >= s.effective_start AND EXISTS (
      SELECT 1 FROM nt_executions ne
       WHERE COALESCE(ne.classification, '') <> 'pre_session_test'
         AND lower(ne.account) IN (lower(s.account_name), lower(s.broker_account_name))
         AND regexp_replace(split_part(ne.instrument, ' ', 1), '\.v\.0$', '', 'i') = s.instrument_base
         AND ne.nt_time BETWEEN lp.opened_at - interval '24 hours' AND lp.closed_at + interval '24 hours'
    ))::bigint AS candidate_position_count
  FROM bench_rows s
  JOIN audit_seats a ON a.id = s.id
  LEFT JOIN live_positions lp ON lp.live_strategy_id = s.id AND lp.closed_at IS NOT NULL
  GROUP BY s.id
), primary_classified AS (
  SELECT s.*, COALESCE(e.closed_current, 0) AS closed_current,
         COALESCE(e.linked_current, 0) AS linked_current,
         COALESCE(e.linked_historical, 0) AS linked_historical,
         COALESCE(e.candidate_position_count, 0) AS candidate_position_count,
    CASE
      WHEN s.matched_trades < $MIN_MATCHED THEN 'matched_below_minimum'
      WHEN s.fail_reason ILIKE '%unmatched_live rate%' OR s.fail_reason ILIKE '%replay%sig%rate%' THEN 'unmatched_live_over_50pct_or_replay_signal_rate_mismatch'
      WHEN s.fail_reason ILIKE '%coverage%' AND s.fail_reason ILIKE '%0.1%' THEN 'coverage_below_0_1'
      WHEN s.regimes < $MIN_REGIMES THEN 'regime_floor'
      ELSE 'other_or_unclassified'
    END AS blocker_class,
    CASE
      WHEN COALESCE(e.linked_current, 0) > 0 THEN 'ground_truth_present'
      WHEN COALESCE(e.closed_current, 0) = 0 AND COALESCE(e.linked_historical, 0) > 0 THEN 'window_expiry_or_reset_90d'
      WHEN COALESCE(e.closed_current, 0) = 0 THEN 'no_closed_live_signal'
      WHEN COALESCE(e.candidate_position_count, 0) = 0 THEN 'nt_export_miss_heuristic'
      ELSE 'linker_gap_heuristic'
    END AS ground_truth_class
  FROM primary_seats s LEFT JOIN evidence e ON e.id = s.id
), ground_truth_classified AS (
  SELECT s.id,
    CASE
      WHEN COALESCE(e.linked_current, 0) > 0 THEN 'ground_truth_recovered_after_defer'
      WHEN COALESCE(e.closed_current, 0) = 0 AND COALESCE(e.linked_historical, 0) > 0 THEN 'window_expiry_or_reset_90d'
      WHEN COALESCE(e.closed_current, 0) = 0 THEN 'no_closed_live_signal'
      WHEN COALESCE(e.candidate_position_count, 0) = 0 THEN 'nt_export_miss_heuristic'
      ELSE 'linker_gap_heuristic'
    END AS ground_truth_class
  FROM ground_truth_seats s LEFT JOIN evidence e ON e.id = s.id
), primary_totals AS (
  SELECT count(*)::bigint AS primary_blocker_count FROM primary_classified
), ground_truth_totals AS (
  SELECT count(*)::bigint AS ground_truth_count FROM ground_truth_classified
), ground_truth_class_catalog AS (
  SELECT 'no_closed_live_signal'::text AS ground_truth_class
  UNION ALL SELECT 'nt_export_miss_heuristic'
  UNION ALL SELECT 'linker_gap_heuristic'
  UNION ALL SELECT 'window_expiry_or_reset_90d'
  UNION ALL SELECT 'ground_truth_recovered_after_defer'
)
SELECT line FROM (
  SELECT 0 AS sort_key,
         'meta|' || p.primary_blocker_count || '|' || g.ground_truth_count AS line
  FROM primary_totals p CROSS JOIN ground_truth_totals g
  UNION ALL
  SELECT 1 AS sort_key,
         'seat|' || id || '|' || blocker_class || '|' || ground_truth_class || '|' ||
         matched_trades || '|' || t0_count || '|' || t1_count || '|' || regimes || '|' ||
         closed_current || '|' || linked_current || '|' || candidate_position_count || '|' ||
         replace(replace(fail_reason, E'\\n', ' '), '|', '/') AS line
  FROM primary_classified
  UNION ALL
  SELECT 2 AS sort_key,
         'ground_truth|' || c.ground_truth_class || '|' ||
         count(g.id)::bigint AS line
  FROM ground_truth_class_catalog c
  LEFT JOIN ground_truth_classified g ON g.ground_truth_class = c.ground_truth_class
  GROUP BY c.ground_truth_class
) emitted
ORDER BY sort_key, line
SQL

ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/funnel-coverage-audit-err.XXXXXX")"
ROWS=""
if ! ROWS=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -qAt -c "$QUERY" 2>"$ERR_FILE"); then
    echo "funnel-matching-coverage-audit ERROR: psql query failed: $(cat "$ERR_FILE" 2>/dev/null)" >&2
    rm -f "$ERR_FILE"
    exit 1
fi
rm -f "$ERR_FILE"

COUNT_FILE="$(mktemp "${TMPDIR:-/tmp}/funnel-coverage-counts.XXXXXX")"
trap 'rm -f "$COUNT_FILE"' EXIT
SEATS=0
META_SEEN=false
PRIMARY_BLOCKER_COUNT=""
GROUND_TRUTH_COUNT=""
GROUND_TRUTH_LINES=0
GROUND_TRUTH_TOTAL=0
while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    if [[ "$line" == meta\|* ]]; then
        if [[ "$META_SEEN" == "true" ]]; then
            echo "funnel-matching-coverage-audit ERROR: duplicate meta row" >&2
            exit 1
        fi
        IFS='|' read -r kind primary_count ground_count extra <<< "$line"
        if [[ "$kind" != "meta" || -n "${extra:-}" || ! "$primary_count" =~ ^[0-9]+$ || ! "$ground_count" =~ ^[0-9]+$ ]]; then
            echo "funnel-matching-coverage-audit ERROR: unexpected audit meta row: '$line'" >&2
            exit 1
        fi
        PRIMARY_BLOCKER_COUNT="$primary_count"
        GROUND_TRUTH_COUNT="$ground_count"
        META_SEEN=true
        continue
    fi
    if [[ "$line" == ground_truth\|* ]]; then
        IFS='|' read -r kind ground_class ground_count extra <<< "$line"
        if [[ "$kind" != "ground_truth" || -n "${extra:-}" || -z "$ground_class" || ! "$ground_count" =~ ^[0-9]+$ ]]; then
            echo "funnel-matching-coverage-audit ERROR: unexpected ground-truth aggregate row: '$line'" >&2
            exit 1
        fi
        printf 'coverage_audit|ground_truth_class_count|class=%s|count=%s\n' "$ground_class" "$ground_count"
        GROUND_TRUTH_LINES=$((GROUND_TRUTH_LINES + 1))
        GROUND_TRUTH_TOTAL=$((GROUND_TRUTH_TOTAL + ground_count))
        continue
    fi
    IFS='|' read -r kind id blocker ground matched t0 t1 regimes closed linked candidates reason extra <<< "$line"
    if [[ "$kind" != "seat" || -n "${extra:-}" || ! "$id" =~ ^[0-9]+$ || ! "$matched" =~ ^[0-9]+$ || ! "$t0" =~ ^[0-9]+$ || ! "$t1" =~ ^[0-9]+$ || ! "$regimes" =~ ^[0-9]+$ || ! "$closed" =~ ^[0-9]+$ || ! "$linked" =~ ^[0-9]+$ || ! "$candidates" =~ ^[0-9]+$ || -z "$blocker" || -z "$ground" ]]; then
        echo "funnel-matching-coverage-audit ERROR: unexpected psql row: '$line'" >&2
        exit 1
    fi
    printf 'coverage_audit|seat|id=%s|blocker_class=%s|ground_truth_class=%s|matched_trades=%s|t0=%s|t1=%s|regimes=%s|closed_current=%s|linked_current=%s|candidate_positions=%s|reason=%s\n' \
        "$id" "$blocker" "$ground" "$matched" "$t0" "$t1" "$regimes" "$closed" "$linked" "$candidates" "$reason"
    printf 'B|%s\n' "$blocker" >> "$COUNT_FILE"
    SEATS=$((SEATS + 1))
done <<< "$ROWS"

if [[ "$META_SEEN" != "true" ]]; then
    echo "funnel-matching-coverage-audit ERROR: psql returned no audit meta row — report impaired, refusing empty green output" >&2
    exit 1
fi

if [[ "$SEATS" != "$PRIMARY_BLOCKER_COUNT" || "$GROUND_TRUTH_LINES" != "5" || "$GROUND_TRUTH_TOTAL" != "$GROUND_TRUTH_COUNT" ]]; then
    echo "funnel-matching-coverage-audit ERROR: aggregate mismatch (primary rows=$SEATS meta=$PRIMARY_BLOCKER_COUNT; ground rows=$GROUND_TRUTH_LINES total=$GROUND_TRUTH_TOTAL meta=$GROUND_TRUTH_COUNT)" >&2
    exit 1
fi

printf 'coverage_audit|summary|primary_blocker_count=%s|ground_truth_count=%s|min_matched=%s|min_regimes=%s\n' \
    "$PRIMARY_BLOCKER_COUNT" "$GROUND_TRUTH_COUNT" "$MIN_MATCHED" "$MIN_REGIMES"
for blocker_class in matched_below_minimum unmatched_live_over_50pct_or_replay_signal_rate_mismatch coverage_below_0_1 regime_floor; do
    blocker_count=$(awk -F'|' -v class="$blocker_class" '$1 == "B" && $2 == class { count++ } END { print count + 0 }' "$COUNT_FILE")
    printf 'coverage_audit|class_count|class=%s|count=%s\n' "$blocker_class" "$blocker_count"
done

echo "Coverage audit: $PRIMARY_BLOCKER_COUNT enabled verifying bench seat(s) in the primary blocker cohort; $GROUND_TRUTH_COUNT all-bench seat(s) in the no-matched-NT ground-truth attribution cohort."
echo "Ground-truth attribution is historical and independent of the primary cohort. nt_export_miss_heuristic and linker_gap_heuristic use account/instrument/+/-24h candidate matching and are not certain causality."
