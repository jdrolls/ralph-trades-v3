#!/usr/bin/env bash
# Fresh PostgreSQL 16 behavior exercise for the production capability boundary.
# This test only creates disposable databases and never touches NT, brokers, or orders.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql"
FORWARD_MIGRATION="$ROOT/scripts/migrate_2026-09-29_1617_exact_copier_repair_scope.sql"
IMAGE="${IMAGE:-postgres:16-alpine}"
CONTAINER="ralph-capability-behavior-$$"
DB="ralph"

cleanup() {
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=postgres "$IMAGE" >/dev/null
for _ in $(seq 1 90); do
  docker exec "$CONTAINER" pg_isready -U postgres -d postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -d postgres >/dev/null 2>&1

# The migration owner is explicitly trusted postgres; the application/runtime
# role is deliberately non-superuser and does not own the target database.
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE ralph LOGIN PASSWORD 'runtime-password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS" >/dev/null
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB OWNER postgres" >/dev/null
psql_db() {
  docker exec -i "$CONTAINER" psql -X -U postgres -d "$1" -v ON_ERROR_STOP=1 "${@:2}"
}
psql_migration() {
  docker exec -i "$CONTAINER" psql -X -U postgres -d "$1" -v ON_ERROR_STOP=1 "${@:2}"
}
psql_owner() {
  docker exec -i "$CONTAINER" psql -X -U postgres -d "$1" -v ON_ERROR_STOP=1 "${@:2}"
}
scalar() {
  psql_db "$1" -Atqc "$2" | tr -d '[:space:]'
}

# Deliberately install pgcrypto outside public before applying the migration,
# and preserve the existing application's explicit public-schema capability.
psql_db "$DB" -c "CREATE SCHEMA extensions; CREATE EXTENSION pgcrypto WITH SCHEMA extensions; CREATE ROLE ralph_app NOLOGIN; GRANT USAGE, CREATE ON SCHEMA public TO ralph_app;" >/dev/null
# Reproduce the production boundary failure: default privileges grant SELECT to
# the runtime role on newly-created tables. The migration must remove only the
# capability-table ACLs, leaving unrelated application access and the default
# privilege policy intact.
psql_db "$DB" -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ralph; CREATE TABLE public.application_acl_probe(id integer); GRANT INSERT ON public.application_acl_probe TO ralph;" >/dev/null
psql_migration "$DB" -v expected_database="$DB" -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null

# Establish the deployed pre-migration behavior: the old registry accepted a
# caller-selected copier repair scope. The forward migration below narrows
# that already-created function in place.
[[ "$(scalar "$DB" "SELECT public.production_capability_scope_matches_operation('copier_repair', '{\"host\":null,\"account_id\":null,\"instrument\":null,\"order_id\":null,\"copier_id\":\"sim-topology-a\",\"quantity\":null,\"feed\":null,\"side\":null,\"provider\":null}'::jsonb)")" == "t" ]] || { printf 'pre-migration broad copier scope was not accepted\n' >&2; exit 1; }
psql_migration "$DB" -v expected_database="$DB" < "$FORWARD_MIGRATION" >/dev/null

CAPABILITY_ACL_COUNTS="$(scalar "$DB" "WITH expected(relname) AS (VALUES ('production_capability_kill_switch'), ('production_capability_issuer_config'), ('production_capability_execution_sources'), ('production_capability_risk_attestations'), ('production_capability_authorizations'), ('production_capability_preconditions'), ('production_capability_grants'), ('production_capability_leases'), ('production_capability_intents'), ('production_capability_receipt_outbox'), ('production_capability_receipts'), ('production_capability_audit')), relations AS (SELECT c.oid, c.relacl, c.relowner FROM expected e JOIN pg_class c ON c.relname = e.relname JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public') SELECT (SELECT count(*) FROM relations) || '|' || (SELECT count(*) FROM relations r CROSS JOIN LATERAL aclexplode(COALESCE(r.relacl, acldefault('r'::\"char\", r.relowner))) acl WHERE acl.grantee = 'ralph'::regrole) || '|' || (SELECT count(*) FROM relations r WHERE has_table_privilege('ralph', r.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')) || '|' || (SELECT count(*) FROM relations r CROSS JOIN LATERAL aclexplode(COALESCE(r.relacl, acldefault('r'::\"char\", r.relowner))) acl WHERE acl.grantee = 0::oid) || '|' || (SELECT count(*) FROM relations r CROSS JOIN LATERAL aclexplode(COALESCE(r.relacl, acldefault('r'::\"char\", r.relowner))) acl WHERE acl.grantee = 'ralph_production_capability'::regrole) || '|' || (SELECT count(*) FROM relations r CROSS JOIN LATERAL aclexplode(COALESCE(r.relacl, acldefault('r'::\"char\", r.relowner))) acl WHERE acl.grantee = 'ralph_production_executor'::regrole)")"
[[ "$CAPABILITY_ACL_COUNTS" == "12|0|0|0|0|0" ]] || { printf 'capability table ACL contract failed: %s\n' "$CAPABILITY_ACL_COUNTS" >&2; exit 1; }
[[ "$(scalar "$DB" "SELECT has_table_privilege('ralph', 'public.application_acl_probe', 'SELECT,INSERT')")" == "t" ]] || { printf 'migration revoked unrelated ralph application privileges\n' >&2; exit 1; }
[[ "$(scalar "$DB" "SELECT EXISTS (SELECT 1 FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) acl WHERE d.defaclnamespace = 'public'::regnamespace AND acl.grantee = 'ralph'::regrole AND acl.privilege_type = 'SELECT')")" == "t" ]] || { printf 'migration revoked unrelated ralph default privileges\n' >&2; exit 1; }

# Omitting the explicit target must fail before any DDL is attempted.
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'missing expected_database unexpectedly passed\n' >&2
  exit 1
fi
# Identity assertion is a real fail-closed gate, not just a comment.
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -v expected_database=wrong_database -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'wrong database identity unexpectedly passed\n' >&2
  exit 1
fi
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -v expected_database="$DB" -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'missing capability owner role unexpectedly passed\n' >&2
  exit 1
fi
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -v expected_database="$DB" -v capability_owner_role=postgres < "$MIGRATION" >/dev/null 2>&1; then
  printf 'missing runtime role unexpectedly passed\n' >&2
  exit 1
fi
# Runtime ralph cannot masquerade as the trusted owner, even with both role
# variables supplied, because owner-only SECURITY DEFINER guards need a distinct
# session identity.
if docker exec -i -e PGPASSWORD=runtime-password "$CONTAINER" psql -X -U ralph -d "$DB" -v ON_ERROR_STOP=1 -v expected_database="$DB" -v capability_owner_role=ralph -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'runtime-role migration unexpectedly passed\n' >&2
  exit 1
fi

psql_owner "$DB" <<'SQL' >/dev/null
SELECT public.production_capability_set_kill_switch(false);
SELECT public.production_capability_register_issuer('issuer1', repeat('x', 32)::bytea);
SELECT public.production_capability_register_authorization('auth-1', '00000000-0000-0000-0000-000000000001', 'proposal-1', 'step-1', 'provider_stop', public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb), 'agent-1', NULL, '{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb);
DO $$
DECLARE provider_scope jsonb := '{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb;
        broker_zero_scope jsonb := '{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-bad","copier_id":null,"quantity":0,"feed":null,"side":null,"provider":null}'::jsonb;
        broker_side_scope jsonb := '{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":null,"copier_id":null,"quantity":1,"feed":null,"side":"hold","provider":null}'::jsonb;
        copier_exact_scope jsonb := '{"host":"nt-windows","account_id":"SimRalph-147","instrument":"ES 12-26","order_id":null,"copier_id":"test-only:1617:SimRalph-test:ES:SimRalph-147","quantity":null,"feed":null,"side":null,"provider":null}'::jsonb;
        copier_broad_scope jsonb := '{"host":null,"account_id":null,"instrument":null,"order_id":null,"copier_id":"sim-topology-a","quantity":null,"feed":null,"side":null,"provider":null}'::jsonb;
BEGIN
  IF public.production_capability_register_authorization('auth-bad-wildcard', '00000000-0000-0000-0000-000000000031', 'proposal-bad-wildcard', 'step-bad', 'provider_stop', repeat('c',64), 'agent-1', NULL, '{"host":"nt-*","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb) THEN RAISE EXCEPTION 'wildcard scope passed'; END IF;
  IF public.production_capability_register_authorization('auth-bad-digest', '00000000-0000-0000-0000-000000000033', 'proposal-bad-digest', 'step-bad', 'provider_stop', repeat('c',64), 'agent-1', NULL, provider_scope) THEN RAISE EXCEPTION 'mismatched authorization digest passed'; END IF;
  IF public.production_capability_register_authorization('auth-bad-quantity', '00000000-0000-0000-0000-000000000032', 'proposal-bad-quantity', 'step-bad', 'broker_close_order', public.production_capability_scope_digest(broker_zero_scope), 'agent-1', 'source-bad', broker_zero_scope) THEN RAISE EXCEPTION 'zero quantity scope passed'; END IF;
  IF public.production_capability_register_authorization('auth-bad-side', '00000000-0000-0000-0000-000000000034', 'proposal-bad-side', 'step-bad', 'broker_place_order', public.production_capability_scope_digest(broker_side_scope), 'agent-1', 'source-bad', broker_side_scope) THEN RAISE EXCEPTION 'invalid placement side scope passed'; END IF;
  IF NOT public.production_capability_register_authorization('auth-copier-exact', '00000000-0000-0000-0000-000000000035', 'proposal-copier-exact', 'step-copier', 'copier_repair', public.production_capability_scope_digest(copier_exact_scope), 'agent-1', NULL, copier_exact_scope) THEN RAISE EXCEPTION 'exact reserved copier scope rejected'; END IF;
  IF public.production_capability_register_authorization('auth-copier-broad', '00000000-0000-0000-0000-000000000036', 'proposal-copier-broad', 'step-copier', 'copier_repair', public.production_capability_scope_digest(copier_broad_scope), 'agent-1', NULL, copier_broad_scope) THEN RAISE EXCEPTION 'broad copier scope passed'; END IF;
  IF public.production_capability_register_execution_source('source-too-large','ES 12-26','SIM101','broker_close_order',2147483648,'order-too-large','long') THEN RAISE EXCEPTION 'oversized broker source quantity passed'; END IF;
END $$;
SELECT public.production_capability_record_preconditions('proposal-1','step-1','agent-1',ARRAY[]::text[],'evidence-old',clock_timestamp() - interval '61 seconds',NULL,NULL,NULL,NULL,NULL,NULL);
SELECT public.production_capability_record_preconditions('proposal-1','step-1','agent-1',ARRAY[]::text[],'evidence-new',clock_timestamp(),NULL,NULL,NULL,NULL,NULL,NULL);
DO $$
DECLARE payload jsonb;
BEGIN
  payload := public.production_capability_verify_preconditions('proposal-1','step-1','agent-1',NULL);
  IF payload->>'evidence_id' <> 'evidence-new' OR jsonb_typeof(payload->'source_intent') <> 'null' THEN
    RAISE EXCEPTION 'latest nested precondition evidence mismatch: %', payload;
  END IF;
END $$;
SELECT public.production_capability_record_preconditions('proposal-source','step-source','agent-1',ARRAY['prior-step'],'source-evidence-1',clock_timestamp(),'source-intent-1',2,'SIM101','ES 12-26','order-44','short');
DO $$
DECLARE payload jsonb;
BEGIN
  payload := public.production_capability_verify_preconditions('proposal-source','step-source','agent-1','source-intent-1');
  IF jsonb_typeof(payload->'source_intent') <> 'object'
     OR payload->'source_intent'->>'durable_intent_id' <> 'source-intent-1'
     OR (payload->'source_intent'->>'intended_quantity')::integer <> 2 THEN
    RAISE EXCEPTION 'nested source intent evidence mismatch: %', payload;
  END IF;
END $$;
-- NULL source_side must be rejected by both the recorder and the table CHECK.
-- A broker-close intent cannot consume without durable, non-NULL source-side
-- evidence; this exercises the end-to-end fail-closed path.
SELECT public.production_capability_register_execution_source('source-null-side','ES 12-26','SIM101','broker_close_order',1,'order-null-side','long');
SELECT public.production_capability_register_authorization('auth-broker-null-side', '00000000-0000-0000-0000-000000000041', 'proposal-broker-null-side', 'step-broker-null-side', 'broker_close_order', public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-null-side","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb), 'agent-1', 'source-null-side', '{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-null-side","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb);
DO $$
BEGIN
  IF public.production_capability_record_preconditions('proposal-broker-null-side','step-broker-null-side','agent-1',ARRAY[]::text[],'evidence-null-side',clock_timestamp(),'source-null-side',1,'SIM101','ES 12-26','order-null-side',NULL) THEN
    RAISE EXCEPTION 'NULL source_side precondition passed';
  END IF;
  BEGIN
    INSERT INTO public.production_capability_preconditions(
      proposal_idempotency_key, step_idempotency_key, owner_id,
      completed_step_idempotency_keys, evidence_id, verified_at,
      source_intent_id, source_intended_quantity, source_account_id,
      source_instrument, source_order_id, source_side
    ) VALUES (
      'proposal-broker-null-side','step-broker-null-side','agent-1',ARRAY[]::text[],
      'evidence-null-side-direct',clock_timestamp(),'source-null-side',1,
      'SIM101','ES 12-26','order-null-side',NULL
    );
    RAISE EXCEPTION 'table accepted NULL source_side';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;
END $$;
DO $$
DECLARE gid uuid := '00000000-0000-0000-0000-000000000042'; issued timestamptz; expires timestamptz; sig bytea;
BEGIN
  issued := clock_timestamp() - interval '1 second'; expires := clock_timestamp() + interval '30 seconds';
  sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000041','proposal-broker-null-side','step-broker-null-side','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-null-side","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','source-null-side','auth-broker-null-side'),'UTF8'),repeat('x',32)::bytea);
  IF NOT public.production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000041','proposal-broker-null-side','step-broker-null-side','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-null-side","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'agent-1',issued,expires,'issuer1',sig,'source-null-side','auth-broker-null-side') THEN RAISE EXCEPTION 'NULL-side broker grant issue failed'; END IF;
END $$;
SELECT public.production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000043','00000000-0000-0000-0000-000000000042','agent-1',clock_timestamp()+interval '10 seconds');
DO $$
BEGIN
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000044','00000000-0000-0000-0000-000000000042','00000000-0000-0000-0000-000000000043','agent-1','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-null-side","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'replay-key-null-source-side','source-null-side','risk-null-side',ARRAY[]::text[]) THEN
    RAISE EXCEPTION 'broker-close consumed without non-NULL source_side evidence';
  END IF;
END $$;
DO $$
DECLARE gid uuid := '00000000-0000-0000-0000-000000000002'; issued timestamptz; expires timestamptz; sig bytea; bad_sig bytea;
BEGIN
  issued := clock_timestamp() - interval '1 second'; expires := clock_timestamp() + interval '30 seconds';
  bad_sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000001','proposal-1','step-1','provider_stop',repeat('c',64),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','','auth-1'),'UTF8'),repeat('x',32)::bytea);
  IF public.production_capability_issue_grant('00000000-0000-0000-0000-000000000009','00000000-0000-0000-0000-000000000001','proposal-1','step-1','provider_stop',repeat('c',64),'agent-1',issued,expires,'issuer1',bad_sig,NULL,'auth-1') THEN RAISE EXCEPTION 'mismatched grant digest passed'; END IF;
  sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000001','proposal-1','step-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','','auth-1'),'UTF8'),repeat('x',32)::bytea);
  IF NOT public.production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000001','proposal-1','step-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',issued,expires,'issuer1',sig,NULL,'auth-1') THEN RAISE EXCEPTION 'issue failed'; END IF;
