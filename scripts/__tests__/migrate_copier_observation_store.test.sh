#!/usr/bin/env bash
# Real PostgreSQL integration test for #1617's durable copier observation store.
# Uses an ephemeral postgres:16 container only; never targets a host database.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
C="ralph1617_copier_observation_$$"
PW='copier_admin_pw'
CAP_PW='copier_capability_pw'
DB='copier_observation_test'
cleanup() { docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; exit 1; }
pass() { echo "PASS: $1"; }

command -v docker >/dev/null || { echo 'SKIP: docker unavailable'; exit 0; }
docker run -d --rm --name "$C" -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null || fail 'postgres container'
for _ in $(seq 1 60); do
  docker exec "$C" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$C" pg_isready -U postgres >/dev/null 2>&1 || fail 'postgres never became ready'

admin() { docker exec -e PGPASSWORD="$PW" -i "$C" psql -X -v ON_ERROR_STOP=1 -U postgres -d "$DB" "$@"; }
cap() { docker exec -e PGPASSWORD="$CAP_PW" -i "$C" psql -X -v ON_ERROR_STOP=1 -U ralph_production_capability -d "$DB" "$@"; }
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
admin -c "ALTER ROLE ralph_production_capability LOGIN PASSWORD '$CAP_PW';" >/dev/null
admin -c "INSERT INTO public.production_capability_copier_observer_keys(key_id,observer_id,observer_host,observer_session_id,secret) VALUES ('observer-key-1','observer-a','host-a','session-a',decode(repeat('11',32),'hex'));" >/dev/null

SCOPE='{"host":null,"account_id":null,"instrument":null,"order_id":null,"copier_id":"copier-a","quantity":null,"feed":null,"side":null,"provider":null}'
admin >/dev/null <<SQL
-- Fixture-only seed: use replica mode to avoid manufacturing unrelated grant,
-- lease, risk and precondition rows. The new claim function still validates
-- every exact intent field it consumes.
SET session_replication_role = replica;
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
SET session_replication_role = origin;
SQL

DIGEST=$(printf 'a%.0s' {1..64})
OBS='obs-123456789'
OBS_TIME="$(date -u +'%Y-%m-%dT%H:%M:%S.%6N+00:00')"
SIG=$(admin -Atq -c "SELECT encode(public.production_capability_crypto_hmac(format('{\"claim_id\":%s,\"copier_id\":%s,\"durable_intent_id\":%s,\"host\":%s,\"key_id\":%s,\"observation_id\":%s,\"observed_at\":%s,\"observer_id\":%s,\"replay_key\":%s,\"session_id\":%s,\"topology_digest\":%s,\"version\":\"copier-observer-receipt-v1\",\"xml_sha256\":null}', to_jsonb('claim-a'::text)::text,to_jsonb('copier-a'::text)::text,to_jsonb('11111111-1111-1111-1111-111111111111'::text)::text,to_jsonb('host-a'::text)::text,to_jsonb('observer-key-1'::text)::text,to_jsonb('$OBS'::text)::text,to_jsonb(to_char('$OBS_TIME'::timestamptz AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00'))::text,to_jsonb('observer-a'::text)::text,to_jsonb('replay-key-123456'::text)::text,to_jsonb('session-a'::text)::text,to_jsonb('$DIGEST'::text)::text)::bytea,decode(repeat('11',32),'hex')),'hex')")
RECORD="SELECT public.production_capability_record_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','copier-a','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);"
REC_RESULT="$(cap -Atq -c "$RECORD")"
[[ "$REC_RESULT" == t ]] || fail "authenticated observation record ($REC_RESULT)"
pass 'authenticated capability role records observation'

if runtime -c "$RECORD" >/dev/null 2>&1; then
  fail 'untrusted runtime role invoked protected record function'
fi
pass 'untrusted runtime role cannot record observation'

CLAIM="SELECT public.production_capability_claim_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','copier-a','owner-1','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);"
[[ "$(cap -Atq -c "$CLAIM")" == t ]] || fail 'first claim'
pass 'fresh connection claims exact intent'

