#!/usr/bin/env bash
# Disposable migration contract for #1100 daily-digest actionability evidence.
# Proves: idempotent re-apply, the three CHECK constraints, the deliberate
# NULL-not-defaulted shape (a backfilled default would let the reverse check pass
# on evidence that was never produced), and the runtime role's SELECT/INSERT/UPDATE
# grant surviving the migration.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1100_digest_actionability_$$"; DB=ft1100; PW=ft1100; ROLE=ralph; ROLE_PW=ft1100_role
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" -e POSTGRES_DB="$DB" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres -d "$DB" >/dev/null 2>&1; do sleep 1; done
admin(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
role_psql(){ docker exec -e PGPASSWORD="$ROLE_PW" -i "$C" psql -h 127.0.0.1 -U "$ROLE" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
# DB-Safety rule 2: prove we are inside the ephemeral container before any DDL. admin() runs
# psql over the IN-CONTAINER unix socket, for which inet_server_port() is NULL — so
# 'unix-socket' is expected and a real port means the admin path was rewired off the container.
db_identity="$(admin -tAq -F ',' -c "SELECT current_database(), coalesce(inet_server_port()::text,'unix-socket')")"
printf 'DB-SAFETY: ephemeral container %s -> %s\n' "$C" "$db_identity"
if [ "$db_identity" != "$DB,unix-socket" ]; then echo "FAIL: expected ephemeral test DB '$DB,unix-socket' — got '$db_identity'" >&2; exit 1; fi
admin -c "CREATE ROLE $ROLE LOGIN PASSWORD '$ROLE_PW'" >/dev/null

# Base table first, then the actionability migration twice (idempotence).
admin < "$ROOT/scripts/migrate_2026-07-28_1100_daily_digest_deliveries.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-08-03_1100_daily_digest_actionability.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-08-03_1100_daily_digest_actionability.sql" >/dev/null

# A pre-existing (pre-migration) receipt must be left NULL, never backfilled to a
# green-looking default — that NULL is exactly what the reverse check fails closed on.
role_psql -c "INSERT INTO daily_digest_deliveries(trading_date,fingerprint,part_count) VALUES ('2026-07-31','sha256:legacy',2)" >/dev/null
legacy="$(admin -tAq -F ',' -c "SELECT coalesce(actionable_signals::text,'NULL'), coalesce(actionable_new_count::text,'NULL'), coalesce(actionable_carried_count::text,'NULL') FROM daily_digest_deliveries WHERE trading_date='2026-07-31'")"
if [ "$legacy" != "NULL,NULL,NULL" ]; then echo "FAIL: legacy row expected 'NULL,NULL,NULL' — got '$legacy'" >&2; exit 1; fi

# A real record round-trips through the runtime role.
role_psql -c "INSERT INTO daily_digest_deliveries(trading_date,fingerprint,part_count,actionable_signals,actionable_new_count,actionable_carried_count) VALUES ('2026-08-01','sha256:live',2,'[{\"kind\":\"slo_stop\",\"key\":\"ledger_counters_zero\"}]'::jsonb,1,14)" >/dev/null
recorded="$(admin -tAq -F ',' -c "SELECT jsonb_array_length(actionable_signals), actionable_new_count, actionable_carried_count FROM daily_digest_deliveries WHERE trading_date='2026-08-01'")"
if [ "$recorded" != "1,1,14" ]; then echo "FAIL: recorded row expected '1,1,14' — got '$recorded'" >&2; exit 1; fi

# Constraint 1+2: negative counts are rejected.
for column in actionable_new_count actionable_carried_count; do
  if role_psql -c "INSERT INTO daily_digest_deliveries(trading_date,fingerprint,part_count,$column) VALUES ('2026-08-02','sha256:neg',1,-1)" >/dev/null 2>&1; then
    echo "FAIL: negative $column unexpectedly accepted" >&2; exit 1
  fi
done

# Constraint 3: a non-array actionable_signals is rejected. A bare jsonb object is the
# realistic drift shape — a writer emitting {kind:...} instead of [{kind:...}] would
# otherwise persist evidence the reverse check's isinstance(list) leg silently rejects.
if role_psql -c "INSERT INTO daily_digest_deliveries(trading_date,fingerprint,part_count,actionable_signals) VALUES ('2026-08-02','sha256:obj',1,'{\"kind\":\"slo_stop\"}'::jsonb)" >/dev/null 2>&1; then
  echo 'FAIL: non-array actionable_signals unexpectedly accepted' >&2; exit 1
fi
# ...but an empty array (a genuinely clean day) is valid evidence and must be accepted.
role_psql -c "INSERT INTO daily_digest_deliveries(trading_date,fingerprint,part_count,actionable_signals,actionable_new_count,actionable_carried_count) VALUES ('2026-08-02','sha256:clean',1,'[]'::jsonb,0,0)" >/dev/null

# The digest producer upserts its same-day receipt, so UPDATE must survive the migration.
role_psql -c "UPDATE daily_digest_deliveries SET actionable_new_count=2 WHERE trading_date='2026-08-01'" >/dev/null
actual_privileges="$(admin -tAq -c "SELECT concat_ws(',',has_table_privilege('$ROLE','public.daily_digest_deliveries','SELECT')::text,has_table_privilege('$ROLE','public.daily_digest_deliveries','INSERT')::text,has_table_privilege('$ROLE','public.daily_digest_deliveries','UPDATE')::text,has_table_privilege('$ROLE','public.daily_digest_deliveries','DELETE')::text)")"
# `::text` is load-bearing: concat_ws renders a boolean through boolout ('t'/'f'), so an
# uncast expression can never equal 'true,...' (#1241).
expect_privileges='true,true,true,false'
if [ "$actual_privileges" != "$expect_privileges" ]; then echo "FAIL: privileges (SELECT,INSERT,UPDATE,DELETE) expected '$expect_privileges' — got '$actual_privileges'" >&2; exit 1; fi
echo 'PASS: #1100 daily-digest actionability migration contract'