END $$;
SELECT public.production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000003','00000000-0000-0000-0000-000000000002','agent-1',clock_timestamp()+interval '10 seconds');
INSERT INTO public.production_capability_risk_attestations(
  risk_attestation_id, incident_id, grant_id, lease_id, owner_id, scope_digest,
  source_intent_id, market_window_open, firm_risk_approved,
  copier_coverage_confirmed, slippage_within_limit, flatness_confirmed,
  working_orders_clear, position_quantity, position_side, working_order_count,
  observed_at, issuer_id, signature
) VALUES (
  'risk-provider-1', '00000000-0000-0000-0000-000000000001',
  '00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000003',
  'agent-1', public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),
  NULL, true, true, true, true, true, true, NULL, NULL, 0, clock_timestamp(), 'issuer1', repeat('x',32)::bytea
);
DO $$
DECLARE claim_id uuid;
BEGIN
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000009','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',repeat('c',64),'replay-key-bad-digest',NULL,'risk-provider-1',ARRAY[]::text[]) THEN RAISE EXCEPTION 'mismatched consume digest passed'; END IF;
  IF NOT public.production_capability_consume_intent('00000000-0000-0000-0000-000000000004','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-000001',NULL,'risk-provider-1',ARRAY[]::text[]) THEN RAISE EXCEPTION 'valid consume failed'; END IF;
  PERFORM public.production_capability_set_kill_switch(true);
  IF public.production_capability_execution_fence('00000000-0000-0000-0000-000000000004','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-000001',NULL,'risk-provider-1',ARRAY[]::text[]) IS NOT NULL THEN RAISE EXCEPTION 'kill-switch fence passed'; END IF;
  PERFORM public.production_capability_set_kill_switch(false);
  claim_id := public.production_capability_execution_fence('00000000-0000-0000-0000-000000000004','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-000001',NULL,'risk-provider-1',ARRAY[]::text[]);
  IF claim_id IS NULL THEN RAISE EXCEPTION 'execution fence failed after kill switch cleared'; END IF;
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000005','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-000002',NULL,'risk-provider-1',ARRAY[]::text[]) THEN RAISE EXCEPTION 'canonical step replay passed'; END IF;
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000006','00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000003','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-000003',NULL,'risk-provider-1',ARRAY['missing-predecessor']) THEN RAISE EXCEPTION 'missing durable precondition passed'; END IF;
END $$;
-- A different grant and incident must not replay the already-consumed
-- canonical proposal/step. The intent uniqueness is deliberately independent
-- of grant identity.
SELECT public.production_capability_register_authorization('auth-2', '00000000-0000-0000-0000-000000000011', 'proposal-1', 'step-1', 'provider_stop', public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb), 'agent-1', NULL, '{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb);
DO $$
DECLARE gid uuid := '00000000-0000-0000-0000-000000000012'; issued timestamptz; expires timestamptz; sig bytea;
BEGIN
  issued := clock_timestamp() - interval '1 second'; expires := clock_timestamp() + interval '30 seconds';
  sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000011','proposal-1','step-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','','auth-2'),'UTF8'),repeat('x',32)::bytea);
  IF NOT public.production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000011','proposal-1','step-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',issued,expires,'issuer1',sig,NULL,'auth-2') THEN RAISE EXCEPTION 'cross-grant issue failed'; END IF;
