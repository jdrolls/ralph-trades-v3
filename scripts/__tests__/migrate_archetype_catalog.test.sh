#!/usr/bin/env bash
# Disposable-only #1098 migration check. Never uses host psql or port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C=ft1098_catalog_test; DB=ft1098; PW=ft1098
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
docker rm -f "$C" >/dev/null 2>&1 || true
docker run -d --name "$C" -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
# Mandatory DDL/write identity preflight: docker-only ephemeral server confirms 5432 is internal.
p -c 'SELECT current_database(), inet_server_port();'
p >/dev/null <<'SQL'
CREATE TABLE archetype_verdicts(archetype_key text PRIMARY KEY,status text,pooled_matched integer,pooled_t0 integer,pooled_regimes integer,distinct_seats integer,verified_seats integer,every_contributor_t0_zero boolean,source_run_at timestamp,reason text,updated_at timestamp);
INSERT INTO archetype_verdicts VALUES ('MNQ|micro|stop_breakout|tight','archetype_unverified',0,0,0,0,0,false,now(),'no_supply',now());
SQL
p < "$ROOT/scripts/migrate_2026-07-15_archetype_catalog.sql" >/dev/null
# Idempotency matters for the deploy retry path: a completed backfill must be
# safe to apply again without duplicating certificate provenance.
p < "$ROOT/scripts/migrate_2026-07-15_archetype_catalog.sql" >/dev/null
[ "$(docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -d "$DB" -tAq -c "SELECT count(*) FROM archetype_certificates")" = 1 ]
[ "$(docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -d "$DB" -tAq -c "SELECT source_verifier_run_id FROM archetype_verdicts")" = legacy-archetype-verdict-backfill ]
[ "$(docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -d "$DB" -tAq -c "SELECT count(*) FROM information_schema.columns WHERE table_name='archetype_verdicts' AND column_name IN ('execution_fingerprint','source_verifier_run_id','contributing_seat_ids')")" = 3 ]
echo 'migration catalog provenance populated on ephemeral PostgreSQL'
