#!/usr/bin/env bash
# Static hermetic contract for the production typed-capability migration.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql"
FORWARD_MIGRATION="$ROOT/scripts/migrate_2026-09-29_1617_exact_copier_repair_scope.sql"
[[ -f "$MIGRATION" ]]
[[ -f "$FORWARD_MIGRATION" ]]
# The migration must print/optionally enforce its database identity before DDL,
# and resolve pgcrypto in its actual schema rather than assuming public.
grep -Fq "SELECT current_database() AS capability_migration_database" "$MIGRATION"
grep -Fq -- "-v expected_database=ralph" "$MIGRATION"
grep -Fq -- "-v capability_owner_role=postgres" "$MIGRATION"
grep -Fq -- "-v runtime_role=ralph" "$MIGRATION"
grep -Fq -- "-U postgres" "$MIGRATION"
grep -Fq "capability_owner_role is mandatory" "$MIGRATION"
grep -Fq "runtime_role is mandatory" "$MIGRATION"
grep -Fq "migration requires an explicitly trusted owner distinct from an unprivileged runtime role" "$MIGRATION"
grep -Fq "current_user = :'capability_owner_role'" "$MIGRATION"
grep -Fq "session_user = current_user" "$MIGRATION"
grep -Fq "current_user <> :'runtime_role'" "$MIGRATION"
grep -Fq "rolname = 'ralph'" "$MIGRATION"
grep -Fq "rolsuper = false" "$MIGRATION"
grep -Fq "rolcreatedb = false" "$MIGRATION"
grep -Fq "rolcreaterole = false" "$MIGRATION"
grep -Fq "rolreplication = false" "$MIGRATION"
grep -Fq "rolbypassrls = false" "$MIGRATION"
grep -Fq "r.rolname IN (:'runtime_role', 'ralph')" "$MIGRATION"
grep -Fq ":'runtime_role' = 'ralph'" "$MIGRATION"
grep -Fq "WITH RECURSIVE runtime_role_closure(role_oid) AS" "$MIGRATION"
grep -Fq "SELECT oid FROM pg_roles WHERE rolname = 'ralph'" "$MIGRATION"
grep -Fq "reachable_role.rolname = :'capability_owner_role'" "$MIGRATION"
grep -Fq "'pg_execute_server_program'" "$MIGRATION"
grep -Fq "d.datname = current_database()" "$MIGRATION"
grep -Fq "expected_database is mandatory" "$MIGRATION"
grep -Fq "CREATE SCHEMA IF NOT EXISTS production_capability_crypto" "$MIGRATION"
grep -Fq "CREATE EXTENSION pgcrypto WITH SCHEMA production_capability_crypto" "$MIGRATION"
grep -Fq "production_capability_crypto_hmac" "$MIGRATION"
grep -Fq "production_capability_crypto_digest" "$MIGRATION"
search_path_line="$(grep -n '^SET search_path TO pg_catalog;' "$MIGRATION" | cut -d: -f1)"
[[ -n "$search_path_line" ]]
for token in \
  "production_capability_kill_switch" \
  "production_capability_issuer_config" \
  "production_capability_authorizations" \
  "production_capability_grants" \
  "production_capability_leases" \
  "production_capability_intents" \
  "production_capability_receipts" \
  "production_capability_audit" \
  "production_capability_register_issuer" \
  "production_capability_register_authorization" \
  "production_capability_issue_grant" \
  "production_capability_revoke_grant" \
  "production_capability_set_kill_switch" \
  "production_capability_acquire_or_takeover_lease" \
  "production_capability_release_lease" \
  "production_capability_expire_lease" \
  "production_capability_consume_intent" \
  "production_capability_execution_fence" \
  "production_capability_recover_execution_claim" \
  "production_capability_intent_transition_guard" \
  "execution_claimed_at > clock_timestamp() - interval '30 seconds'" \
  "execution_state text NOT NULL DEFAULT 'pending'" \
  "execution_claim_id uuid UNIQUE" \
  "SELECT * INTO i FROM public.production_capability_intents WHERE intent_id = p_intent_id FOR UPDATE;" \
  "production_capability_receipt_outbox" \
  "production_capability_record_receipt" \
  "production_capability_scope_is_canonical" \
  "production_capability_scope_string_is_safe" \
  "production_capability_scope_matches_operation" \
  "p_scope->>'quantity' ~ '^[1-9][0-9]*$'" \
  "source_side IS NOT NULL" \
  "p_source_side IS NULL" \
  "evidence.source_side IS NULL" \
  "chr(92)" \
  "production_capability_expected_postcondition" \
  "provider_stopped" \
  "provider_started" \
  "provider_reconnected" \
  "ninjatrader_closed" \
  "ninjatrader_launched" \
  "ninjatrader_terminated" \
  "broker_order_placed" \
  "broker_order_closed" \
  "broker_position_flat" \
  "copier_contained" \
  "copier_resumed" \
  "copier_repaired" \
  "production_capability_audit_event" \
  "ENABLE ROW LEVEL SECURITY" \
  "SECURITY DEFINER SET search_path = pg_catalog" \
  "ralph_production_capability" \
  "ralph_production_executor" \
  "REVOKE ALL ON TABLE" \
  "GRANT EXECUTE ON FUNCTION" \
  "FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;" \
  "UNIQUE(replay_key)" \
  "UNIQUE(proposal_idempotency_key, step_idempotency_key)" \
  "UNIQUE(grant_id, operation, scope_digest)" \
  "precondition_version_id bigint GENERATED ALWAYS AS IDENTITY" \
  "required_predecessor_keys text[] NOT NULL" \
  "precondition_version_id bigint NOT NULL REFERENCES" \
  "'source_intent', CASE" \
  "'durable_intent_id'" \
  "p_required_predecessor_keys text[]" \
  "p_observation jsonb" \
  "scope jsonb NOT NULL CHECK" \
  "observed_scope' IS DISTINCT FROM i.scope" \
  "observed_at < i.execution_claimed_at" \
  "p_result = 'success' AND (p_detail_code IS NOT NULL" \
  "CASE WHEN p_result = 'success' THEN p_observation->>'observation_id' ELSE NULL END" \
  "canonical_digest := public.production_capability_scope_digest" \
  "result IN ('success','unknown')" \
  "reconciliation_" \
  "risk.observed_at >= lease.acquired_at" \
  "source.quantity = risk.position_quantity" \
  "source.side = risk.position_side" \
  "public.production_capability_scope_digest(p_scope) = p_scope_digest" \
  "production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text,jsonb)" \
  "production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb)" \
  "p_execution_claim_id uuid" \
  "abort_pending_intent" \
  "current_setting('port')" \
  "cat scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql" \
  "-f -" \
  "p_quantity bigint" \
  "p_source_intended_quantity bigint" \
  "NOT BETWEEN 1 AND 2147483647" \
  "register_execution_source(text,text,text,text,bigint,text,text)" \
  "record_preconditions(text,text,text,text[],text,timestamptz,text,bigint,text,text,text,text)"; do
  grep -Fq -- "$token" "$MIGRATION"