END $$;
SELECT public.production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000013','00000000-0000-0000-0000-000000000012','agent-1',clock_timestamp()+interval '10 seconds');
DO $$
BEGIN
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000014','00000000-0000-0000-0000-000000000012','00000000-0000-0000-0000-000000000013','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-cross-grant',NULL,'risk-provider-1',ARRAY[]::text[]) THEN RAISE EXCEPTION 'cross-grant canonical replay passed'; END IF;
END $$;
SELECT public.production_capability_register_execution_source('source-broker','ES 12-26','SIM101','broker_close_order',1,'order-broker','short');
SELECT public.production_capability_record_preconditions('proposal-broker','step-broker','agent-1',ARRAY[]::text[],'evidence-broker',clock_timestamp(),'source-broker',1,'SIM101','ES 12-26','order-broker','short');
DO $$
BEGIN
  IF public.production_capability_record_preconditions('proposal-broker','step-broker','agent-1',ARRAY[]::text[],'evidence-broker-mismatch',clock_timestamp(),'source-broker',1,'OTHER-ACCOUNT','ES 12-26','order-broker','short') THEN
    RAISE EXCEPTION 'substituted source account precondition passed';
  END IF;
END $$;
SELECT public.production_capability_register_authorization('auth-broker', '00000000-0000-0000-0000-000000000021', 'proposal-broker', 'step-broker', 'broker_close_order', public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb), 'agent-1', 'source-broker', '{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb);
DO $$
BEGIN
  IF public.production_capability_register_authorization('auth-broker-substitution', '00000000-0000-0000-0000-000000000025', 'proposal-broker-substitution', 'step-broker-substitution', 'broker_close_order', public.production_capability_scope_digest('{"host":null,"account_id":"OTHER-ACCOUNT","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb), 'agent-1', 'source-broker', '{"host":null,"account_id":"OTHER-ACCOUNT","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb) THEN
    RAISE EXCEPTION 'substituted source account authorization passed';
  END IF;
END $$;
DO $$
DECLARE gid uuid := '00000000-0000-0000-0000-000000000022'; issued timestamptz; expires timestamptz; sig bytea;
BEGIN
  issued := clock_timestamp() - interval '1 second'; expires := clock_timestamp() + interval '30 seconds';
  sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000021','proposal-broker','step-broker','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','source-broker','auth-broker'),'UTF8'),repeat('x',32)::bytea);
  IF NOT public.production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000021','proposal-broker','step-broker','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'agent-1',issued,expires,'issuer1',sig,'source-broker','auth-broker') THEN RAISE EXCEPTION 'broker grant issue failed'; END IF;
END $$;
SELECT public.production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000023','00000000-0000-0000-0000-000000000022','agent-1',clock_timestamp()+interval '10 seconds');
INSERT INTO public.production_capability_risk_attestations(
  risk_attestation_id, incident_id, grant_id, lease_id, owner_id, scope_digest,
  source_intent_id, market_window_open, firm_risk_approved,
  copier_coverage_confirmed, slippage_within_limit, flatness_confirmed,
  working_orders_clear, position_quantity, position_side, working_order_count,
  observed_at, issuer_id, signature
) VALUES (
  'risk-broker', '00000000-0000-0000-0000-000000000021',
  '00000000-0000-0000-0000-000000000022', '00000000-0000-0000-0000-000000000023',
  'agent-1', public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),
  'source-broker', true, true, true, true, true, true, 1, 'short', 0, clock_timestamp(), 'issuer1', repeat('x',32)::bytea
);
DO $$
BEGIN
  IF public.production_capability_consume_intent('00000000-0000-0000-0000-000000000009','00000000-0000-0000-0000-000000000022','00000000-0000-0000-0000-000000000023','agent-1','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"OTHER-ACCOUNT","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'replay-key-broker-source-mismatch','source-broker','risk-broker',ARRAY[]::text[]) THEN RAISE EXCEPTION 'source substitution consume passed'; END IF;
END $$;
SELECT public.production_capability_record_preconditions('proposal-broker','step-broker','agent-1',ARRAY[]::text[],'evidence-broker-final',clock_timestamp(),'source-broker',1,'SIM101','ES 12-26','order-broker','short');
DO $$
BEGIN
  IF NOT public.production_capability_consume_intent('00000000-0000-0000-0000-000000000024','00000000-0000-0000-0000-000000000022','00000000-0000-0000-0000-000000000023','agent-1','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'replay-key-broker-01','source-broker','risk-broker',ARRAY[]::text[]) THEN RAISE EXCEPTION 'broker consume failed'; END IF;
END $$;
DO $$
DECLARE broker_claim_id uuid;
BEGIN
  broker_claim_id := public.production_capability_execution_fence('00000000-0000-0000-0000-000000000024','00000000-0000-0000-0000-000000000022','00000000-0000-0000-0000-000000000023','agent-1','broker_close_order',public.production_capability_scope_digest('{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb),'replay-key-broker-01','source-broker','risk-broker',ARRAY[]::text[]);
  IF broker_claim_id IS NULL THEN RAISE EXCEPTION 'broker execution fence failed'; END IF;
END $$;
DO $$
DECLARE broker_receipt_id text; broker_claim_id uuid; broker_scope jsonb := '{"host":null,"account_id":"SIM101","instrument":"ES 12-26","order_id":"order-broker","copier_id":null,"quantity":1,"feed":null,"side":null,"provider":null}'::jsonb; pre_observed_at timestamptz;
BEGIN
  SELECT execution_claim_id INTO broker_claim_id FROM public.production_capability_intents WHERE intent_id = '00000000-0000-0000-0000-000000000024';
  SELECT consumed_at - interval '1 second' INTO pre_observed_at FROM public.production_capability_intents WHERE intent_id = '00000000-0000-0000-0000-000000000024';
  broker_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(convert_to('ralph:production-capability:v1|00000000-0000-0000-0000-000000000021|replay-key-broker-01|success||broker-obs-pre','UTF8')),'hex');
  IF public.production_capability_record_receipt(broker_receipt_id,'00000000-0000-0000-0000-000000000024',broker_claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(broker_scope),'observed_scope',broker_scope,'observation_id','broker-obs-pre','observed_at',pre_observed_at,'flat_after_action',true,'postcondition','broker_order_closed')) THEN RAISE EXCEPTION 'pre-action receipt passed'; END IF;
  broker_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(convert_to('ralph:production-capability:v1|00000000-0000-0000-0000-000000000021|replay-key-broker-01|success||broker-obs-false','UTF8')),'hex');
  IF public.production_capability_record_receipt(broker_receipt_id,'00000000-0000-0000-0000-000000000024',broker_claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(broker_scope),'observed_scope',broker_scope,'observation_id','broker-obs-false','observed_at',clock_timestamp(),'flat_after_action',false,'postcondition','broker_order_closed')) THEN RAISE EXCEPTION 'broker non-flat receipt passed'; END IF;
  broker_receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(convert_to('ralph:production-capability:v1|00000000-0000-0000-0000-000000000021|replay-key-broker-01|unknown|reconciliation_manual_review','UTF8')),'hex');
  IF NOT public.production_capability_record_receipt(broker_receipt_id,'00000000-0000-0000-0000-000000000024',broker_claim_id,'agent-1','unknown','reconciliation_manual_review',NULL) THEN RAISE EXCEPTION 'reconciliation UNKNOWN receipt failed'; END IF;
