#!/usr/bin/env bash
# Real PostgreSQL integration test for #1617's durable copier observation store.
# Uses an ephemeral postgres:16 container only; never targets a host database.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C="ralph1617_copier_observation_$$"
PW='copier_admin_pw'
CAP_PW='copier_capability_pw'
CAP_LOGIN_PW='copier_capability_login_pw'
DB='copier_observation_test'
cleanup() { docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; exit 1; }
pass() { echo "PASS: $1"; }

command -v docker >/dev/null || { echo 'SKIP: docker unavailable'; exit 0; }
docker run -d --rm --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null || fail 'postgres container'
for _ in $(seq 1 60); do
  docker exec "$C" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$C" pg_isready -U postgres >/dev/null 2>&1 || fail 'postgres never became ready'

admin() { docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -v ON_ERROR_STOP=1 -U postgres -d "$DB" "$@"; }
cap() { docker exec -e PGPASSWORD="$CAP_LOGIN_PW" -e PGOPTIONS='-c role=ralph_production_capability' -i "$C" psql -X -v ON_ERROR_STOP=1 -U ralph_capability_login -d "$DB" "$@"; }
runtime() { docker exec -e PGPASSWORD=ralph_test_pw -i "$C" psql -X -v ON_ERROR_STOP=1 -U ralph -d "$DB" "$@"; }
scalar() { admin -Atq -c "$1"; }

docker exec -e PGPASSWORD="$PW" "$C" psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -c "CREATE DATABASE $DB" >/dev/null
docker exec -e PGPASSWORD="$PW" "$C" psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -c "CREATE ROLE ralph LOGIN PASSWORD 'ralph_test_pw'" >/dev/null

# Apply the reviewed production capability baseline exactly as production does,
# then apply this migration. The capability login is enabled only in this
# disposable fixture; production provisioning keeps it NOLOGIN.
admin -v expected_database="$DB" -v capability_owner_role=postgres -v runtime_role=ralph \
  < "$ROOT/scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-09-10_copier_observation_store.sql" >/dev/null
# The migration is intentionally rerun before any fixture rows are inserted;
# additive production migrations must be safe after an interrupted/duplicate
# operator invocation.
admin < "$ROOT/scripts/migrate_2026-09-10_copier_observation_store.sql" >/dev/null
# Keep the integration fixture on the same narrowly reserved route as the
# production guard. Both forward migrations must be safe to rerun.
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-29_1617_exact_copier_repair_scope.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_observation_key_execution_lock.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_observation_key_execution_lock.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_terminal_receipt_v2.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_terminal_receipt_v2.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_native_capture_v1.sql" >/dev/null
admin -v expected_database="$DB" < "$ROOT/scripts/migrate_2026-09-30_1617_native_capture_v1.sql" >/dev/null
admin -c "CREATE ROLE ralph_capability_login LOGIN PASSWORD '$CAP_LOGIN_PW'; GRANT ralph_production_capability TO ralph_capability_login;" >/dev/null
admin -c "INSERT INTO public.production_capability_copier_observer_keys(key_id,observer_id,observer_host,observer_session_id,secret) VALUES ('observer-key-1','observer-a','host-a','session-a',decode(repeat('11',32),'hex'));" >/dev/null

[[ "$(cap -Atq -c "SELECT session_user || ':' || current_user || ':' || pg_has_role(session_user, 'ralph_production_capability', 'member');")" == 'ralph_capability_login:ralph_production_capability:true' ]] || fail 'NOLOGIN capability member SET ROLE shape'
pass 'NOLOGIN capability role is reached through a login member'

