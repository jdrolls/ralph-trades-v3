#!/usr/bin/env bash
# Disposable migration contract for #1100 append-only reverse-check receipts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1100_reverse_checks_$$"; DB=ft1100; PW=ft1100; ROLE=ralph; ROLE_PW=ft1100_role; PRODUCER=fixture_reverse_check_producer; PRODUCER_PW=ft1100_producer
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; }; trap cleanup EXIT
fail(){ echo "FAIL: $1" >&2; exit 1; }
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" -e POSTGRES_DB="$DB" postgres:16 >/dev/null
# Ignore the temporary initialization server, which starts before POSTGRES_DB exists.
until docker exec "$C" pg_isready -h 127.0.0.1 -U postgres -d "$DB" >/dev/null 2>&1; do sleep 1; done
admin(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
role_psql(){ docker exec -e PGPASSWORD="$ROLE_PW" -i "$C" psql -h 127.0.0.1 -U "$ROLE" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
producer_psql(){ docker exec -e PGPASSWORD="$PRODUCER_PW" -i "$C" psql -h 127.0.0.1 -U "$PRODUCER" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
# DB-Safety rule 2: prove we are inside the ephemeral container before any DDL. `admin()` runs
# psql via `docker exec` with no -h, i.e. over the IN-CONTAINER unix socket, for which
# inet_server_port() is NULL — so 'unix-socket' is the expected value, and a real port here means
# the admin path was rewired off the ephemeral container (the one thing this probe must catch).
db_identity="$(admin -tAq -F ',' -c "SELECT current_database(), coalesce(inet_server_port()::text,'unix-socket')")"
printf 'DB-SAFETY: ephemeral container %s -> %s\n' "$C" "$db_identity"
if [ "$db_identity" != "$DB,unix-socket" ]; then fail "expected ephemeral test DB '$DB,unix-socket' — got '$db_identity'"; fi
CLUSTER_ID="$(admin -tAq -c "SELECT (pg_control_system()).system_identifier::text")"
[[ -n "$CLUSTER_ID" ]] || fail 'fixture could not resolve disposable PostgreSQL cluster identity'
MIGRATION_OWNER=postgres
DIRECT_PRODUCER=fixture_direct_member_producer; TRANSITIVE_PRODUCER=fixture_transitive_member_producer; TRANSITIVE_BRIDGE=fixture_transitive_member_bridge; UNSAFE_PRODUCER=fixture_unsafe_producer; BROAD_PRODUCER=fixture_broad_producer; OWNER_PRODUCER=fixture_owner_producer; RALPH_WRITER=fixture_ralph_inherited_writer
admin -c "CREATE ROLE $ROLE LOGIN PASSWORD '$ROLE_PW'; CREATE ROLE $PRODUCER LOGIN PASSWORD '$PRODUCER_PW'; CREATE ROLE $DIRECT_PRODUCER LOGIN; CREATE ROLE $TRANSITIVE_PRODUCER LOGIN; CREATE ROLE $TRANSITIVE_BRIDGE NOLOGIN; CREATE ROLE $UNSAFE_PRODUCER LOGIN CREATEROLE; CREATE ROLE $BROAD_PRODUCER LOGIN; CREATE ROLE $OWNER_PRODUCER LOGIN; CREATE ROLE $RALPH_WRITER NOLOGIN" >/dev/null
admin -c "CREATE TABLE evidence_velocity_plans(id bigserial PRIMARY KEY)" >/dev/null
# The role and target database identity are explicit deployment inputs; neither
# can silently fall back to the runtime role or an arbitrary connected database.
if admin -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted absent database identity preconditions'
fi
if admin -v campaign_expected_database=wrong_database -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a mismatched expected database identity'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id=wrong_cluster -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a mismatched expected cluster identity'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner=ralph -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted an incorrect expected migration owner'
fi
if role_psql -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner=ralph -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted ralph as the migration owner'
fi
if admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted an absent independent producer role precondition'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role=ralph < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted the runtime role as the independent producer'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role=missing_reverse_check_producer < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted an unavailable producer role'
fi
admin -c "GRANT $DIRECT_PRODUCER TO $ROLE" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$DIRECT_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer role directly usable by ralph'
fi
admin -c "REVOKE $DIRECT_PRODUCER FROM $ROLE; GRANT $ROLE TO $DIRECT_PRODUCER" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$DIRECT_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer role that inherits the runtime role'
fi
admin -c "REVOKE $ROLE FROM $DIRECT_PRODUCER; GRANT $TRANSITIVE_PRODUCER TO $TRANSITIVE_BRIDGE; GRANT $TRANSITIVE_BRIDGE TO $ROLE" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$TRANSITIVE_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer role transitively usable by ralph'
fi
admin -c "REVOKE $TRANSITIVE_BRIDGE FROM $ROLE" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$UNSAFE_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer role with unsafe attributes'
fi
admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin -c "GRANT INSERT ON evidence_velocity_campaign_reverse_check_results TO $RALPH_WRITER; GRANT USAGE ON SEQUENCE evidence_velocity_campaign_reverse_check_results_id_seq TO $RALPH_WRITER; GRANT $RALPH_WRITER TO $ROLE" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted inherited runtime receipt write capability'
fi
admin -c "REVOKE $RALPH_WRITER FROM $ROLE; REVOKE ALL PRIVILEGES ON evidence_velocity_campaign_reverse_check_results FROM $RALPH_WRITER; REVOKE ALL PRIVILEGES ON SEQUENCE evidence_velocity_campaign_reverse_check_results_id_seq FROM $RALPH_WRITER" >/dev/null
admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin -c "GRANT SELECT ON evidence_velocity_campaign_reverse_check_results TO $BROAD_PRODUCER" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$BROAD_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer with broader pre-existing table capability'
fi
admin -c "REVOKE SELECT ON evidence_velocity_campaign_reverse_check_results FROM $BROAD_PRODUCER; GRANT INSERT ON evidence_velocity_campaign_reverse_check_results TO $BROAD_PRODUCER WITH GRANT OPTION" >/dev/null
[[ "$(admin -tAq -c "SELECT is_grantable FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a WHERE c.oid='evidence_velocity_campaign_reverse_check_results'::regclass AND a.grantee='$BROAD_PRODUCER'::regrole::oid AND a.privilege_type='INSERT'")" == t ]] || fail 'fixture did not create producer receipt grant-option authority'
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$BROAD_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer with receipt grant-option authority'
fi
admin -c "REVOKE ALL PRIVILEGES ON evidence_velocity_campaign_reverse_check_results FROM $BROAD_PRODUCER; ALTER TABLE evidence_velocity_campaign_reverse_check_results OWNER TO $OWNER_PRODUCER" >/dev/null
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=unix-socket -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$OWNER_PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null 2>&1; then
  fail 'migration accepted a producer role that owns receipt storage'
fi
admin -c "ALTER TABLE evidence_velocity_campaign_reverse_check_results OWNER TO postgres" >/dev/null
producer_psql >/dev/null <<'SQL'
CREATE FUNCTION pg_temp.clock_timestamp() RETURNS timestamptz LANGUAGE sql AS $$ SELECT '2001-01-01T00:00:00Z'::timestamptz $$;
INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,run_at,status,checks,payload) VALUES ('sha256:one','2000-01-01T00:00:00Z','healthy','[]','{}');
SQL
if [[ "$(admin -tAq -c "SELECT run_at IN ('2000-01-01T00:00:00Z'::timestamptz,'2001-01-01T00:00:00Z'::timestamptz) FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:one'")" == t ]]; then
  fail 'producer supplied or temp-shadowed run_at was not overwritten by the database trigger'
fi
expect_rows=1
actual_rows="$(admin -tAq -c 'SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results')"
if [ "$actual_rows" != "$expect_rows" ]; then fail "row count expected '$expect_rows' — got '$actual_rows'"; fi
if role_psql -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES ('sha256:runtime-forgery','healthy','[]','{}')" >/dev/null 2>&1; then fail 'runtime INSERT unexpectedly succeeded'; fi
if producer_psql -c "SELECT * FROM evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then fail 'producer SELECT unexpectedly succeeded'; fi
if producer_psql -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then fail 'producer UPDATE unexpectedly succeeded'; fi
if producer_psql -c "DELETE FROM evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then fail 'producer DELETE unexpectedly succeeded'; fi
if producer_psql -c "TRUNCATE evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then fail 'producer TRUNCATE unexpectedly succeeded'; fi
if role_psql -c "TRUNCATE evidence_velocity_campaign_reverse_check_results" >/dev/null 2>&1; then fail 'runtime TRUNCATE unexpectedly succeeded'; fi
if admin -c "UPDATE evidence_velocity_campaign_reverse_check_results SET status='degraded'" >/dev/null 2>&1; then fail 'immutable UPDATE unexpectedly succeeded'; fi
actual_privileges="$(admin -tAq -c "SELECT concat_ws(',',has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','SELECT')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','INSERT')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','UPDATE')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','DELETE')::text,has_table_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results','TRUNCATE')::text,has_table_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results','SELECT')::text,has_table_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results','INSERT')::text,has_table_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results','UPDATE')::text,has_table_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results','DELETE')::text,has_table_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results','TRUNCATE')::text,COALESCE((SELECT bool_or(privilege_type='SELECT') FROM pg_catalog.aclexplode((SELECT relacl FROM pg_catalog.pg_class WHERE oid='public.evidence_velocity_campaign_reverse_check_results'::regclass)) WHERE grantee=0),false)::text,COALESCE((SELECT bool_or(privilege_type='INSERT') FROM pg_catalog.aclexplode((SELECT relacl FROM pg_catalog.pg_class WHERE oid='public.evidence_velocity_campaign_reverse_check_results'::regclass)) WHERE grantee=0),false)::text,COALESCE((SELECT bool_or(privilege_type='TRUNCATE') FROM pg_catalog.aclexplode((SELECT relacl FROM pg_catalog.pg_class WHERE oid='public.evidence_velocity_campaign_reverse_check_results'::regclass)) WHERE grantee=0),false)::text,has_sequence_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results_id_seq','USAGE')::text,has_sequence_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results_id_seq','SELECT')::text,has_sequence_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_results_id_seq','UPDATE')::text,has_function_privilege('$PRODUCER','public.evidence_velocity_campaign_reverse_check_set_run_at()','EXECUTE')::text,has_sequence_privilege('$ROLE','public.evidence_velocity_campaign_reverse_check_results_id_seq','USAGE')::text)")"
# Runtime reader: SELECT only. Independent producer: table INSERT plus sequence
# USAGE only. PUBLIC: nothing, including TRUNCATE. `::text` is load-bearing:
# concat_ws otherwise renders bools t/f.
expect_privileges='true,false,false,false,false,false,true,false,false,false,false,false,false,true,false,false,false,false'
if [ "$actual_privileges" != "$expect_privileges" ]; then fail "privileges expected '$expect_privileges' — got '$actual_privileges'"; fi