END $$;
DO $$
DECLARE receipt_id text; claim_id uuid; provider_scope jsonb := '{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb;
BEGIN
  SELECT execution_claim_id INTO claim_id FROM public.production_capability_intents WHERE intent_id = '00000000-0000-0000-0000-000000000004';
  receipt_id := 'ralph:production-capability:v1:' || encode(public.production_capability_crypto_digest(convert_to('ralph:production-capability:v1|00000000-0000-0000-0000-000000000001|replay-key-000001|success||obs-1','UTF8')),'hex');
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',gen_random_uuid(),'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',provider_scope,'observation_id','obs-1','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'same-owner wrong claim ID completed receipt'; END IF;
  IF NOT public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',provider_scope,'observation_id','obs-1','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'structured receipt failed'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',provider_scope,'observation_id','obs-different','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'observation identity was not bound'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success','not-null',jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',provider_scope,'observation_id','obs-detail','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'success detail code passed'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',jsonb_build_object('host','nt-02','account_id',NULL,'instrument',NULL,'order_id',NULL,'copier_id',NULL,'quantity',NULL,'feed',NULL,'side',NULL,'provider','ninjatrader'),'observation_id','obs-2','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'scope mismatch passed'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observed_scope',provider_scope,'observation_id','bad id','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'malformed observation passed'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','success',NULL,jsonb_build_object('scope_digest',public.production_capability_scope_digest(provider_scope),'observation_id','obs-3','observed_at',clock_timestamp(),'flat_after_action',true,'postcondition','provider_stopped')) THEN RAISE EXCEPTION 'incomplete observation passed'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','failure',NULL,NULL) THEN RAISE EXCEPTION 'failure receipt passed after consume'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','denied',NULL,NULL) THEN RAISE EXCEPTION 'denied receipt passed after consume'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','capability_unavailable',NULL,NULL) THEN RAISE EXCEPTION 'unavailable receipt passed after consume'; END IF;
  IF public.production_capability_record_receipt(receipt_id,'00000000-0000-0000-0000-000000000004',claim_id,'agent-1','unknown',NULL,NULL) THEN RAISE EXCEPTION 'unknown without reconciliation reason passed'; END IF;