COPIER='test-only:1617:SimRalph-test:ES:SimRalph-147'
SCOPE="{\"host\":\"nt-windows\",\"account_id\":\"SimRalph-147\",\"instrument\":\"ES 12-26\",\"order_id\":null,\"copier_id\":\"$COPIER\",\"quantity\":null,\"feed\":null,\"side\":null,\"provider\":null}"
admin >/dev/null <<SQL
-- Fixture-only seed: use replica mode to avoid manufacturing unrelated grant,
-- lease, risk and precondition rows. The new claim function still validates
-- every exact intent field it consumes.
SET session_replication_role = replica;
INSERT INTO public.production_capability_issuer_config(issuer_id,issuer_secret)
 VALUES ('issuer-1',decode(repeat('22',32),'hex'));
INSERT INTO public.production_capability_grants(
 grant_id,incident_id,proposal_idempotency_key,step_idempotency_key,operation,
 scope_digest,scope,owner_id,issued_at,expires_at,issuer_id,authority_decision_idempotency_key,signature
) VALUES (
 '22222222-2222-2222-2222-222222222222','44444444-4444-4444-4444-444444444444',
 'proposal-1','step-1','copier_repair',public.production_capability_scope_digest('$SCOPE'::jsonb),
 '$SCOPE'::jsonb,'owner-1',clock_timestamp()-interval '1 second',clock_timestamp()+interval '5 minutes',
 'issuer-1','auth-1',decode(repeat('44',32),'hex'));
INSERT INTO public.production_capability_leases(
 lease_id,grant_id,incident_id,owner_id,acquired_at,expires_at
) VALUES (
 '33333333-3333-3333-3333-333333333333','22222222-2222-2222-2222-222222222222',
 '44444444-4444-4444-4444-444444444444','owner-1',clock_timestamp()-interval '1 second',clock_timestamp()+interval '4 minutes'
);
INSERT INTO public.production_capability_risk_attestations(
 risk_attestation_id,incident_id,grant_id,lease_id,owner_id,scope_digest,source_intent_id,
 market_window_open,firm_risk_approved,copier_coverage_confirmed,slippage_within_limit,
 flatness_confirmed,working_orders_clear,position_quantity,position_side,working_order_count,
 observed_at,issuer_id,signature
) VALUES
 ('risk-1','44444444-4444-4444-4444-444444444444','22222222-2222-2222-2222-222222222222',
  '33333333-3333-3333-3333-333333333333','owner-1',public.production_capability_scope_digest('$SCOPE'::jsonb),NULL,
  true,true,true,true,true,true,NULL,NULL,0,clock_timestamp(),'issuer-1',decode(repeat('33',32),'hex'));
INSERT INTO public.production_capability_intents(
 intent_id,grant_id,lease_id,incident_id,owner_id,proposal_idempotency_key,
 step_idempotency_key,risk_attestation_id,replay_key,required_predecessor_keys,
 precondition_version_id,operation,scope_digest,scope,execution_state,
 execution_claim_id,execution_claimed_at,execution_claim_owner
) VALUES (
 '11111111-1111-1111-1111-111111111111','22222222-2222-2222-2222-222222222222',
 '33333333-3333-3333-3333-333333333333','44444444-4444-4444-4444-444444444444',
 'owner-1','proposal-1','step-1','risk-1','replay-key-0000001','{}',1,
 'copier_repair',public.production_capability_scope_digest('$SCOPE'::jsonb),
 '$SCOPE'::jsonb,'claimed','55555555-5555-5555-5555-555555555555',
 clock_timestamp(),'owner-1'
);
INSERT INTO public.production_capability_receipt_outbox(intent_id,replay_key)
 VALUES ('11111111-1111-1111-1111-111111111111','replay-key-0000001');
