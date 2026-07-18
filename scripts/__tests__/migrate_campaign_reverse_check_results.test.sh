#!/usr/bin/env bash
# Disposable migration contract for #1100 append-only reverse-check receipts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1100_reverse_checks_$$"; DB=ft1100; PW=ft1100; ROLE=ralph; ROLE_PW=ft1100_role
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
admin(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
role_psql(){ docker exec -e PGPASSWORD="$ROLE_PW" -i "$C" psql -h 127.0.0.1 -U "$ROLE" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
admin -c "CREATE ROLE $ROLE LOGIN PASSWORD '$ROLE_PW'" >/dev/null
admin -c "CREATE TABLE evidence_velocity_plans(id bigserial PRIMARY KEY)" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
role_psql -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES ('sha256:one','healthy','[]','{}')" >/dev/null
[ "$(admin -tAq -c 'SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results')" = 1 ]
if role_psql -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then echo 'FAIL: runtime UPDATE unexpectedly succeeded' >&2; exit 1; fi
if role_psql -c "DELETE FROM evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then echo 'FAIL: runtime DELETE unexpectedly succeeded' >&2; exit 1; fi
if admin -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then echo 'FAIL: immutable UPDATE unexpectedly succeeded' >&2; exit 1; fi
[ "$(admin -tAq -c "SELECT concat_ws(',',has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','SELECT'),has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','INSERT'),has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','UPDATE'),has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','DELETE'))")" = 'true,true,false,false' ]
echo 'PASS: #1100 campaign reverse-check receipt migration contract'