END $$;
SQL

[[ "$(scalar "$DB" "SELECT observation->>'observation_id' FROM public.production_capability_receipts")" == "obs-1" ]]
# Compare the SQL UNKNOWN receipt identity with the Python canonical vector,
# including the intentional omission of an observation suffix.
python_unknown_receipt_id="$(PYTHONPATH="$ROOT/scripts" python3 - <<'PY'
from incident_operational_capability import CapabilityResult, _receipt_id

print(_receipt_id(
    "00000000-0000-0000-0000-000000000021",
    "replay-key-broker-01",
    CapabilityResult.UNKNOWN,
    "reconciliation_manual_review",
))
PY
)"
sql_unknown_receipt_id="$(scalar "$DB" "SELECT receipt_id FROM public.production_capability_receipts WHERE intent_id='00000000-0000-0000-0000-000000000024'")"
[[ "$python_unknown_receipt_id" == "$sql_unknown_receipt_id" ]]
[[ "$(scalar "$DB" "SELECT count(*) FROM public.production_capability_receipt_outbox WHERE intent_id='00000000-0000-0000-0000-000000000004'")" == "1" ]]
[[ "$(scalar "$DB" "SELECT count(*) FROM public.production_capability_receipt_outbox WHERE intent_id='00000000-0000-0000-0000-000000000024'")" == "1" ]]
[[ "$(scalar "$DB" "SELECT has_schema_privilege('ralph_app','public','CREATE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT has_function_privilege('ralph_production_capability','public.production_capability_revoke_grant(uuid,text)','EXECUTE')")" == "f" ]]
[[ "$(scalar "$DB" "SELECT has_function_privilege('ralph_production_capability','public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb)','EXECUTE')")" == "f" ]]
[[ "$(scalar "$DB" "SELECT has_function_privilege('ralph_production_executor','public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb)','EXECUTE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT has_function_privilege('ralph_production_capability','public.production_capability_verify_preconditions(text,text,text,text)','EXECUTE') AND has_function_privilege('ralph_production_capability','public.production_capability_issue_grant(uuid,uuid,text,text,text,text,text,timestamptz,timestamptz,text,bytea,text,text)','EXECUTE') AND has_function_privilege('ralph_production_capability','public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text,text[])','EXECUTE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT NOT has_function_privilege('ralph_production_capability','public.production_capability_register_execution_source(text,text,text,text,bigint,text,text)','EXECUTE') AND NOT has_function_privilege('ralph_production_capability','public.production_capability_register_risk_attestation(text,uuid,uuid,uuid,text,text,text,boolean,boolean,boolean,boolean,boolean,boolean,integer,text,integer,timestamptz,text,bytea)','EXECUTE') AND NOT has_function_privilege('ralph_production_capability','public.production_capability_risk_is_current(text,uuid,uuid,uuid,text,text,text,text,jsonb)','EXECUTE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT NOT EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN ('production_capability_consume_intent','production_capability_execution_fence','production_capability_record_receipt','production_capability_risk_is_current') AND pg_get_function_identity_arguments(oid) IN ('uuid, uuid, uuid, text, text, text, text, text, text[]','text, uuid, text, text, text, jsonb','text, uuid, uuid, uuid, text, text, text, text'))")" == "t" ]]
[[ "$(scalar "$DB" "SELECT NOT has_function_privilege('ralph_production_executor','public.production_capability_consume_intent(uuid,uuid,uuid,text,text,text,text,text,text,text[])','EXECUTE') AND NOT has_function_privilege('ralph_production_executor','public.production_capability_revoke_grant(uuid,text)','EXECUTE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT has_schema_privilege('ralph_app','public','CREATE')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT rolsuper FROM pg_roles WHERE rolname='ralph'")" == "f" ]]
[[ "$(scalar "$DB" "SELECT NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls FROM pg_roles WHERE rolname='ralph'")" == "t" ]]
[[ "$(scalar "$DB" "SELECT NOT EXISTS (SELECT 1 FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba WHERE d.datname='ralph' AND r.rolname='ralph')")" == "t" ]]
# Runtime ralph has no direct consume privilege; this must fail before the
# guarded routine can inspect even deliberately null arguments.
if docker exec -i -e PGPASSWORD=runtime-password "$CONTAINER" psql -X -U ralph -d "$DB" -v ON_ERROR_STOP=1 -c "SELECT public.production_capability_consume_intent(NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL)" >/dev/null 2>&1; then
  printf 'runtime role directly consumed an intent\n' >&2
  exit 1
fi

# The pre-flight must reject every pre-existing role-boundary drift before DDL.
for mode in membership direct_acl owner column_acl; do
  if [[ "$mode" == membership ]]; then
    TEST_DB="capability_${mode}_$$"
    docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $TEST_DB OWNER postgres" >/dev/null
    # The capability role already exists from the clean migration; only add a
    # hostile membership, which must make the next migration fail closed.
    docker exec "$CONTAINER" psql -X -U postgres -d "$TEST_DB" -v ON_ERROR_STOP=1 -c "CREATE ROLE capability_attacker NOLOGIN; GRANT ralph_production_capability TO capability_attacker;" >/dev/null
  elif [[ "$mode" == owner ]]; then
    TEST_DB="$DB"
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c "CREATE TABLE preexisting_owner(id integer); ALTER TABLE preexisting_owner OWNER TO ralph_production_capability;" >/dev/null
  elif [[ "$mode" == column_acl ]]; then
    TEST_DB="$DB"
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c "CREATE TABLE preexisting_column_acl(id integer, secret text); GRANT SELECT(secret) ON preexisting_column_acl TO ralph_production_capability;" >/dev/null
  else
    TEST_DB="$DB"
    # The capability role already exists; add a direct object ACL that violates
    # the boundary and verify the pre-flight rejects it before any DDL.
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c "CREATE TABLE preexisting_acl(id integer); GRANT SELECT ON preexisting_acl TO ralph_production_capability;" >/dev/null
  fi
  if docker exec -i "$CONTAINER" psql -X -U postgres -d "$TEST_DB" -v ON_ERROR_STOP=1 -v expected_database="$TEST_DB" -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
    printf 'pre-existing %s boundary unexpectedly passed\n' "$mode" >&2
    exit 1
  fi
  if [[ "$mode" == membership ]]; then
    docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE $TEST_DB" >/dev/null
    docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'REVOKE ralph_production_capability FROM capability_attacker; DROP ROLE capability_attacker;' >/dev/null
  elif [[ "$mode" == owner ]]; then
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c 'ALTER TABLE preexisting_owner OWNER TO postgres; DROP TABLE preexisting_owner;' >/dev/null
  elif [[ "$mode" == column_acl ]]; then
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c 'REVOKE SELECT(secret) ON preexisting_column_acl FROM ralph_production_capability; DROP TABLE preexisting_column_acl;' >/dev/null
  else
    docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c 'REVOKE SELECT ON preexisting_acl FROM ralph_production_capability; DROP TABLE preexisting_acl;' >/dev/null
  fi
done

# The runtime role must not be able to SET ROLE into the trusted owner or a
# privileged role, even when the membership is transitive. Failed migrations
# must leave those memberships untouched rather than silently normalizing them.
TEST_DB="runtime_membership_$$"
BRIDGE="runtime_membership_bridge_$$"
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $TEST_DB OWNER postgres" >/dev/null
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE $BRIDGE NOLOGIN" >/dev/null
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'GRANT postgres TO ralph' >/dev/null
# Supplying a harmless alias must not bypass validation of canonical ralph's
# hostile membership closure.
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$TEST_DB" -v ON_ERROR_STOP=1 -v expected_database="$TEST_DB" -v capability_owner_role=postgres -v runtime_role="$BRIDGE" < "$MIGRATION" >/dev/null 2>&1; then
  printf 'caller-supplied runtime-role alias unexpectedly passed\n' >&2
  exit 1
fi
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$TEST_DB" -v ON_ERROR_STOP=1 -v expected_database="$TEST_DB" -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'direct runtime-to-owner membership unexpectedly passed\n' >&2
  exit 1
fi
[[ "$(scalar "$DB" "SELECT count(*) FROM pg_auth_members m JOIN pg_roles member_role ON member_role.oid = m.member JOIN pg_roles target_role ON target_role.oid = m.roleid WHERE member_role.rolname='ralph' AND target_role.rolname='postgres'")" == "1" ]]
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'REVOKE postgres FROM ralph' >/dev/null
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "GRANT postgres TO $BRIDGE; GRANT $BRIDGE TO ralph" >/dev/null
if docker exec -i "$CONTAINER" psql -X -U postgres -d "$TEST_DB" -v ON_ERROR_STOP=1 -v expected_database="$TEST_DB" -v capability_owner_role=postgres -v runtime_role=ralph < "$MIGRATION" >/dev/null 2>&1; then
  printf 'transitive runtime-to-owner membership unexpectedly passed\n' >&2
  exit 1
fi
[[ "$(scalar "$DB" "WITH RECURSIVE reachable(role_oid) AS (SELECT oid FROM pg_roles WHERE rolname='ralph' UNION SELECT m.roleid FROM pg_auth_members m JOIN reachable r ON r.role_oid=m.member) SELECT count(*) FROM reachable JOIN pg_roles target_role ON target_role.oid=reachable.role_oid WHERE target_role.rolname='postgres'")" == "1" ]]
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "REVOKE $BRIDGE FROM ralph; REVOKE postgres FROM $BRIDGE; DROP ROLE $BRIDGE" >/dev/null
docker exec "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE $TEST_DB" >/dev/null

# Two independent callers race to claim one fresh intent. The row lock plus
# pending-to-claimed transition must yield exactly one successful fence.
psql_owner "$DB" <<'SQL' >/dev/null
SELECT public.production_capability_record_preconditions('proposal-concurrent','step-concurrent','agent-1',ARRAY[]::text[],'evidence-concurrent',clock_timestamp(),NULL,NULL,NULL,NULL,NULL,NULL);
SELECT public.production_capability_register_authorization('auth-concurrent', '00000000-0000-0000-0000-000000000061', 'proposal-concurrent', 'step-concurrent', 'provider_stop', public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb), 'agent-1', NULL, '{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb);
DO $$
DECLARE gid uuid := '00000000-0000-0000-0000-000000000062'; issued timestamptz; expires timestamptz; sig bytea;
BEGIN
  issued := clock_timestamp() - interval '1 second'; expires := clock_timestamp() + interval '30 seconds';
  sig := public.production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000061','proposal-concurrent','step-concurrent','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','','auth-concurrent'),'UTF8'),repeat('x',32)::bytea);
  IF NOT public.production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000061','proposal-concurrent','step-concurrent','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'agent-1',issued,expires,'issuer1',sig,NULL,'auth-concurrent') THEN RAISE EXCEPTION 'concurrent grant issue failed'; END IF;
END $$;
SELECT public.production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000063','00000000-0000-0000-0000-000000000062','agent-1',clock_timestamp()+interval '10 seconds');
INSERT INTO public.production_capability_risk_attestations(
  risk_attestation_id, incident_id, grant_id, lease_id, owner_id, scope_digest,
  source_intent_id, market_window_open, firm_risk_approved,
  copier_coverage_confirmed, slippage_within_limit, flatness_confirmed,
  working_orders_clear, position_quantity, position_side, working_order_count,
  observed_at, issuer_id, signature
) VALUES (
  'risk-concurrent', '00000000-0000-0000-0000-000000000061',
  '00000000-0000-0000-0000-000000000062', '00000000-0000-0000-0000-000000000063',
  'agent-1', public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),
  NULL, true, true, true, true, true, true, NULL, NULL, 0, clock_timestamp(), 'issuer1', repeat('x',32)::bytea
);
SELECT public.production_capability_consume_intent('00000000-0000-0000-0000-000000000064','00000000-0000-0000-0000-000000000062','00000000-0000-0000-0000-000000000063','agent-1','provider_stop',public.production_capability_scope_digest('{"host":"nt-01","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),'replay-key-concurrent',NULL,'risk-concurrent',ARRAY[]::text[]);
SQL
CLAIM_ONE="$(mktemp)"
CLAIM_TWO="$(mktemp)"
docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -Atqc "SELECT public.production_capability_execution_fence('00000000-0000-0000-0000-000000000064','00000000-0000-0000-0000-000000000062','00000000-0000-0000-0000-000000000063','agent-1','provider_stop',public.production_capability_scope_digest('{\"host\":\"nt-01\",\"account_id\":null,\"instrument\":null,\"order_id\":null,\"copier_id\":null,\"quantity\":null,\"feed\":null,\"side\":null,\"provider\":\"ninjatrader\"}'::jsonb),'replay-key-concurrent',NULL,'risk-concurrent',ARRAY[]::text[]);" >"$CLAIM_ONE" 2>&1 &
CLAIM_PID_ONE=$!
docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -Atqc "SELECT public.production_capability_execution_fence('00000000-0000-0000-0000-000000000064','00000000-0000-0000-0000-000000000062','00000000-0000-0000-0000-000000000063','agent-1','provider_stop',public.production_capability_scope_digest('{\"host\":\"nt-01\",\"account_id\":null,\"instrument\":null,\"order_id\":null,\"copier_id\":null,\"quantity\":null,\"feed\":null,\"side\":null,\"provider\":\"ninjatrader\"}'::jsonb),'replay-key-concurrent',NULL,'risk-concurrent',ARRAY[]::text[]);" >"$CLAIM_TWO" 2>&1 &
CLAIM_PID_TWO=$!
wait "$CLAIM_PID_ONE"
wait "$CLAIM_PID_TWO"
claim_one="$(tr -d '[:space:]' < "$CLAIM_ONE")"
claim_two="$(tr -d '[:space:]' < "$CLAIM_TWO")"
true_count=0
if [[ "$claim_one" =~ ^[0-9a-f-]{36}$ ]]; then true_count=$((true_count + 1)); fi
if [[ "$claim_two" =~ ^[0-9a-f-]{36}$ ]]; then true_count=$((true_count + 1)); fi
[[ "$true_count" == "1" ]]
[[ "$(scalar "$DB" "SELECT execution_state FROM public.production_capability_intents WHERE intent_id='00000000-0000-0000-0000-000000000064'")" == "claimed" ]]
# A fresh claim is still within the adapter liveness window and cannot be
# converted to UNKNOWN while its executor may simply be paused.
[[ "$(scalar "$DB" "SELECT public.production_capability_recover_execution_claim('00000000-0000-0000-0000-000000000064','agent-1')")" == "f" ]]
[[ "$(scalar "$DB" "SELECT execution_state FROM public.production_capability_intents WHERE intent_id='00000000-0000-0000-0000-000000000064'")" == "claimed" ]]
# Backdate only the claim timestamp in this disposable fixture. Production
# writes cannot do this because the transition trigger rejects claim-field
# mutation; this makes the stale-age behavior test fast and deterministic.
docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 -c "BEGIN; ALTER TABLE public.production_capability_intents DISABLE TRIGGER production_capability_intents_no_transition; UPDATE public.production_capability_intents SET execution_claimed_at = clock_timestamp() - interval '31 seconds' WHERE intent_id='00000000-0000-0000-0000-000000000064'; ALTER TABLE public.production_capability_intents ENABLE TRIGGER production_capability_intents_no_transition; COMMIT;" >/dev/null
[[ "$(scalar "$DB" "SELECT public.production_capability_recover_execution_claim('00000000-0000-0000-0000-000000000064','agent-1')")" == "t" ]]
[[ "$(scalar "$DB" "SELECT execution_state FROM public.production_capability_intents WHERE intent_id='00000000-0000-0000-0000-000000000064'")" == "completed" ]]
[[ "$(scalar "$DB" "SELECT result || ':' || detail_code FROM public.production_capability_receipts WHERE intent_id='00000000-0000-0000-0000-000000000064'")" == "unknown:reconciliation_execution_claim_recovered" ]]
rm -f "$CLAIM_ONE" "$CLAIM_TWO"

printf 'production capability PostgreSQL behavior contract passed\n'