INSERT INTO public.production_capability_intents(
 intent_id,grant_id,lease_id,incident_id,owner_id,proposal_idempotency_key,
 step_idempotency_key,risk_attestation_id,replay_key,required_predecessor_keys,
 precondition_version_id,operation,scope_digest,scope,execution_state,
 execution_claim_id,execution_claimed_at,execution_claim_owner
) VALUES (
 '66666666-6666-6666-6666-666666666666','77777777-7777-7777-7777-777777777777',
 '88888888-8888-8888-8888-888888888888','99999999-9999-9999-9999-999999999999',
 'owner-2','proposal-2','step-2','risk-2','replay-key-0000002','{}',1,
 'copier_repair',public.production_capability_scope_digest('$SCOPE'::jsonb),
 '$SCOPE'::jsonb,'claimed','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
 clock_timestamp(),'owner-2'
);
INSERT INTO public.production_capability_intents(
 intent_id,grant_id,lease_id,incident_id,owner_id,proposal_idempotency_key,
 step_idempotency_key,risk_attestation_id,replay_key,required_predecessor_keys,
 precondition_version_id,operation,scope_digest,scope,execution_state,
 execution_claim_id,execution_claimed_at,execution_claim_owner
) VALUES (
 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','dddddddd-dddd-dddd-dddd-dddddddddddd',
 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee','ffffffff-ffff-ffff-ffff-ffffffffffff',
 'owner-3','proposal-3','step-3','risk-3','replay-key-0000003','{}',1,
 'copier_repair',public.production_capability_scope_digest('$SCOPE'::jsonb),
 '$SCOPE'::jsonb,'claimed','cccccccc-cccc-cccc-cccc-cccccccccccc',
 clock_timestamp(),'owner-3'
);
SET session_replication_role = origin;
SQL

DIGEST=$(printf 'a%.0s' {1..64})
OBS='obs-123456789'
OBS_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
observer_sig() {
  local claim="$1" intent="$2" obs="$3" replay="$4" observed="$5" digest="${6:-$DIGEST}"
  admin -Atq -c "SELECT encode(public.production_capability_crypto_hmac(format('{\"claim_id\":%s,\"copier_id\":%s,\"desired_topology_digest\":%s,\"durable_intent_id\":%s,\"exclusion_attestation_digest\":%s,\"host\":%s,\"key_id\":%s,\"observation_id\":%s,\"observation_source\":%s,\"observed_at\":%s,\"observer_id\":%s,\"repair_plan_digest\":%s,\"replay_key\":%s,\"session_id\":%s,\"topology_digest\":%s,\"version\":\"copier-observer-receipt-v1\",\"xml_sha256\":null}', to_jsonb('$claim'::text)::text,to_jsonb('$COPIER'::text)::text,to_jsonb('$digest'::text)::text,to_jsonb('$intent'::text)::text,to_jsonb('$digest'::text)::text,to_jsonb('host-a'::text)::text,to_jsonb('observer-key-1'::text)::text,to_jsonb('$obs'::text)::text,to_jsonb('windows_uia'::text)::text,to_jsonb(to_char('$observed'::timestamptz AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"'))::text,to_jsonb('observer-a'::text)::text,to_jsonb('$digest'::text)::text,to_jsonb('$replay'::text)::text,to_jsonb('session-a'::text)::text,to_jsonb('$digest'::text)::text)::bytea,decode(repeat('11',32),'hex')),'hex')"
}
SIG="$(observer_sig claim-a 11111111-1111-1111-1111-111111111111 "$OBS" replay-key-123456 "$OBS_TIME")"
RECORD="SELECT public.production_capability_record_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','$COPIER','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);"
if runtime -c "$RECORD" >/dev/null 2>&1; then
  fail 'untrusted runtime role invoked protected record function'
fi
pass 'untrusted runtime role cannot record observation'
REC_RESULT="$(cap -Atq -c "$RECORD")"
[[ "$REC_RESULT" == t ]] || fail "authenticated observation record ($REC_RESULT)"
pass 'authenticated capability role records observation'

CLAIM="SELECT public.production_capability_claim_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','$COPIER','owner-1','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);"

[[ "$(cap -Atq -c "$CLAIM")" == t ]] || fail 'first claim'
pass 'fresh connection claims exact intent'

