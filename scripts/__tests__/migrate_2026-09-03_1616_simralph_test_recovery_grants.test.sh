#!/usr/bin/env bash
# Hermetic PostgreSQL contract for #1616; never touches a configured database.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-03_1616_simralph_test_recovery_grants.sql"
CONTAINER="ralph-1616-sim-grants-$$"
trap 'docker rm -f "$CONTAINER" >/dev/null 2>&1 || true' EXIT
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }
[[ -f "$MIGRATION" ]] || fail "migration absent"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null || fail "postgres did not start"
psqlf() { docker exec -i "$CONTAINER" psql -U postgres -d postgres -X -q -v ON_ERROR_STOP=1 -f -; }
psqlq() { docker exec -i "$CONTAINER" psql -U postgres -d postgres -X -tAq -c "$1"; }
writerpsqlq() { docker exec -i "$CONTAINER" psql -U ralph_sim_recovery -d postgres -X -tAq -v ON_ERROR_STOP=1 -c "$1"; }
refuses() { ! docker exec -i "$CONTAINER" psql -U postgres -d postgres -X -q -v ON_ERROR_STOP=1 -c "$1" >/dev/null 2>&1; }
writer_refuses() { ! writerpsqlq "$1" >/dev/null 2>&1; }
psqlf < "$MIGRATION"
# Forward re-apply is intentional and must preserve the one durable default row.
psqlf < "$MIGRATION"
# The production role is deliberately NOLOGIN.  In this disposable container,
# enable LOGIN only to make a separate role-authenticated connection; LOGIN does
# not confer table privileges.  Do not use SET ROLE from the postgres session,
# because that leaves its superuser session authorization in place.
psqlq "ALTER ROLE ralph_sim_recovery LOGIN"
[[ "$(writerpsqlq "SELECT session_user || '|' || current_user")" == "ralph_sim_recovery|ralph_sim_recovery" ]] || fail "writer connection did not authenticate as dedicated role"
[[ "$(psqlq "SELECT is_active::text FROM sim_recovery_kill_switch WHERE singleton")" == "true" ]] || fail "kill switch is not default-on"
[[ "$(psqlq "SELECT count(*) FROM sim_recovery_kill_switch")" == "1" ]] || fail "kill switch is not singleton"
[[ "$(psqlq "SELECT count(*) FROM pg_constraint WHERE conrelid='sim_recovery_receipts'::regclass AND contype='f'")" -ge 1 ]] || fail "receipt FK missing"
[[ "$(psqlq "SELECT count(*) FROM pg_trigger WHERE tgrelid='sim_recovery_transitions'::regclass AND NOT tgisinternal")" == "1" ]] || fail "transition append-only trigger missing"
for privilege in INSERT UPDATE DELETE; do
  [[ "$(psqlq "SELECT has_table_privilege('ralph_sim_recovery','sim_recovery_transitions','$privilege')")" == "f" ]] || fail "writer can $privilege audit transitions"
done
for relation in sim_recovery_kill_switch sim_recovery_grants sim_recovery_issuer_config sim_recovery_leases sim_recovery_intents sim_recovery_receipts; do
  [[ "$(psqlq "SELECT has_table_privilege('ralph_sim_recovery','$relation','INSERT')")" == "f" ]] || fail "writer can bypass guarded $relation insert"
