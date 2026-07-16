#!/usr/bin/env bash
# Disposable DDL + writer contract test for #1099. Never touches port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C=ft1099_allocator_test; DB=ft1099; PW=ft1099
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true; docker run -d --name "$C" -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
p >/dev/null <<'SQL'
CREATE EXTENSION pgcrypto;
CREATE TABLE live_strategies(id serial primary key,winner_id uuid,sim_account_id int,archetype_key text,role text,is_enabled boolean,updated_at timestamp);
CREATE TABLE live_positions(id serial primary key,live_strategy_id int,closed_at timestamp);
CREATE TABLE forward_test_bench(id serial primary key,winner_id uuid,sim_account_id int,status text,retire_reason text);
CREATE TABLE archetype_verdicts(archetype_key text primary key,execution_fingerprint text,status text,lifecycle_status text);
INSERT INTO live_strategies VALUES(1,'00000000-0000-0000-0000-000000000001',5,'NQ|standard|stop_breakout|mid','bench',true,now());
INSERT INTO forward_test_bench VALUES(1,'00000000-0000-0000-0000-000000000001',5,'testing',null);
INSERT INTO archetype_verdicts VALUES('NQ|standard|stop_breakout|mid','sha256:ok','archetype_verified','certified');
SQL
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-15_evidence_velocity_allocator.sql" >/dev/null
p >/dev/null <<'SQL'
INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES('p1','bounded_write',now(),'{}');
INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint) VALUES(1,'a1','release_certified',1,'00000000-0000-0000-0000-000000000001','sha256:ok');
SELECT * FROM apply_evidence_velocity_release(1,'a1');
SQL
[ "$(docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -d "$DB" -tAq -c 'SELECT is_enabled FROM live_strategies WHERE id=1')" = f ]
[ "$(docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -d "$DB" -tAq -c 'SELECT status FROM forward_test_bench WHERE id=1')" = retired ]
echo 'migration writer released only the pinned, certified seat on ephemeral PostgreSQL'
