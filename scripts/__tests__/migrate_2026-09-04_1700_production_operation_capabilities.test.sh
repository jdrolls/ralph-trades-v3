#!/usr/bin/env bash
# Static hermetic contract for the production typed-capability migration.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql"
[[ -f "$MIGRATION" ]]
# PostgreSQL 13+ already exposes gen_random_uuid in pg_catalog; install pgcrypto
# before switching to the pg_catalog-first search path so its compatibility
# wrapper cannot collide during a fresh migration.
extension_line="$(grep -n '^CREATE EXTENSION IF NOT EXISTS pgcrypto;' "$MIGRATION" | cut -d: -f1)"
search_path_line="$(grep -n '^SET search_path TO pg_catalog;' "$MIGRATION" | cut -d: -f1)"
[[ -n "$extension_line" && -n "$search_path_line" && "$extension_line" -lt "$search_path_line" ]]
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
  "production_capability_record_receipt" \
  "production_capability_audit_event" \
  "ENABLE ROW LEVEL SECURITY" \
  "SECURITY DEFINER SET search_path = pg_catalog" \
  "ralph_production_capability" \
  "ralph_production_executor" \
  "REVOKE ALL ON TABLE" \
  "GRANT EXECUTE ON FUNCTION" \
  "UNIQUE(replay_key)" \
  "UNIQUE(grant_id, operation, scope_digest)" \
  "'source_intent', CASE" \
  "'durable_intent_id'"; do
  grep -Fq "$token" "$MIGRATION"
done
# SECURITY DEFINER is the table owner; FORCE RLS would deny its guarded reads.
! grep -Fq "FORCE ROW LEVEL SECURITY" "$MIGRATION"
# Keep every SECURITY DEFINER routine on trusted system/extension schemas only.
definer_count="$(grep -Ec 'LANGUAGE plpgsql SECURITY DEFINER' "$MIGRATION")"
secured_definer_count="$(grep -Ec 'SECURITY DEFINER SET search_path = pg_catalog AS \$\$' "$MIGRATION")"
[[ "$definer_count" -gt 0 && "$definer_count" -eq "$secured_definer_count" ]]
# Capability role gets routines, never direct table privileges or a permissive policy.
! grep -Eq '^GRANT (SELECT|INSERT|UPDATE|DELETE|ALL).+production_capability' "$MIGRATION"
! grep -Eiq 'CREATE POLICY.+production_capability' "$MIGRATION"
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
grep -Fq "GRANT EXECUTE ON FUNCTION public.production_capability_record_receipt(text,uuid,text,text,text) TO ralph_production_executor;" "$MIGRATION"
! grep -Fq "production_capability_record_receipt(text,uuid,text,text,text) TO ralph_production_capability;" "$MIGRATION"
printf 'production capability migration static contract passed\n'