REVALIDATE="SELECT public.production_capability_revalidate_copier_execution('11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','owner-1');"
admin -c "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == t ]] || fail 'final execution revalidation'
admin -c "UPDATE public.production_capability_kill_switch SET is_active=true WHERE singleton" >/dev/null
[[ "$(cap -Atq -c "$REVALIDATE")" == f ]] || fail 'kill switch bypassed final execution revalidation'
pass 'final execution fence rechecks claim and kill switch'

[[ "$(cap -Atq -c "$CLAIM")" == f ]] || fail 'replay claim was accepted'
pass 'restart/replay claim is rejected'

if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','copier-a','spoofed-owner','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);" | grep -qx t; then
  fail 'spoofed owner claimed observation'
fi
pass 'spoofed owner is rejected'

if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('missing-observation','11111111-1111-1111-1111-111111111111','55555555-5555-5555-5555-555555555555','copier-a','owner-1','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);" | grep -qx t; then
  fail 'missing observation claimed'
fi
pass 'missing observation fails closed'

# A different execution claim cannot reuse the already-consumed observation.
if cap -Atq -c "SELECT public.production_capability_claim_copier_observation('$OBS','11111111-1111-1111-1111-111111111111','66666666-6666-6666-6666-666666666666','copier-a','owner-1','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-123456','claim-a','$SIG',NULL,'$OBS_TIME'::timestamptz);" | grep -qx t; then
  fail 'altered execution claim reused observation'
fi
pass 'altered execution claim is rejected'

# Two independent authenticated sessions race the same one-shot claim. Exactly
# one can insert the immutable claim row.
OBS2='obs-concurrent-123'
SIG2=$(admin -Atq -c "SELECT encode(public.production_capability_crypto_hmac(format('{\"claim_id\":%s,\"copier_id\":%s,\"durable_intent_id\":%s,\"host\":%s,\"key_id\":%s,\"observation_id\":%s,\"observed_at\":%s,\"observer_id\":%s,\"replay_key\":%s,\"session_id\":%s,\"topology_digest\":%s,\"version\":\"copier-observer-receipt-v1\",\"xml_sha256\":null}', to_jsonb('claim-b'::text)::text,to_jsonb('copier-a'::text)::text,to_jsonb('66666666-6666-6666-6666-666666666666'::text)::text,to_jsonb('host-a'::text)::text,to_jsonb('observer-key-1'::text)::text,to_jsonb('$OBS2'::text)::text,to_jsonb(to_char('$OBS_TIME'::timestamptz AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00'))::text,to_jsonb('observer-a'::text)::text,to_jsonb('replay-key-223456'::text)::text,to_jsonb('session-a'::text)::text,to_jsonb('$DIGEST'::text)::text)::bytea,decode(repeat('11',32),'hex')),'hex')")
RECORD2="SELECT public.production_capability_record_copier_observation('$OBS2','66666666-6666-6666-6666-666666666666','copier-a','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-223456','claim-b','$SIG2',NULL,'$OBS_TIME'::timestamptz);"
[[ "$(cap -Atq -c "$RECORD2")" == t ]] || fail 'second observation record'
CLAIM2="SELECT public.production_capability_claim_copier_observation('$OBS2','66666666-6666-6666-6666-666666666666','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa','copier-a','owner-2','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-223456','claim-b','$SIG2',NULL,'$OBS_TIME'::timestamptz);"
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
OLDRECORD="SELECT public.production_capability_record_copier_observation('obs-expired-123','11111111-1111-1111-1111-111111111111','copier-a','$DIGEST','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-323456','claim-c','$SIG',NULL,clock_timestamp()-interval '11 seconds');"
[[ "$(cap -Atq -c "$OLDRECORD")" == f ]] || fail 'expired observation was recorded'
[[ "$(cap -Atq -c "SELECT public.production_capability_record_copier_observation('obs-altered-123','11111111-1111-1111-1111-111111111111','copier-a','bad','$DIGEST','$DIGEST','$DIGEST','windows_uia','observer-key-1','observer-a','host-a','session-a','replay-key-423456','claim-d','$SIG',NULL,clock_timestamp());")" == f ]] || fail 'altered digest was accepted'
pass 'expired and altered observations fail closed'

echo 'PASS: copier observation PostgreSQL integration suite'