done
[[ "$(writerpsqlq "SELECT disposition || '|' || denial_reason FROM sim_recovery_issue_grant('00000000-0000-4000-8000-000000000010','simralph-owner',clock_timestamp(),clock_timestamp()+interval '60 seconds','ninjatrader_unhealthy',60,decode(repeat('ab',32),'hex'))")" == "denied|issuer_unconfigured" ]] || fail "unconfigured issuer was not denied through writer entrypoint"
psqlf <<'SQL'
INSERT INTO sim_recovery_grants (grant_id,issuer_id,issued_at,expires_at,incident_kind,max_lease_seconds,issuer_signature)
VALUES ('00000000-0000-4000-8000-000000000001','simralph-owner',clock_timestamp(),clock_timestamp()+interval '10 minutes','ninjatrader_unhealthy',120,decode(repeat('ab',32),'hex'));
UPDATE sim_recovery_kill_switch SET is_active=false WHERE singleton;
INSERT INTO sim_recovery_leases (lease_id,grant_id,scope_digest,holder_id,expires_at)
SELECT '00000000-0000-4000-8000-000000000002',grant_id,scope_digest,'attending.operator',clock_timestamp()+interval '60 seconds' FROM sim_recovery_grants;
SQL
# Each heterogeneous trigger row must record its exact identifiers without
# dereferencing columns that do not exist on kill-switch or grant rows.
[[ "$(psqlq "SELECT count(*) FROM sim_recovery_transitions WHERE entity_kind = 'grant'")" == "1" ]] || fail "grant transition was not audited exactly once"
[[ "$(psqlq "SELECT count(*) FROM sim_recovery_transitions WHERE entity_kind = 'kill_switch'")" == "1" ]] || fail "kill-switch transition was not audited exactly once"
[[ "$(psqlq "SELECT count(*) FROM sim_recovery_transitions WHERE entity_kind = 'lease'")" == "1" ]] || fail "lease transition was not audited exactly once"
[[ "$(psqlq "SELECT coalesce(entity_id::text, 'NULL') || '|' || coalesce(grant_id::text, 'NULL') || '|' || coalesce(lease_id::text, 'NULL') || '|' || transition_kind || '|' || (before_state IS NULL)::text || '|' || (after_state ->> 'grant_id') FROM sim_recovery_transitions WHERE entity_kind = 'grant'")" == "00000000-0000-4000-8000-000000000001|00000000-0000-4000-8000-000000000001|NULL|insert|true|00000000-0000-4000-8000-000000000001" ]] || fail "grant audit did not preserve its exact IDs and insert state"
[[ "$(psqlq "SELECT coalesce(entity_id::text, 'NULL') || '|' || coalesce(grant_id::text, 'NULL') || '|' || coalesce(lease_id::text, 'NULL') || '|' || transition_kind || '|' || (before_state IS NULL)::text || '|' || (after_state ->> 'is_active') FROM sim_recovery_transitions WHERE entity_kind = 'kill_switch'")" == "NULL|NULL|NULL|update|false|false" ]] || fail "kill-switch audit did not preserve its row shape and state transition"
[[ "$(psqlq "SELECT coalesce(entity_id::text, 'NULL') || '|' || coalesce(grant_id::text, 'NULL') || '|' || coalesce(lease_id::text, 'NULL') || '|' || transition_kind || '|' || (before_state IS NULL)::text || '|' || (after_state ->> 'lease_id') FROM sim_recovery_transitions WHERE entity_kind = 'lease'")" == "00000000-0000-4000-8000-000000000002|00000000-0000-4000-8000-000000000001|00000000-0000-4000-8000-000000000002|insert|true|00000000-0000-4000-8000-000000000002" ]] || fail "lease audit did not preserve its exact IDs and insert state"
# The writer may invoke guarded owner routines, but has no direct table mutation
# path and therefore cannot forge, alter, or delete an audit transition.
writer_refuses "INSERT INTO sim_recovery_transitions (entity_kind, actor_id, transition_kind, after_state) VALUES ('grant','forged','insert','{}'::jsonb)" || fail "writer can forge transitions"
writer_refuses "UPDATE sim_recovery_transitions SET actor_id='forged'" || fail "writer can mutate transitions"
writer_refuses "DELETE FROM sim_recovery_transitions" || fail "writer can delete transitions"
# Audit attribution must be the authenticated database principal, never the
# caller-controlled session label that a writer can forge.
[[ "$(writerpsqlq "SELECT disposition FROM (SELECT set_config('ralph.sim_recovery_actor','forged.actor',true) AS claimed) AS label CROSS JOIN LATERAL sim_recovery_set_kill_switch(label.claimed = '')")" == "recorded" ]] || fail "writer could not exercise guarded kill-switch entrypoint"
[[ "$(psqlq "SELECT actor_id FROM sim_recovery_transitions WHERE entity_kind = 'kill_switch' ORDER BY occurred_at DESC, transition_id DESC LIMIT 1")" == "ralph_sim_recovery" ]] || fail "audit transition trusted a caller-controlled actor label"
refuses "INSERT INTO sim_recovery_grants (grant_id,issuer_id,issued_at,expires_at,incident_kind,max_lease_seconds,issuer_signature) VALUES ('00000000-0000-4000-8000-000000000099','simralph-owner',clock_timestamp(),clock_timestamp()+interval '901 seconds','ninjatrader_unhealthy',1,decode(repeat('ab',32),'hex'))" || fail "overlong grant accepted"
refuses "INSERT INTO sim_recovery_leases (lease_id,grant_id,scope_digest,holder_id,expires_at) SELECT '00000000-0000-4000-8000-000000000099',grant_id,scope_digest,'other.operator',clock_timestamp()+interval '121 seconds' FROM sim_recovery_grants" || fail "overlong lease accepted"
refuses "DELETE FROM sim_recovery_transitions" || fail "transition deletion accepted"
refuses "INSERT INTO sim_recovery_receipts (receipt_id,intent_id,grant_id,lease_id,scope_digest,step_idempotency_key,observer_id,observed_at,artifact_refs) VALUES ('00000000-0000-4000-8000-000000000003','00000000-0000-4000-8000-000000000004','00000000-0000-4000-8000-000000000001','00000000-0000-4000-8000-000000000002','wrong','step','forged',clock_timestamp(),'[\"simulation://evidence\"]')" || fail "unbound receipt accepted"
printf 'ALL #1616 MIGRATION CONTRACT CHECKS PASSED\n'