done
# The canonical runtime role must be revoked in the same explicit table ACL
# statement as PUBLIC and both capability roles. Keep this list complete so a
# newly-added capability table cannot accidentally inherit ralph's defaults.
CAPABILITY_REVOKE_LINE="$(grep -F "REVOKE ALL ON TABLE public.production_capability_kill_switch" "$MIGRATION")"
[[ "$CAPABILITY_REVOKE_LINE" == *"FROM PUBLIC, ralph, ralph_production_capability, ralph_production_executor;" ]]
for table in \
  kill_switch issuer_config execution_sources risk_attestations authorizations \
  preconditions grants leases intents receipt_outbox receipts audit; do
  [[ "$CAPABILITY_REVOKE_LINE" == *"public.production_capability_${table}"* ]]
done
# SECURITY DEFINER is the table owner; FORCE RLS would deny its guarded reads.
! grep -Fq "FORCE ROW LEVEL SECURITY" "$MIGRATION"
# Keep every SECURITY DEFINER routine on trusted system/extension schemas only.
definer_count="$(grep -Ec 'LANGUAGE (plpgsql|sql).*SECURITY DEFINER' "$MIGRATION")"
secured_definer_count="$(grep -Ec 'SECURITY DEFINER SET search_path = pg_catalog AS \$\$' "$MIGRATION")"
[[ "$definer_count" -gt 0 && "$definer_count" -eq "$secured_definer_count" ]]
# Capability roles get guarded routines, never direct table privileges or a permissive policy.
! grep -Eq '^GRANT (SELECT|INSERT|UPDATE|DELETE|ALL).+production_capability' "$MIGRATION"
! grep -Eiq 'CREATE POLICY.+production_capability' "$MIGRATION"
! grep -Fq 'REVOKE CREATE ON SCHEMA public FROM PUBLIC' "$MIGRATION"
grep -Fq 'pg_auth_members' "$MIGRATION"
grep -Fq 'pg_default_acl' "$MIGRATION"
grep -Fq 'pg_attribute' "$MIGRATION"
grep -Fq 'relowner' "$MIGRATION"
grep -Fq 'proowner' "$MIGRATION"
grep -Fq 'aclexplode' "$MIGRATION"
# Check only top-level seed DML. Function bodies necessarily contain guarded
# INSERT statements, so a whole-file grant grep is an over-broad false positive.
TOP_LEVEL="$(mktemp)"
trap 'rm -f "$TOP_LEVEL"' EXIT
awk '
  /^CREATE OR REPLACE FUNCTION / { in_function=1 }
  in_function && /^[[:space:]]*END[[:space:]]+\$\$;[[:space:]]*$/ { in_function=0; next }
  !in_function { print }