# Run immediately after the signed observation is claimed so its hard
# ten-second freshness bound remains meaningful for the lock tests.
REVALIDATE="SELECT public.production_capability_revalidate_copier_execution('11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','owner-1','$OBS');"
admin -c "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == t ]] || fail 'fixture execution fence was not initially valid'
# Re-sign the same disposable fixture observation at the test start, so the
# added multi-second lock timing cases exercise key-wait freshness instead of
# accidentally aging out before the test enters the guard. Replication-role
# bypass is confined to this throwaway database and preserves valid HMAC data.
OBS_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
SIG="$(observer_sig claim-a 11111111-1111-1111-1111-111111111111 "$OBS" replay-key-123456 "$OBS_TIME")"
admin -c "SET session_replication_role=replica; UPDATE public.production_capability_copier_observations SET observed_at='$OBS_TIME'::timestamptz, observer_signature='$SIG' WHERE observation_id='$OBS'; SET session_replication_role=origin" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == t ]] || fail 'refreshed test fixture signature did not revalidate'
PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
env -u PGOPTIONS \
  COPIER_OBSERVER_PG_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=ralph_capability_login password=$CAP_LOGIN_PW" \
  COPIER_OBSERVER_PG_ADMIN_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=postgres password=$PW" \
  python3 -m pytest -q "$ROOT/scripts/__tests__/test_copier_observer_execution_fence_pg.py" || fail 'real PostgreSQL execution-fence concurrency'
pass 'real PostgreSQL fence blocks kill, grant, lease, and observer-key revocations; exception rollback releases locks'

admin -c "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton" >/dev/null
REVAL_RESULT="$(cap -Atq -c "$REVALIDATE")"
[[ "$REVAL_RESULT" == t ]] || { admin -c "SELECT public.production_capability_risk_is_current('risk-1','44444444-4444-4444-4444-444444444444','22222222-2222-2222-2222-222222222222','33333333-3333-3333-3333-333333333333','owner-1',public.production_capability_scope_digest('$SCOPE'::jsonb),NULL,'copier_repair','$SCOPE'::jsonb);"; fail "final execution revalidation ($REVAL_RESULT)"; }
[[ "$(admin -Atq -c "SELECT extract(epoch FROM clock_timestamp() - observed_at) BETWEEN 0 AND 10 FROM public.production_capability_copier_observations WHERE observation_id='$OBS'")" == t ]] || fail 'happy observation was stale before lock test'
pass 'happy observation is fresh before lock test'
admin -c "UPDATE public.production_capability_kill_switch SET is_active=true WHERE singleton" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'kill switch bypassed final execution revalidation'
pass 'final execution fence rechecks claim and kill switch'

# Queue a kill-switch transition ahead of the post-claim guard while the
# authoritative row is locked. The guard must sample after waiting and reject
# the now-active kill switch rather than trust a pre-lock value.
admin -c "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton" >/dev/null
admin >/dev/null 2>&1 <<'SQL' &
BEGIN;
SELECT is_active FROM public.production_capability_kill_switch WHERE singleton FOR UPDATE;
SELECT pg_advisory_xact_lock(1617001);
SELECT pg_sleep(0.5);
COMMIT;
SQL
KILL_LOCKER=$!
# The advisory lock is acquired only after the kill-switch row lock, so this
# poll is a deterministic signal that the row lock is held before the updater
# and revalidation race starts.
LOCK_READY=0
for _ in $(seq 1 40); do
  if admin -Atq -c "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND classid=0 AND objid=1617001 AND granted" | grep -qx 1; then
    LOCK_READY=1
    break
  fi
  sleep 0.05
done
[[ "$LOCK_READY" == 1 ]] || fail 'lock holder did not acquire deterministic synchronization lock'
admin -c "UPDATE public.production_capability_kill_switch SET is_active=true WHERE singleton" >/dev/null &
KILL_UPDATER=$!
UPDATER_BLOCKED=0
for _ in $(seq 1 40); do
  if admin -Atq -c "SELECT 1 FROM pg_stat_activity WHERE state='active' AND wait_event_type='Lock' AND query LIKE '%UPDATE public.production_capability_kill_switch SET is_active=true%'" | grep -qx 1; then
    UPDATER_BLOCKED=1
    break
  fi
  sleep 0.05
