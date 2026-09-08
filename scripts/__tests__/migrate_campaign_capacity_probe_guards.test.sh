#!/usr/bin/env bash
# Disposable PostgreSQL only; no environment/database fallback.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1100_capacity_guards_$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; exit 1; }
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=fixture postgres:16 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1 && break
  sleep 1
done
admin() { docker exec -i "$CONTAINER" psql -X -U postgres -d capacity_fixture -v ON_ERROR_STOP=1 "$@"; }
runtime() { docker exec -e PGOPTIONS='-c role=fixture_runtime' -i "$CONTAINER" psql -X -U postgres -d capacity_fixture -v ON_ERROR_STOP=1 "$@"; }
scalar() { admin -tAq -c "$1"; }
docker exec "$CONTAINER" psql -X -U postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE capacity_fixture' >/dev/null
[[ "$(scalar 'SELECT current_database()')" == capacity_fixture ]] || fail 'fixture identity mismatch'
admin >/dev/null <<'SQL'
CREATE ROLE fixture_runtime;
CREATE TABLE sim_accounts(id bigint PRIMARY KEY,name text,broker_account_name text,role text,is_active boolean);
CREATE TABLE live_strategies(id bigint PRIMARY KEY,sim_account_id bigint REFERENCES sim_accounts(id),winner_id bigint,role text,is_enabled boolean,state jsonb,executor_revision text DEFAULT 'stable');
CREATE TABLE copy_path_canary_leases(run_id text PRIMARY KEY,account text,symbol_root text,acquired_at timestamptz DEFAULT now(),expires_at timestamptz,released_at timestamptz,release_note text);
INSERT INTO sim_accounts VALUES(1,'SimRalph-1',NULL,'bench',true),(2,'SimRalph-2',NULL,'bench',true),(3,'SimCT-Master',NULL,'live',true);
INSERT INTO live_strategies VALUES(1,1,1,'bench',true,'{}','stable'),(2,2,2,'bench',true,'{}','stable'),(3,3,3,'live',true,'{}','stable');
GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA public TO fixture_runtime;
SQL
admin < "$ROOT/scripts/migrate_2026-09-08_campaign_capacity_probe_guards.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-09-08_campaign_capacity_probe_guards.sql" >/dev/null
runtime -c "INSERT INTO copy_path_canary_leases(run_id,account,symbol_root,expires_at) VALUES('capacity-probe:fixture','SimRalph-1','MES',now()+interval '10 minutes')" >/dev/null
for sql in \
 "UPDATE live_strategies SET winner_id=99 WHERE id=1" \
 "UPDATE live_strategies SET executor_revision='canary' WHERE id=1" \
 "UPDATE live_strategies SET role='live' WHERE id=1" \
 "UPDATE live_strategies SET sim_account_id=2 WHERE id=1" \
 "UPDATE live_strategies SET sim_account_id=1 WHERE id=2" \
 "INSERT INTO live_strategies VALUES(4,1,4,'bench',true,'{}','stable')" \
 "UPDATE sim_accounts SET name='Other' WHERE id=1" \
 "UPDATE sim_accounts SET broker_account_name='Other' WHERE id=1" \
 "UPDATE sim_accounts SET role='live' WHERE id=1"; do
 if runtime -c "$sql" >/dev/null 2>&1; then fail "lease allowed $sql"; fi
done
runtime >/dev/null <<'SQL'
SET ROLE fixture_runtime;
UPDATE live_strategies SET state='{"exit":"persisted"}',is_enabled=is_enabled WHERE id=1;
UPDATE live_strategies SET is_enabled=false WHERE id=1;
UPDATE sim_accounts SET is_active=false WHERE id=1;
UPDATE live_strategies SET winner_id=10 WHERE id=3;
INSERT INTO live_strategies VALUES(4,1,4,'bench',false,'{}','stable');
SQL
if runtime -c 'UPDATE live_strategies SET is_enabled=true WHERE id=1' >/dev/null 2>&1; then fail 'reenabled leased strategy'; fi
if runtime -c 'UPDATE sim_accounts SET is_active=true WHERE id=1' >/dev/null 2>&1; then fail 'reactivated leased account'; fi
runtime -c "UPDATE copy_path_canary_leases SET released_at=now() WHERE run_id='capacity-probe:fixture'; UPDATE live_strategies SET is_enabled=true WHERE id=1; UPDATE sim_accounts SET is_active=true WHERE id=1" >/dev/null
runtime -c "UPDATE copy_path_canary_leases SET released_at=NULL,expires_at=now()-interval '1 second'; UPDATE live_strategies SET winner_id=5 WHERE id=1" >/dev/null
# A concurrent assignment must wait for the parent lock and then see the newly
# committed lease, not use its pre-wait statement snapshot to bypass ownership.
admin >/dev/null 2>&1 <<'SQL' &
BEGIN;
SELECT id FROM sim_accounts WHERE id=2 FOR UPDATE;
INSERT INTO copy_path_canary_leases(run_id,account,symbol_root,expires_at) VALUES('capacity-probe:race','SimRalph-2','MES',now()+interval '10 minutes');
SELECT pg_sleep(3);
COMMIT;
SQL
LOCK_JOB=$!
for _ in $(seq 1 50); do
 [[ "$(scalar "SELECT count(*) FROM pg_stat_activity WHERE datname='capacity_fixture' AND wait_event='PgSleep'")" == 1 ]] && break
 sleep .1
done
[[ "$(scalar "SELECT count(*) FROM pg_stat_activity WHERE datname='capacity_fixture' AND wait_event='PgSleep'")" == 1 ]] || fail 'race fixture did not obtain parent lock'
if runtime -c 'UPDATE live_strategies SET winner_id=42 WHERE id=2' >/dev/null 2>&1; then fail 'concurrent assignment bypassed newly committed lease'; fi
wait "$LOCK_JOB"
[[ "$(scalar 'SELECT winner_id FROM live_strategies WHERE id=2')" == 2 ]] || fail 'race changed assignment'
echo 'ALL CHECKS PASSED: idempotency, runtime role, identity/assignment guards, risk disable, state persistence, unrelated live account, release/expiry, concurrent acquisition'