' "$MIGRATION" > "$TOP_LEVEL"
! grep -Eiq '^[[:space:]]*INSERT INTO( public\.)?production_capability_(issuer_config|authorizations|grants|leases|intents|receipts|audit)' "$TOP_LEVEL"
! grep -Eiq '^[[:space:]]*COPY[[:space:]]+(public\.)?production_capability_(issuer_config|authorizations|grants|leases|intents|receipts|audit)' "$TOP_LEVEL"
# A fail-closed default kill switch is the only intentional bootstrap record.
grep -Fq "VALUES (true,true)" "$MIGRATION"
grep -Fq "GRANT EXECUTE ON FUNCTION public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb) TO ralph_production_executor;" "$MIGRATION"
grep -Fq "production_capability_register_authorization(text,uuid,text,text,text,text,text,text,jsonb)" "$MIGRATION"
! grep -Fq "production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb) TO ralph_production_capability;" "$MIGRATION"
grep -Fq "public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_execution_fence(uuid,uuid,uuid,text,text,text,text,text,text,text[]), public.production_capability_abort_pending_intent(uuid,text,text), public.production_capability_recover_execution_claim(uuid,text) TO ralph_production_capability;" "$MIGRATION"
grep -Fq "production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text,jsonb)" "$MIGRATION"
grep -Fq "production_capability_abort_pending_intent(uuid,text,text)" "$MIGRATION"
grep -Fq "CREATE OR REPLACE FUNCTION public.production_capability_scope_matches_operation" "$FORWARD_MIGRATION"
grep -Fq "test-only:1617:SimRalph-test:ES:SimRalph-147" "$FORWARD_MIGRATION"
grep -Fq "p_scope->>'host' = 'nt-windows'" "$FORWARD_MIGRATION"
grep -Fq "p_scope->>'account_id' = 'SimRalph-147'" "$FORWARD_MIGRATION"
grep -Fq "p_scope->>'instrument' = 'ES 12-26'" "$FORWARD_MIGRATION"
BEHAVIOR="$ROOT/scripts/__tests__/migrate_2026-09-04_1700_production_operation_capabilities.behavior.test.sh"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  "$BEHAVIOR"
else
  printf 'production capability PostgreSQL behavior contract skipped: Docker unavailable\n'
fi
printf 'production capability migration static contract passed\n'
