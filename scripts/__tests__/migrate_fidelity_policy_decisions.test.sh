#!/usr/bin/env bash
# #1097 slice-2 disposable migration contract. Never uses host/default PostgreSQL.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1097_policy_$$"
DB="ft1097_policy"
PW="ft1097_policy"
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

# Mandatory identity assertion before any fixture DDL/write. PostgreSQL listens
# on 5432 inside the disposable container; only its host publication is dynamic.
echo "fixture host port: $PORT"
admin -c 'SELECT current_database(), inet_server_port();'
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|5432" ]] || {
  echo 'FAIL: refusing writes outside disposable fixture database' >&2; exit 1;
}
admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_fidelity_policy_decisions.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_fidelity_policy_decisions.sql" >/dev/null
[[ "$(runtime -tAq -c "SELECT current_database() || '|' || current_user")" == "$DB|ralph" ]] || {
  echo 'FAIL: policy runtime role identity mismatch' >&2; exit 1;
}

runtime >/dev/null <<'SQL'
INSERT INTO fidelity_policy_decisions (
  decision_hash,bundle_hash,decision,reasons,evaluator_verdict,calibration_state,evidence
) VALUES (
  'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  'block','["evaluator_not_calibrated"]',
  '{"valid":true,"actionable":true,"boundary":"signal_not_emitted","root_cause":"fixture","cited_evidence":["counterfactual.status"],"blocking_uncertainties":[],"confidence":"high"}',
  'observe_only','{"bundle":{"category":"F_BUG_EXTRA_TRADES"}}'
);
INSERT INTO fidelity_evaluator_calibrations (
  calibration_hash,calibration_state,labeled_count,false_positive_rate,
  false_negative_rate,slo,reason,report,model_id
) VALUES (
  'sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
  'observe_only',0,NULL,NULL,
  '{"max_false_positive_rate":0.05,"max_false_negative_rate":0.10,"minimum_labeled_count":20}',
  'insufficient_labels','{"calibration_state":"observe_only","labeled_count":0}',NULL
);
SQL

[[ "$(scalar "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('fidelity_policy_decisions','fidelity_evaluator_calibrations')")" == 2 ]]
[[ "$(scalar "SELECT decision || '|' || calibration_state FROM fidelity_policy_decisions")" == 'block|observe_only' ]]
[[ "$(scalar "SELECT calibration_state || '|' || labeled_count FROM fidelity_evaluator_calibrations")" == 'observe_only|0' ]]

if admin -c "UPDATE fidelity_policy_decisions SET decision='approve'" >/dev/null 2>&1; then
  echo 'FAIL: immutable policy UPDATE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "DELETE FROM fidelity_policy_decisions" >/dev/null 2>&1; then
  echo 'FAIL: immutable policy DELETE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "UPDATE fidelity_evaluator_calibrations SET reason='rewritten'" >/dev/null 2>&1; then
  echo 'FAIL: immutable calibration UPDATE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "DELETE FROM fidelity_evaluator_calibrations" >/dev/null 2>&1; then
  echo 'FAIL: immutable calibration DELETE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "INSERT INTO fidelity_policy_decisions (decision_hash,bundle_hash,decision,reasons,evaluator_verdict,calibration_state,evidence) SELECT 'sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',bundle_hash,'ALLOW',reasons,evaluator_verdict,calibration_state,evidence FROM fidelity_policy_decisions LIMIT 1" >/dev/null 2>&1; then
  echo 'FAIL: decision CHECK unexpectedly accepted an unknown literal' >&2; exit 1
fi
if admin -c "INSERT INTO fidelity_evaluator_calibrations (calibration_hash,calibration_state,labeled_count,false_positive_rate,false_negative_rate,slo,reason,report,model_id) SELECT 'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee','UNKNOWN',labeled_count,false_positive_rate,false_negative_rate,slo,reason,report,model_id FROM fidelity_evaluator_calibrations LIMIT 1" >/dev/null 2>&1; then
  echo 'FAIL: calibration_state CHECK unexpectedly accepted an unknown literal' >&2; exit 1
fi

echo 'PASS: #1097 fidelity policy decisions and evaluator calibrations migration contract'