done
[[ "$UPDATER_BLOCKED" == 1 ]] || fail 'kill-switch updater was not observed waiting on the locked row'
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'post-claim guard accepted stale kill-switch state after lock wait'
wait "$KILL_UPDATER"; wait "$KILL_LOCKER"
[[ "$(admin -Atq -c "SELECT extract(epoch FROM clock_timestamp() - observed_at) BETWEEN 0 AND 10 FROM public.production_capability_copier_observations WHERE observation_id='$OBS'")" == t ]] || fail 'lock scenario exceeded signed observation freshness window'
pass 'post-claim guard resamples kill switch after lock wait'
# Restore a healthy kill-switch baseline before independent negative checks.
admin -c "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton" >/dev/null
pass 'healthy post-lock kill-switch baseline is restored'

# Force nullable legacy rows in a disposable database and prove the guarded
# revalidation treats every NULL authorization predecessor as a refusal.
admin -c "ALTER TABLE public.production_capability_grants ALTER COLUMN grant_state DROP NOT NULL; UPDATE public.production_capability_grants SET grant_state=NULL WHERE grant_id='22222222-2222-2222-2222-222222222222';" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'NULL grant state was accepted'
admin -c "UPDATE public.production_capability_grants SET grant_state='active' WHERE grant_id='22222222-2222-2222-2222-222222222222'; ALTER TABLE public.production_capability_grants ALTER COLUMN grant_state SET NOT NULL" >/dev/null
admin -c "ALTER TABLE public.production_capability_leases ALTER COLUMN lease_state DROP NOT NULL; UPDATE public.production_capability_leases SET lease_state=NULL WHERE lease_id='33333333-3333-3333-3333-333333333333';" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'NULL lease state was accepted'
admin -c "UPDATE public.production_capability_leases SET lease_state='active' WHERE lease_id='33333333-3333-3333-3333-333333333333'; ALTER TABLE public.production_capability_leases ALTER COLUMN lease_state SET NOT NULL" >/dev/null
pass 'NULL grant and lease predecessors fail closed'

# Exercise owner and execution-claim predicates on a fresh, unclaimed row.
# This block intentionally runs after the lock test so the happy observation
# remains fresh throughout claim and post-lock revalidation assertions.
NEG_OBS='obs-negative-123456'
NEG_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
NEG_SIG="$(observer_sig claim-negative 66666666-6666-6666-6666-666666666666 "$NEG_OBS" replay-negative-1 "$NEG_TIME")"
NEG_RECORD="SELECT public.production_capability_record_copier_observation('$NEG_OBS','66666666-6666-6666-6666-666666666666','$COPIER','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-negative-1','claim-negative','$NEG_SIG',NULL,'$NEG_TIME'::timestamptz);"
[[ "$(cap -Atq -c "$NEG_RECORD")" == t ]] || fail 'negative observation record'
if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('$NEG_OBS','66666666-6666-6666-6666-666666666666','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','$COPIER','spoofed-owner','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-negative-1','claim-negative','$NEG_SIG',NULL,'$NEG_TIME'::timestamptz);" | grep -qx t; then
  fail 'spoofed owner claimed fresh observation'
fi
pass 'spoofed owner is rejected on an unclaimed observation'
if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('$NEG_OBS','66666666-6666-6666-6666-666666666666','55555555-5555-5555-5555-555555555555','$COPIER','owner-2','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-negative-1','claim-negative','$NEG_SIG',NULL,'$NEG_TIME'::timestamptz);" | grep -qx t; then
  fail 'altered execution claim accepted on fresh observation'
fi
pass 'altered execution claim is rejected on an unclaimed observation'

