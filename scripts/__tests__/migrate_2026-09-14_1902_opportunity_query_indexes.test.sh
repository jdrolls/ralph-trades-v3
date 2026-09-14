#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
MIGRATION="$ROOT/scripts/migrate_2026-09-14_1902_opportunity_query_indexes.sql"

test -f "$MIGRATION"
grep -q "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_winners_opportunity_cohort" "$MIGRATION"
grep -q "best_session, winner_mode, created_at, id" "$MIGRATION"
grep -q "candidate_winner_ids jsonb_path_ops" "$MIGRATION"
grep -q "contributing_winner_ids jsonb_path_ops" "$MIGRATION"
grep -q "idx_economic_evaluations_opportunity_identity" "$MIGRATION"
grep -q "idx.indisvalid" "$MIGRATION"
grep -q "idx.indisready" "$MIGRATION"

if grep -Eq '^BEGIN([[:space:]]*;|[[:space:]]*$)' "$MIGRATION"; then
  echo "CONCURRENTLY migration must not be wrapped in a transaction" >&2
  exit 1
fi

if grep -Eiq '\b(UPDATE|DELETE|TRUNCATE|INSERT)[[:space:]]+(live_strategies|prop_farm_accounts)\b' "$MIGRATION"; then
  echo "migration must not mutate money-path assignment tables" >&2
  exit 1
fi

echo "PASS: #1902 opportunity indexes are concurrent and read-path only"