# Reproduce the production failure: naming an arbiter column requires SELECT,
# even for DO NOTHING. The fixture above intentionally grants no such authority.
arbiter_error="$(producer_psql -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES ('sha256:arbiter','healthy','[]','{}') ON CONFLICT (receipt_hash) DO NOTHING" 2>&1)" && fail 'named arbiter unexpectedly accepted INSERT-only role'
[[ "$arbiter_error" == *'permission denied for table evidence_velocity_campaign_reverse_check_results'* ]] || fail 'named arbiter failed for an unexpected reason'

# Execute the actual Python producer against the isolated database, not a SQL
# approximation. Both its insert and independent verification use the real ACLs.
PORT="$(docker port "$C" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[[ "$PORT" =~ ^[0-9]+$ && "$PORT" != 5432 ]] || fail 'expected isolated non-default fixture port'
export CAMPAIGN_REVERSE_CHECK_READER_HOST=127.0.0.1 CAMPAIGN_REVERSE_CHECK_WRITER_HOST=127.0.0.1
export CAMPAIGN_REVERSE_CHECK_READER_PORT="$PORT" CAMPAIGN_REVERSE_CHECK_WRITER_PORT="$PORT"
export CAMPAIGN_REVERSE_CHECK_READER_DB="$DB" CAMPAIGN_REVERSE_CHECK_WRITER_DB="$DB"
export CAMPAIGN_REVERSE_CHECK_READER_USER="$ROLE" CAMPAIGN_REVERSE_CHECK_READER_PASSWORD="$ROLE_PW"
export CAMPAIGN_REVERSE_CHECK_WRITER_USER="$PRODUCER" CAMPAIGN_REVERSE_CHECK_WRITER_PASSWORD="$PRODUCER_PW"
export RALPH_PSQL_BIN=psql
PYTHONPATH="$ROOT/scripts" python3 - <<'PY'
import campaign_reverse_checks as producer
instant = producer.utc_now()
producer.utc_now = lambda: instant
first = producer.append_receipt('healthy', None, [], {'fixture': 'real-producer'})
assert producer.append_receipt('healthy', None, [], {'fixture': 'real-producer'}) == first
PY
[[ "$(admin -tAq -c 'SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results')" == 2 ]] || fail 'producer retry did not persist exactly one additional receipt'

# A different unique-key failure must not be mistaken for successful delivery.
admin -c "SELECT setval('evidence_velocity_campaign_reverse_check_results_id_seq',1,false)" >/dev/null
PYTHONPATH="$ROOT/scripts" python3 - <<'PY'
import campaign_reverse_checks as producer
try:
    producer.append_receipt('healthy', None, [], {'fixture': 'colliding-primary-key'})
except RuntimeError as error:
    assert 'expected receipt was not persisted' in str(error), error
else:
    raise AssertionError('unrelated primary-key conflict was silently acknowledged')
PY
[[ "$(admin -tAq -c 'SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results')" == 2 ]] || fail 'collision changed receipt population'
echo 'PASS: #1100 campaign reverse-check receipt migration contract'