admin -c "UPDATE public.production_capability_grants SET grant_state='revoked',revoked_at=clock_timestamp() WHERE grant_id='22222222-2222-2222-2222-222222222222'" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'revoked grant bypassed final execution fence'
admin -c "UPDATE public.production_capability_grants SET grant_state='active',revoked_at=NULL WHERE grant_id='22222222-2222-2222-2222-222222222222'" >/dev/null
admin -c "UPDATE public.production_capability_leases SET lease_state='expired',released_at=clock_timestamp() WHERE lease_id='33333333-3333-3333-3333-333333333333'" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'expired lease bypassed final execution fence'
admin -c "UPDATE public.production_capability_leases SET lease_state='active',released_at=NULL WHERE lease_id='33333333-3333-3333-3333-333333333333'" >/dev/null
admin -c "UPDATE public.production_capability_copier_observer_keys SET active=false WHERE key_id='observer-key-1'" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'revoked observer key bypassed final execution fence'
admin -c "UPDATE public.production_capability_copier_observer_keys SET active=true WHERE key_id='observer-key-1'" >/dev/null
admin -c "SET session_replication_role=replica; UPDATE public.production_capability_copier_observations SET observed_at=clock_timestamp()-interval '11 seconds' WHERE observation_id='$OBS'; SET session_replication_role=origin" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'stale observation bypassed final execution fence'
admin -c "SET session_replication_role=replica; UPDATE public.production_capability_copier_observations SET observed_at=clock_timestamp() WHERE observation_id='$OBS'; SET session_replication_role=origin" >/dev/null
admin -c "SET session_replication_role=replica; UPDATE public.production_capability_risk_attestations SET observed_at=clock_timestamp()-interval '61 seconds' WHERE risk_attestation_id='risk-1'; SET session_replication_role=origin" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'stale risk bypassed final execution fence'
pass 'grant, lease, observer key, observation, and risk invalidation fail closed'

[[ "$(cap -Atq -c "$CLAIM")" == f ]] || fail 'replay claim was accepted'
pass 'restart/replay claim is rejected'

