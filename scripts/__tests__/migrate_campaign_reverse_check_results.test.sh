#!/usr/bin/env bash
# Disposable migration contract for #1100 append-only reverse-check receipts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1100_reverse_checks_$$"; DB=ft1100; PW=ft1100; ROLE=ralph; ROLE_PW=ft1100_role
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" -e POSTGRES_DB="$DB" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres -d "$DB" >/dev/null 2>&1; do sleep 1; done
admin(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
role_psql(){ docker exec -e PGPASSWORD="$ROLE_PW" -i "$C" psql -h 127.0.0.1 -U "$ROLE" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
# DB-Safety rule 2: prove we are inside the ephemeral container before any DDL. `admin()` runs
# psql via `docker exec` with no -h, i.e. over the IN-CONTAINER unix socket, for which
# inet_server_port() is NULL — so 'unix-socket' is the expected value, and a real port here means
# the admin path was rewired off the ephemeral container (the one thing this probe must catch).
db_identity="$(admin -tAq -F ',' -c "SELECT current_database(), coalesce(inet_server_port()::text,'unix-socket')")"
printf 'DB-SAFETY: ephemeral container %s -> %s\n' "$C" "$db_identity"
if [ "$db_identity" != "$DB,unix-socket" ]; then echo "FAIL: expected ephemeral test DB '$DB,unix-socket' — got '$db_identity'" >&2; exit 1; fi
admin -c "CREATE ROLE $ROLE LOGIN PASSWORD '$ROLE_PW'" >/dev/null
admin -c "CREATE TABLE evidence_velocity_plans(id bigserial PRIMARY KEY)" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
role_psql -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES ('sha256:one','healthy','[]','{}')" >/dev/null
expect_rows=1
actual_rows="$(admin -tAq -c 'SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results')"
if [ "$actual_rows" != "$expect_rows" ]; then echo "FAIL: row count expected '$expect_rows' — got '$actual_rows'" >&2; exit 1; fi
if role_psql -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then echo 'FAIL: runtime UPDATE unexpectedly succeeded' >&2; exit 1; fi
if role_psql -c "DELETE FROM evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then echo 'FAIL: runtime DELETE unexpectedly succeeded' >&2; exit 1; fi
if admin -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then echo 'FAIL: immutable UPDATE unexpectedly succeeded' >&2; exit 1; fi
actual_privileges="$(admin -tAq -c "SELECT concat_ws(',',has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','SELECT')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','INSERT')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','UPDATE')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','DELETE')::text)")"
# SELECT,INSERT granted / UPDATE,DELETE withheld. `::text` is load-bearing: concat_ws renders a
# boolean through boolout ('t'/'f'), so an uncast expression can never equal 'true,...' (#1241).
expect_privileges='true,true,false,false'
if [ "$actual_privileges" != "$expect_privileges" ]; then echo "FAIL: privileges (SELECT,INSERT,UPDATE,DELETE) expected '$expect_privileges' — got '$actual_privileges'" >&2; exit 1; fi
echo 'PASS: #1100 campaign reverse-check receipt migration contract'
