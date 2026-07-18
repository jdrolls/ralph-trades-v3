#!/usr/bin/env bash
# #1097 disposable migration contract. Never uses host/default PostgreSQL.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1097_evidence_bundle_$$"
DB="ft1097_evidence"
PW="ft1097_evidence"
RUNTIME_PW="ft1097_runtime"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --name "$CONTAINER" -p 127.0.0.1::5432 \
  -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
PORT="$(docker port "$CONTAINER" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[[ -n "$PORT" && "$PORT" != 5432 ]] || { echo 'FAIL: expected an ephemeral non-5432 host port' >&2; exit 1; }

admin() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
runtime() { docker exec -e PGPASSWORD="$RUNTIME_PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U ralph -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar() { admin -tAq -c "$1"; }

docker exec -e PGPASSWORD="$PW" "$CONTAINER" \
  psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE $DB" >/dev/null

# Mandatory DB-safety receipt before any fixture DDL/write. The server's
# in-container port is 5432, while the checked host publication is dynamic.
echo "fixture host port: $PORT"
admin -c 'SELECT current_database(), inet_server_port();'
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|5432" ]] || {
  echo 'FAIL: refusing writes outside disposable fixture database' >&2; exit 1;
}
admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_execution_fidelity_evidence_bundles.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_execution_fidelity_evidence_bundles.sql" >/dev/null
[[ "$(runtime -tAq -c "SELECT current_database() || '|' || current_user")" == "$DB|ralph" ]] || {
  echo 'FAIL: evidence runtime role identity mismatch' >&2; exit 1;
}

# Presence alone is not proof: insert a populated source-provenance receipt.
runtime >/dev/null <<'SQL'
INSERT INTO execution_fidelity_evidence_bundles (
  bundle_hash,bundle_schema_version,audit_date,audit_run_ids,archetype_key,
  execution_fingerprint,fingerprint_schema_version,category,confidence,evidence_gap_flags,
  live_strategy_id,winner_id,instrument_id,session_semantics,account_id,source_versions,bundle
) VALUES (
  'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'execution-fidelity-evidence/v1','2026-07-18','{"post_market_audit":"fixture-run"}',
  'ES|standard|type:trend_mtf|mid',
  'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  'execution-fingerprint/v1','F_BUG_EXTRA_TRADES','high','[]',85,'winner-85','ES.v.0',
  'start=09:30;end=16:00;days=1,2,3,4,5;timeframe=1m','7',
  '{"executor_git_sha":"deadbeefcafebabe","module_blob_shas":{"engine/src/live/executor.py":"aaaaaaaa"}}',
  '{"schema_version":"execution-fidelity-evidence/v1","audit_date":"2026-07-18","audit_run_ids":{"post_market_audit":"fixture-run"},"archetype_key":"ES|standard|type:trend_mtf|mid","execution_fingerprint":"sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","fingerprint_schema_version":"execution-fingerprint/v1","category":"F_BUG_EXTRA_TRADES","confidence":"high","evidence_gap_flags":[],"identity":{},"counterfactual":{},"live_timeline":{},"referenced_rows":{},"source_versions":{"executor_git_sha":"deadbeefcafebabe","module_blob_shas":{}},"history":{},"expected_vs_observed":{}}'
);
SQL

[[ "$(scalar "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='execution_fidelity_evidence_bundles' AND column_name IN ('bundle_hash','execution_fingerprint','source_versions','bundle')")" == 4 ]]
[[ "$(scalar "SELECT executor_git_sha FROM (SELECT source_versions->>'executor_git_sha' AS executor_git_sha FROM execution_fidelity_evidence_bundles WHERE bundle_hash='sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa') p")" == deadbeefcafebabe ]]
[[ "$(scalar "SELECT bundle->'counterfactual' IS NOT NULL AND bundle->'live_timeline' IS NOT NULL FROM execution_fidelity_evidence_bundles")" == t ]]

if admin -c "UPDATE execution_fidelity_evidence_bundles SET confidence='low'" >/dev/null 2>&1; then
  echo 'FAIL: immutable evidence UPDATE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "DELETE FROM execution_fidelity_evidence_bundles" >/dev/null 2>&1; then
  echo 'FAIL: immutable evidence DELETE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "INSERT INTO execution_fidelity_evidence_bundles (bundle_hash,bundle_schema_version,audit_date,audit_run_ids,archetype_key,execution_fingerprint,fingerprint_schema_version,category,confidence,evidence_gap_flags,live_strategy_id,winner_id,instrument_id,session_semantics,account_id,source_versions,bundle) SELECT 'sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',bundle_schema_version,audit_date,audit_run_ids,archetype_key,execution_fingerprint,fingerprint_schema_version,'NOT_A_CATEGORY',confidence,evidence_gap_flags,live_strategy_id,winner_id,instrument_id,session_semantics,account_id,source_versions,bundle FROM execution_fidelity_evidence_bundles LIMIT 1" >/dev/null 2>&1; then
  echo 'FAIL: category CHECK unexpectedly accepted an unknown literal' >&2; exit 1
fi

echo 'PASS: #1097 execution-fidelity evidence migration contract'