if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('missing-observation','11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','$COPIER','owner-1','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);" | grep -qx t; then
  fail 'missing observation claimed'
fi
pass 'missing observation fails closed'

# Two independent authenticated sessions race the same one-shot claim. Exactly
# one can insert the immutable claim row.
OBS2='obs-concurrent-123'
OBS2_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
SIG2="$(observer_sig claim-b bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb "$OBS2" replay-key-223456 "$OBS2_TIME")"
RECORD2="SELECT public.production_capability_record_copier_observation('$OBS2','bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','$COPIER','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-223456','claim-b','$SIG2',NULL,'$OBS2_TIME'::timestamptz);"
[[ "$(cap -Atq -c "$RECORD2")" == t ]] || fail 'second observation record'
CLAIM2="SELECT public.production_capability_claim_copier_observation('$OBS2','bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','cccccccc-cccc-cccc-cccc-cccccccccccc','$COPIER','owner-3','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-223456','claim-b','$SIG2',NULL,'$OBS2_TIME'::timestamptz);"
OUT1=$(mktemp); OUT2=$(mktemp)
cap -Atq -c "$CLAIM2" >"$OUT1" & P1=$!
cap -Atq -c "$CLAIM2" >"$OUT2" & P2=$!
wait "$P1"; wait "$P2"
RESULTS="$(cat "$OUT1" "$OUT2" | sort)"; rm -f "$OUT1" "$OUT2"
[[ "$RESULTS" == $'f\nt' ]] || fail "concurrent claim results were not exactly f/t: $RESULTS"
pass 'concurrent sessions permit exactly one claim'

# Expired observations and altered digests never become claimable. An old row
# is rejected at record time; digest alteration is rejected by the database
# check even before a caller could reach a claim.
OLD_TIME="$(date -u -d '11 seconds ago' +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
OLD_INTENT='77777777-7777-7777-7777-777777777777'
OLD_SIG="$(observer_sig claim-c "$OLD_INTENT" obs-expired-123 replay-key-323456 "$OLD_TIME")"
OLDRECORD="SELECT public.production_capability_record_copier_observation('obs-expired-123','$OLD_INTENT','$COPIER','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-323456','claim-c','$OLD_SIG',NULL,'$OLD_TIME'::timestamptz);"
[[ "$(cap -Atq -c "$OLDRECORD")" == f ]] || fail 'expired observation was recorded'
BAD_DIGEST=$(printf 'b%.0s' {1..64})
ALTERED_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
ALTERED_INTENT='88888888-8888-8888-8888-888888888888'
ALTERED_SIG="$(observer_sig claim-d "$ALTERED_INTENT" obs-altered-123 replay-key-423456 "$ALTERED_TIME" "$BAD_DIGEST")"
ALTERED_RECORD="SELECT public.production_capability_record_copier_observation('obs-altered-123','$ALTERED_INTENT','$COPIER','$BAD_DIGEST','$BAD_DIGEST','$BAD_DIGEST','$BAD_DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-423456','claim-d','$ALTERED_SIG',NULL,'$ALTERED_TIME'::timestamptz);"
ALTERED_MISMATCH="${ALTERED_RECORD/obs-altered-123/obs-altered-mismatch-123}"
ALTERED_MISMATCH="${ALTERED_MISMATCH/$BAD_DIGEST/$DIGEST}"
[[ "$(cap -Atq -c "$ALTERED_MISMATCH")" == f ]] || fail 'in-signature altered digest was accepted'
[[ "$(cap -Atq -c "$ALTERED_RECORD")" == t ]] || fail 'authentic altered observation record'
pass 'expired and signed altered observations fail closed'

PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[[ "$PORT" =~ ^[0-9]+$ ]] || fail 'disposable postgres loopback port'
PGOPTIONS='-c role=ralph_production_capability' \
  COPIER_OBSERVER_PG_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=ralph_capability_login password=$CAP_LOGIN_PW" \
  python3 -m pytest -q "$ROOT/scripts/__tests__/test_copier_observer_python_pg.py" || fail 'Python/PostgreSQL HMAC interoperability'
pass 'Python/PostgreSQL HMAC interoperability'

# Refresh only disposable fixture timestamps before exercising the post-action
# terminal path. The v1 signature is recomputed with the fixture test key.
TERM_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
TERM_SIG="$(observer_sig claim-a 11111111-1111-1111-1111-111111111111 "$OBS" replay-key-123456 "$TERM_TIME")"
admin >/dev/null <<SQL
SET session_replication_role = replica;
UPDATE public.production_capability_intents SET execution_claimed_at='$TERM_TIME'::timestamptz WHERE intent_id='11111111-1111-1111-1111-111111111111';
UPDATE public.production_capability_risk_attestations SET observed_at=clock_timestamp() WHERE risk_attestation_id='risk-1';
UPDATE public.production_capability_copier_observations SET observed_at='$TERM_TIME'::timestamptz, observer_signature='$TERM_SIG' WHERE observation_id='$OBS';
SET session_replication_role = origin;
SQL
COPIER_OBSERVER_PG_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=ralph_capability_login password=$CAP_LOGIN_PW" \
  COPIER_OBSERVER_ADMIN_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=postgres password=$PW" \
  python3 -m pytest -q "$ROOT/scripts/__tests__/test_copier_native_capture_pg.py" || fail 'native capture PostgreSQL integration'
pass 'native capture signature, exact claim binding, replay rejection, and key ACL integration'

COPIER_OBSERVER_PG_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=ralph_capability_login password=$CAP_LOGIN_PW" \
  COPIER_OBSERVER_ADMIN_DSN="host=127.0.0.1 port=$PORT dbname=$DB user=postgres password=$PW" \
  python3 -m pytest -q "$ROOT/scripts/__tests__/test_copier_terminal_receipt_pg.py" || fail 'terminal receipt PostgreSQL integration'
pass 'signed post-action receipt, atomic rollback, one-shot concurrency, and ACL integration'

echo 'PASS: copier observation PostgreSQL integration suite'
