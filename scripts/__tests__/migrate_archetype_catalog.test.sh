#!/usr/bin/env bash
# Disposable-only #1098 migration/sync check. Never uses host psql or port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1098_catalog_test_$$"; DB=ft1098; PW=ft1098; RUNTIME_ROLE=ralph; RUNTIME_PW=ft1108_runtime
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; rm -f /tmp/ft1098-catalog-snapshot-$$.json /tmp/ft1098-catalog-export-$$.json /tmp/ft1098-catalog-export2-$$.json /tmp/ft1098-catalog-snapshot-export-$$.json /tmp/ft1099-unattended-src-$$.json /tmp/ft1099-unattended-snapshot-$$.json; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
# The image briefly starts a temporary init server before the final postmaster.
# pg_isready alone can latch that first server and race its shutdown, so wait for
# the entrypoint's init-complete marker and then verify the final server responds.
until docker logs "$C" 2>&1 | grep -Fq 'PostgreSQL init process complete; ready for start up.' \
  && docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do
  sleep 1
done
pa(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
pa -c 'SELECT current_database(), inet_server_port();'
[ "$(pa -tAq -c 'SELECT current_database()')" = postgres ] || { echo 'FAIL: refusing to create test DB outside disposable postgres database' >&2; exit 1; }
pa -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
runtime_p(){ docker exec -e PGPASSWORD="$RUNTIME_PW" -i "$C" psql -h 127.0.0.1 -U "$RUNTIME_ROLE" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar(){ p -tAq -c "$1"; }
assert_table_privilege(){ local object="$1" privilege="$2" expected="$3" actual; actual="$(scalar "SELECT has_table_privilege('$RUNTIME_ROLE', 'public.$object', '$privilege')")"; [ "$actual" = "$expected" ] || { echo "FAIL: $RUNTIME_ROLE $privilege on $object expected $expected, got $actual" >&2; exit 1; }; }
assert_sequence_privilege(){ local object="$1" privilege="$2" expected="$3" actual; actual="$(scalar "SELECT has_sequence_privilege('$RUNTIME_ROLE', 'public.$object', '$privilege')")"; [ "$actual" = "$expected" ] || { echo "FAIL: $RUNTIME_ROLE $privilege on $object expected $expected, got $actual" >&2; exit 1; }; }
SNAPSHOT="/tmp/ft1098-catalog-snapshot-$$.json"
PY="$ROOT/engine/.venv/bin/python3"; [ -x "$PY" ] || PY=python3
SEMANTIC_FP="$("$PY" -c '
import importlib.util, os, sys
path = os.path.join(sys.argv[1], "scripts", "archetype_catalog.py")
spec = importlib.util.spec_from_file_location("catalog_harness", path)
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)
print(catalog.execution_fingerprint("ES|standard|type:trend|mid"))
' "$ROOT")"
p -c 'SELECT current_database(), inet_server_port();'
[ "$(scalar 'SELECT current_database()')" = "$DB" ] || { echo "FAIL: refusing writes outside ephemeral database $DB" >&2; exit 1; }
p -c "SELECT conname,pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN ('pg_catalog.pg_class'::regclass);"
p >/dev/null <<'SQL'
CREATE TABLE archetype_verdicts(
 archetype_key text PRIMARY KEY,status text,pooled_matched integer,pooled_t0 integer,
 pooled_regimes integer,distinct_seats integer,verified_seats integer,
 every_contributor_t0_zero boolean,source_run_at timestamp,reason text,updated_at timestamp
);
CREATE TABLE archetype_shadow_verdicts(
 id bigserial PRIMARY KEY,run_at timestamp,archetype_key text,live_strategy_id integer,winner_id text
);
INSERT INTO archetype_verdicts VALUES
 ('MNQ|micro|stop_breakout|tight','archetype_unverified',0,0,0,0,0,false,now(),'no_supply',now()),
 ('ES|standard|type:trend|mid','archetype_verified',24,0,2,3,3,true,now(),'verified',now());
SQL
p < "$ROOT/scripts/migrate_2026-07-15_archetype_catalog.sql" >/dev/null
# #1326: the certification-latch migration adds archetype_verdicts.latched_at plus the
# archetype_shadow_verdicts.seat_regimes/seat_t2 columns the producer now writes and the
# lifetime-evidence query now reads. Applied twice to assert idempotence.
p < "$ROOT/scripts/migrate_2026-07-30_archetype_certification_latch.sql" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-30_archetype_certification_latch.sql" >/dev/null

# #1108 grant migration must fail loudly for both missing role and missing
# catalog objects before it executes any DCL.
set +e
MISSING_VARIABLE_OUTPUT="$(p < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql" 2>&1)"
MISSING_VARIABLE_RC=$?
set -e
[ "$MISSING_VARIABLE_RC" -ne 0 ]
printf '%s\n' "$MISSING_VARIABLE_OUTPUT" | grep -Fq 'runtime_role is required (pass -v runtime_role=<role>)'
set +e
MISSING_ROLE_OUTPUT="$(p -v runtime_role="$RUNTIME_ROLE" < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql" 2>&1)"
MISSING_ROLE_RC=$?
set -e
[ "$MISSING_ROLE_RC" -ne 0 ]
printf '%s\n' "$MISSING_ROLE_OUTPUT" | grep -Fq 'configured runtime_role does not exist; refusing to grant privileges'
p -c "CREATE ROLE $RUNTIME_ROLE LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
set +e
MISSING_OBJECT_OUTPUT="$(p -v runtime_role="$RUNTIME_ROLE" < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql" 2>&1)"
MISSING_OBJECT_RC=$?
set -e
[ "$MISSING_OBJECT_RC" -ne 0 ]
printf '%s\n' "$MISSING_OBJECT_OUTPUT" | grep -Fq 'required catalog table or sequence is missing or has the wrong kind; refusing to grant privileges'

p -v semantic_fp="$SEMANTIC_FP" >/dev/null <<'SQL'
UPDATE archetype_verdicts SET
 key_schema_version='archetype-key/v1',fingerprint_schema_version='execution-fingerprint/v1',
 execution_fingerprint=:'semantic_fp',lifecycle_status='certified',
 source_verifier_run_id='archetype_verify/v1',source_config_version='executor/v1',
 source_threshold_version='thresholds/v1',contributing_seat_ids='[1,2,3]',
 contributing_winner_ids='["a","b","c"]',first_observed_at='2026-07-01',
 last_observed_at='2026-07-15',last_real_signal_at='2026-07-15'
WHERE archetype_key='ES|standard|type:trend|mid';
UPDATE archetype_certificates c SET
 key_schema_version=v.key_schema_version,fingerprint_schema_version=v.fingerprint_schema_version,
 execution_fingerprint=v.execution_fingerprint,lifecycle_status=v.lifecycle_status,
 source_verifier_run_id=v.source_verifier_run_id,source_config_version=v.source_config_version,
 source_threshold_version=v.source_threshold_version,contributing_seat_ids=v.contributing_seat_ids,
 contributing_winner_ids=v.contributing_winner_ids,first_observed_at=v.first_observed_at,
 last_observed_at=v.last_observed_at,last_real_signal_at=v.last_real_signal_at
FROM archetype_verdicts v WHERE c.archetype_key=v.archetype_key
 AND v.archetype_key='ES|standard|type:trend|mid';
SQL
p < "$ROOT/scripts/migrate_2026-07-15_archetype_catalog_completion.sql" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-15_archetype_catalog_completion.sql" >/dev/null
# A pre-#1110 target has only aggregate metadata. Its hash cannot be reversed,
# so the additive migration must explicitly require republish rather than
# inventing exact identity or candidate maps.
p -c "INSERT INTO archetype_catalog_snapshots (snapshot_hash,catalog_schema_version,key_schema_version,fingerprint_schema_version,baseline_version,baseline_denominator,current_denominator,denominator_delta,reconciliation,source_versions,is_current) VALUES ('legacy-target-snapshot','archetype-catalog/v2','archetype-key/v1','execution-fingerprint/v1','legacy',1,1,0,'[]','{}',false)" >/dev/null
p -c "INSERT INTO archetype_catalog_targets (snapshot_id,target_id,archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version,strategy_types,instrument_ids,lifecycle_status,lane,candidate_supply,edge_validated_supply) VALUES ((SELECT id FROM archetype_catalog_snapshots WHERE snapshot_hash='legacy-target-snapshot'),'sha256:legacy-unrecoverable','ES|micro|stop_breakout|tight','archetype-key/v1','$SEMANTIC_FP','execution-fingerprint/v1','[\"orb\"]','[\"ES.v.0\"]','candidate_backed',1,1,0)" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_target_identity.sql" >/dev/null
p < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_target_identity.sql" >/dev/null
[ "$(p -tAq -c "SELECT identity_unavailable::text || '|' || COALESCE(target_identity::text,'null') FROM archetype_catalog_targets WHERE target_id='sha256:legacy-unrecoverable'")" = 'true|null' ]

[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificate_events")" = 2 ]
[ "$(p -tAq -c "SELECT count(*) FROM information_schema.tables WHERE table_name IN ('archetype_catalog_snapshots','archetype_catalog_targets','archetype_certificate_events')")" = 3 ]
[ "$(p -tAq -c "SELECT fingerprint_schema_version FROM archetype_verdicts WHERE execution_fingerprint LIKE 'legacy:%'")" = execution-fingerprint/legacy-v0 ]
[ "$(p -tAq -c "SELECT execution_fingerprint||'|'||source_verifier_run_id FROM archetype_verdicts WHERE archetype_key='ES|standard|type:trend|mid'")" = "$SEMANTIC_FP|archetype_verify/v1" ]
[ "$(p -tAq -c "SELECT contributing_seat_ids::text FROM archetype_certificate_events WHERE execution_fingerprint='$SEMANTIC_FP'")" = '[1, 2, 3]' ]
[ "$(p -tAq -c "SELECT count(*) FROM information_schema.columns WHERE table_name='archetype_shadow_verdicts' AND column_name IN ('key_schema_version','execution_fingerprint','fingerprint_schema_version')")" = 3 ]

PORT="$(docker port "$C" 5432/tcp | sed 's/.*://')"
DATABASE_URL="postgresql+psycopg2://postgres:$PW@127.0.0.1:$PORT/$DB"
RUNTIME_DATABASE_URL="postgresql+psycopg2://$RUNTIME_ROLE:$RUNTIME_PW@127.0.0.1:$PORT/$DB"

# --- #1106: read-only exporter pipeline (disposable container only) ----------
# Create minimal source tables for the exporter queries and seed authorities.
p -c 'SELECT current_database(), inet_server_port();'
p >/dev/null <<'SQL'
CREATE TABLE instruments (id text PRIMARY KEY, active boolean NOT NULL, tick_value double precision NOT NULL);
CREATE TABLE forward_test_config (firm text NOT NULL, enabled boolean NOT NULL);
CREATE TABLE instrument_roll_calendar (instrument_id text NOT NULL, roll_date date NOT NULL);
CREATE TABLE runs (
  id bigint PRIMARY KEY, backtest_end timestamp without time zone,
  optimization_mode text NOT NULL
);
CREATE TABLE winners (
  id text PRIMARY KEY, run_id bigint NOT NULL, instrument_id text NOT NULL,
  strategy_type_id text NOT NULL, contract_size double precision NOT NULL,
  parameters jsonb NOT NULL, edge_status text NOT NULL,
  net_profit double precision NOT NULL, trials_at_discovery integer NOT NULL,
  apex_potential_score double precision, winner_mode text NOT NULL
);
CREATE TABLE forward_test_bench (winner_id text NOT NULL, status text NOT NULL);
CREATE TABLE live_strategies (winner_id text NOT NULL, is_enabled boolean NOT NULL);
CREATE TABLE prop_farm_accounts (id text PRIMARY KEY, firm text NOT NULL, status text NOT NULL);

INSERT INTO instruments VALUES
  ('ES.v.0', true, 12.5), ('MNQ.v.0', true, 5.0), ('ZW.v.0', false, 12.5);
INSERT INTO forward_test_config VALUES ('Apex', true), ('Tradeify', true), ('Other', false);
INSERT INTO instrument_roll_calendar VALUES
  ('ES.v.0', CURRENT_DATE + 15),
  ('MNQ.v.0', CURRENT_DATE + 14);
INSERT INTO runs VALUES
  (1, CURRENT_DATE - 30, 'eval'),
  (2, CURRENT_DATE - 31, 'eval');

INSERT INTO winners VALUES
  ('11111111-1111-4111-8111-111111111111', 1, 'ES.v.0', 'orb', 0.5, '{"sl_ticks": 12}'::jsonb, 'edge_validated', 500, 25, 0.8, 'eval'),
  ('22222222-2222-4222-8222-222222222222', 2, 'ES.v.0', 'trend', 1.0, '{"sl_ticks": 20}'::jsonb, 'edge_pending', 800, 40, 0.9, 'eval'),
  ('33333333-3333-4333-8333-333333333333', 1, 'MNQ.v.0', 'rsi_bounce', 0.5, '{"sl_ticks": 8}'::jsonb, 'edge_validated', 350, 20, 0.7, 'eval');
INSERT INTO winners
SELECT '40000000-0000-4000-8000-' || lpad(i::text,12,'0'), 1, 'ES.v.0', 'orb', 0.5,
       '{"sl_ticks": 12}'::jsonb, 'edge_pending', 100 + i, 10 + i, 0.5, 'eval'
FROM generate_series(1,9) i;
INSERT INTO forward_test_bench VALUES ('22222222-2222-4222-8222-222222222222', 'testing');
INSERT INTO live_strategies VALUES ('33333333-3333-4333-8333-333333333333', true);
INSERT INTO prop_farm_accounts VALUES ('acct-1', 'apex', 'active');
SQL

# Model the runtime role's independently managed, pre-existing exporter reads.
# #1108 must not alter these source/trading/seat ACLs and grants nothing on
# accounts. The catalog event read is intentionally absent until the migration.
p -c "GRANT SELECT ON TABLE instruments, forward_test_config, instrument_roll_calendar, runs, winners, forward_test_bench, live_strategies, archetype_verdicts, archetype_certificates TO $RUNTIME_ROLE" >/dev/null
NON_CATALOG_ACL_SQL="SELECT COALESCE(string_agg(table_name || ':' || privilege_type, ',' ORDER BY table_name, privilege_type), '')
FROM information_schema.role_table_grants
WHERE grantee='$RUNTIME_ROLE' AND table_schema='public'
  AND table_name IN ('instruments','forward_test_config','instrument_roll_calendar','runs','winners','forward_test_bench','live_strategies','archetype_verdicts','archetype_certificates','prop_farm_accounts')"
NON_CATALOG_ACL_BEFORE="$(scalar "$NON_CATALOG_ACL_SQL")"

# Apply twice: grants are additive/idempotent and add only the declared catalog
# read/publication permissions to the explicitly configured runtime role.
p -v runtime_role="$RUNTIME_ROLE" < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql"
p -v runtime_role="$RUNTIME_ROLE" < "$ROOT/scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql" >/dev/null

assert_table_privilege archetype_certificate_events SELECT t
assert_table_privilege archetype_certificate_events INSERT f
assert_table_privilege archetype_certificate_events UPDATE f
assert_table_privilege archetype_certificate_events DELETE f
assert_table_privilege archetype_certificate_events TRUNCATE f
assert_table_privilege archetype_certificate_events REFERENCES f
assert_table_privilege archetype_certificate_events TRIGGER f
assert_table_privilege archetype_catalog_snapshots SELECT t
assert_table_privilege archetype_catalog_snapshots INSERT t
assert_table_privilege archetype_catalog_snapshots UPDATE t
assert_table_privilege archetype_catalog_snapshots DELETE f
assert_table_privilege archetype_catalog_snapshots TRUNCATE f
assert_table_privilege archetype_catalog_snapshots REFERENCES f
assert_table_privilege archetype_catalog_snapshots TRIGGER f
assert_table_privilege archetype_catalog_targets SELECT t
assert_table_privilege archetype_catalog_targets INSERT t
assert_table_privilege archetype_catalog_targets UPDATE t
assert_table_privilege archetype_catalog_targets DELETE f
assert_table_privilege archetype_catalog_targets TRUNCATE f
assert_table_privilege archetype_catalog_targets REFERENCES f
assert_table_privilege archetype_catalog_targets TRIGGER f
assert_sequence_privilege archetype_catalog_snapshots_id_seq USAGE t
assert_sequence_privilege archetype_catalog_snapshots_id_seq SELECT t
assert_sequence_privilege archetype_catalog_snapshots_id_seq UPDATE f
[ "$(scalar "SELECT has_table_privilege('$RUNTIME_ROLE', 'public.prop_farm_accounts', 'SELECT')")" = f ]
[ "$NON_CATALOG_ACL_BEFORE" = "$(scalar "$NON_CATALOG_ACL_SQL")" ]

# Confirm the runtime identity before it performs the exporter reads or catalog
# writes; this path never uses the postgres-owner SQLAlchemy URL.
runtime_p -c 'SELECT current_database(), current_user, inet_server_port();'
[ "$(runtime_p -tAq -c 'SELECT current_database() || '\''|'\'' || current_user')" = "$DB|$RUNTIME_ROLE" ] || {
  echo "FAIL: runtime connection identity is not $RUNTIME_ROLE on $DB" >&2
  exit 1
}

# Capture source, seat, and account checksums before the whole publication path.
SOURCE_CHECKSUM_SQL="SELECT md5(string_agg(row_value, E'\\n' ORDER BY row_value)) FROM (
  SELECT 'instruments:' || to_jsonb(t)::text AS row_value FROM instruments t
  UNION ALL SELECT 'firms:' || to_jsonb(t)::text FROM forward_test_config t
  UNION ALL SELECT 'rolls:' || to_jsonb(t)::text FROM instrument_roll_calendar t
  UNION ALL SELECT 'runs:' || to_jsonb(t)::text FROM runs t
  UNION ALL SELECT 'winners:' || to_jsonb(t)::text FROM winners t
  UNION ALL SELECT 'verdicts:' || to_jsonb(t)::text FROM archetype_verdicts t
  UNION ALL SELECT 'certificates:' || to_jsonb(t)::text FROM archetype_certificates t
  UNION ALL SELECT 'events:' || to_jsonb(t)::text FROM archetype_certificate_events t
) checksum_rows"
SEAT_CHECKSUM_SQL="SELECT md5(string_agg(row_value, E'\\n' ORDER BY row_value)) FROM (
  SELECT 'bench:' || to_jsonb(t)::text AS row_value FROM forward_test_bench t
  UNION ALL SELECT 'live:' || to_jsonb(t)::text FROM live_strategies t
) checksum_rows"
ACCOUNT_CHECKSUM_SQL="SELECT md5(string_agg(to_jsonb(t)::text, E'\\n' ORDER BY to_jsonb(t)::text)) FROM prop_farm_accounts t"
SOURCE_CHECKSUM_BEFORE="$(p -tAq -c "$SOURCE_CHECKSUM_SQL")"
SEAT_CHECKSUM_BEFORE="$(p -tAq -c "$SEAT_CHECKSUM_SQL")"
ACCOUNT_CHECKSUM_BEFORE="$(p -tAq -c "$ACCOUNT_CHECKSUM_SQL")"

EXPORT_SRC="/tmp/ft1098-catalog-export-$$.json"
EXPORT_SRC2="/tmp/ft1098-catalog-export2-$$.json"

# Export twice — must be byte-identical.
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB"   --output "$EXPORT_SRC" 2>/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB"   --output "$EXPORT_SRC2" 2>/dev/null
chmod 0444 "$EXPORT_SRC" "$EXPORT_SRC2"
if ! cmp -s "$EXPORT_SRC" "$EXPORT_SRC2"; then
  echo "FAIL: exporter produced non-identical output on second run" >&2
  exit 1
fi

# Source counts and checksums must be unchanged.
EXPORT_COUNTS="$("$PY" -c '
import json,sys
s=json.load(open(sys.argv[1]))
print("instruments:%d" % len(s.get("instruments", [])))
print("firms:%d" % len(s.get("firms", [])))
print("winners:%d" % len(s.get("winners", [])))
print("current_evidence:%d" % len(s.get("current_evidence", [])))
print("certificate_history:%d" % len(s.get("certificate_history", [])))
print("roll_blocked_instruments:%d" % len(s.get("roll_blocked_instruments", [])))
' "$EXPORT_SRC")"
echo "exporter counts: $EXPORT_COUNTS"
echo "$EXPORT_COUNTS" | grep -q "instruments:3"
echo "$EXPORT_COUNTS" | grep -q "firms:2"
echo "$EXPORT_COUNTS" | grep -q "winners:12"
# MNQ.v.0 is exactly on the 14-day boundary; ES.v.0 is outside it.
echo "$EXPORT_COUNTS" | grep -q "roll_blocked_instruments:1"

EXPORT_HASH="$("$PY" -c '
import json,sys
s=json.load(open(sys.argv[1]))
print(s["instrument_snapshot_version"])
' "$EXPORT_SRC")"
EXPORT_HASH2="$("$PY" -c '
import json,sys
s=json.load(open(sys.argv[1]))
print(s["instrument_snapshot_version"])
' "$EXPORT_SRC2")"
[ "$EXPORT_HASH" = "$EXPORT_HASH2" ]

# Wrong expected database must be refused.
set +e
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$RUNTIME_DATABASE_URL" --expect-database "wrong-db"   --output /dev/null 2>/dev/null
WRONG_RC=$?
set -e
[ "$WRONG_RC" = 1 ]

# Run exporter → snapshot → sync dry-run → exact-hash apply → idempotent reapply.
SNAPSHOT2="/tmp/ft1098-catalog-snapshot-export-$$.json"
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py"   --input "$EXPORT_SRC" --output "$SNAPSHOT2"
chmod 0444 "$SNAPSHOT2"
HASH2="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT2")"
# Dry-run intentionally validates locally and never opens a database connection.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2" --database-url "$RUNTIME_DATABASE_URL" >/dev/null
# First publication must compare-and-swap from no current snapshot.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2"   --apply --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB"   --expect-current-hash none --confirm-hash "$HASH2"
# First publication used --expect-current-hash none; now reapply idempotently.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2"   --apply --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB"   --expect-current-hash "$HASH2" --confirm-hash "$HASH2" >/dev/null

# Exactly one current snapshot.
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current")" = 1 ]
# Denominator/target consistency.
[ "$(p -tAq -c "SELECT current_denominator FROM archetype_catalog_snapshots WHERE is_current")" = "$(p -tAq -c "SELECT count(DISTINCT archetype_key) FROM archetype_catalog_targets")" ]

# Every target persists the canonical hash inputs and its own scoped candidate
# maps; positive supplies cannot silently lose their mapping.
"$PY" - "$DATABASE_URL" "$ROOT" <<'PY'
import importlib.util, os, sys
from sqlalchemy import create_engine, text
url, root = sys.argv[1:]
path = os.path.join(root, 'scripts', 'archetype_catalog.py')
spec = importlib.util.spec_from_file_location('catalog_target_identity_check', path)
catalog = importlib.util.module_from_spec(spec); spec.loader.exec_module(catalog)
with create_engine(url).connect() as db:
    rows = db.execute(text("""
      SELECT archetype_key,target_id,target_identity,strategy_type_id,instrument_id,contract_scale,bracket_band,
             candidate_winner_ids,edge_candidate_winner_ids,candidate_supply,edge_validated_supply,identity_unavailable
      FROM archetype_catalog_targets
      WHERE snapshot_id=(SELECT id FROM archetype_catalog_snapshots WHERE is_current)
    """)).mappings().all()
assert rows, 'no persisted catalog targets'
for row in rows:
    target_id = row['target_id']
    assert not row['identity_unavailable'], f'identity unavailable for {target_id}'
    assert catalog.target_id_for_identity(row['target_identity']) == target_id, f'hash mismatch for {target_id}'
    assert all(row[field] == row['target_identity'][field] for field in catalog.TARGET_IDENTITY_FIELDS), f'scalar mismatch for {target_id}'
    assert row['candidate_winner_ids'] == sorted(set(row['candidate_winner_ids'])), f'candidate order/dup mismatch for {target_id}'
    assert row['edge_candidate_winner_ids'] == sorted(set(row['edge_candidate_winner_ids'])), f'edge candidate order/dup mismatch for {target_id}'
    assert row['candidate_supply'] == len(row['candidate_winner_ids']), f'candidate count mismatch for {target_id}'
    assert row['edge_validated_supply'] == len(row['edge_candidate_winner_ids']), f'edge count mismatch for {target_id}'
    assert not row['candidate_supply'] or row['candidate_winner_ids'], f'positive supply empty map for {target_id}'
    assert not row['edge_validated_supply'] or row['edge_candidate_winner_ids'], f'positive edge supply empty map for {target_id}'
assert any(row['candidate_supply'] > 0 for row in rows), 'no positive-supply target persisted'
assert any(row['candidate_supply'] > 0 and row['candidate_winner_ids'] for row in rows), 'no positive-supply candidate map persisted'
by_key = {}
for row in rows:
    by_key.setdefault(row['archetype_key'], []).append(row)
assert any(len({(row['strategy_type_id'], row['instrument_id']) for row in grouped}) > 1
           for grouped in by_key.values()), 'same-key exact target identities were collapsed'
PY

# This is the API target-read shape, executed after publication as the runtime
# role. It requires the three catalog grants plus the independently managed
# verdict source read, and must return the published target rows.
API_EQUIVALENT_ROWS="$(runtime_p -tAq <<'SQL'
WITH current_snapshot AS (
  SELECT id FROM archetype_catalog_snapshots WHERE is_current=true
)
SELECT count(*)
FROM archetype_catalog_targets t
JOIN current_snapshot s ON s.id=t.snapshot_id
LEFT JOIN archetype_verdicts av
  ON av.archetype_key=t.archetype_key
 AND av.key_schema_version=t.key_schema_version
 AND av.execution_fingerprint=t.execution_fingerprint
 AND av.fingerprint_schema_version=t.fingerprint_schema_version
LEFT JOIN LATERAL (
  SELECT event_type,resulting_lifecycle
  FROM archetype_certificate_events e
  WHERE e.archetype_key=t.archetype_key
    AND e.key_schema_version=t.key_schema_version
    AND e.execution_fingerprint=t.execution_fingerprint
    AND e.fingerprint_schema_version=t.fingerprint_schema_version
  ORDER BY e.created_at DESC,e.id DESC LIMIT 1
) ev ON true;
SQL
)"
[ "$API_EQUIVALENT_ROWS" -gt 0 ]
[ "$(runtime_p -tAq -c "SELECT count(*) FROM archetype_catalog_targets WHERE target_identity IS NOT NULL AND identity_unavailable=false")" -gt 0 ]

# No source/seat/account mutation after the full export→snapshot→sync pipeline.
SOURCE_CHECKSUM_AFTER="$(p -tAq -c "$SOURCE_CHECKSUM_SQL")"
SEAT_CHECKSUM_AFTER="$(p -tAq -c "$SEAT_CHECKSUM_SQL")"
ACCOUNT_CHECKSUM_AFTER="$(p -tAq -c "$ACCOUNT_CHECKSUM_SQL")"
[ "$SOURCE_CHECKSUM_BEFORE" = "$SOURCE_CHECKSUM_AFTER" ]
[ "$SEAT_CHECKSUM_BEFORE" = "$SEAT_CHECKSUM_AFTER" ]
[ "$ACCOUNT_CHECKSUM_BEFORE" = "$ACCOUNT_CHECKSUM_AFTER" ]

# --- #1099: unattended nightly publication ----------------------------------
# The scheduled wrapper publishes with no human reviewing the hash, so it runs
# --unattended --expect-current-hash auto. These cases prove the envelope is the
# thing that makes that safe: what it admits, what it refuses, and that a refusal
# leaves the published pointer exactly where it was.
current_hash() { p -tAq -c "SELECT snapshot_hash FROM archetype_catalog_snapshots WHERE is_current"; }
snapshot_rows() { p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots"; }
UNATTENDED_SRC="/tmp/ft1099-unattended-src-$$.json"
UNATTENDED_SNAPSHOT="/tmp/ft1099-unattended-snapshot-$$.json"
cleanup_unattended() { rm -f "$UNATTENDED_SRC" "$UNATTENDED_SNAPSHOT"; }
[ "$(current_hash)" = "$HASH2" ] || { echo "FAIL: #1099 cases expect the exporter publication to be current" >&2; exit 1; }
SNAPSHOTS_BEFORE="$(snapshot_rows)"

# `auto` skips the operator's hash review, so it is refused without --unattended.
set +e
AUTO_WITHOUT_UNATTENDED="$("$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2" \
  --apply --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash auto --confirm-hash "$HASH2" 2>&1)"
AUTO_WITHOUT_UNATTENDED_RC=$?
set -e
[ "$AUTO_WITHOUT_UNATTENDED_RC" -ne 0 ] || { echo 'FAIL: --expect-current-hash auto was accepted without --unattended' >&2; exit 1; }
printf '%s\n' "$AUTO_WITHOUT_UNATTENDED" | grep -Fq 'auto requires --unattended'

# Unchanged content is a no-op: same pointer, no extra snapshot row.
UNCHANGED_OUTPUT="$("$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2" \
  --apply --unattended --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash auto --confirm-hash "$HASH2")"
printf '%s\n' "$UNCHANGED_OUTPUT" | grep -Fq 'publication_mode=unattended'
printf '%s\n' "$UNCHANGED_OUTPUT" | grep -Fq "catalog_snapshot_unchanged"
! printf '%s\n' "$UNCHANGED_OUTPUT" | grep -Fq "catalog_snapshot_applied"
[ "$(current_hash)" = "$HASH2" ]
[ "$(snapshot_rows)" = "$SNAPSHOTS_BEFORE" ]

# A collapsing catalog is refused, and the published pointer does not move.
p -c "DELETE FROM instruments WHERE id='MNQ.v.0'" >/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_export.py" --database-url "$RUNTIME_DATABASE_URL" \
  --expect-database "$DB" --output "$UNATTENDED_SRC" 2>/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py" --input "$UNATTENDED_SRC" --output "$UNATTENDED_SNAPSHOT"
SHRUNK_HASH="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$UNATTENDED_SNAPSHOT")"
[ "$SHRUNK_HASH" != "$HASH2" ] || { echo 'FAIL: shrink fixture did not change catalog content' >&2; exit 1; }
set +e
SHRINK_OUTPUT="$("$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$UNATTENDED_SNAPSHOT" \
  --apply --unattended --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash auto --confirm-hash "$SHRUNK_HASH" 2>&1)"
SHRINK_RC=$?
set -e
[ "$SHRINK_RC" -eq 9 ] || { echo "FAIL: collapsing catalog should use typed refusal exit 9 (got $SHRINK_RC)" >&2; exit 1; }
printf '%s\n' "$SHRINK_OUTPUT" | grep -Eq 'unattended publication envelope refused: .*(target_count_shrink|denominator_shrink)'
[ "$(current_hash)" = "$HASH2" ]
[ "$(snapshot_rows)" = "$SNAPSHOTS_BEFORE" ]
rm -f "$UNATTENDED_SRC" "$UNATTENDED_SNAPSHOT"

# In-envelope drift is what the nightly run is for: it publishes, and the
# allocator's catalog gate then matches the hash it just verified.
p -c "INSERT INTO instruments VALUES ('MNQ.v.0', true, 5.0), ('GC.v.0', true, 10.0)" >/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_export.py" --database-url "$RUNTIME_DATABASE_URL" \
  --expect-database "$DB" --output "$UNATTENDED_SRC" 2>/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py" --input "$UNATTENDED_SRC" --output "$UNATTENDED_SNAPSHOT"
GROWN_HASH="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$UNATTENDED_SNAPSHOT")"
[ "$GROWN_HASH" != "$HASH2" ] || { echo 'FAIL: growth fixture did not change catalog content' >&2; exit 1; }

# ...but a schema-version move is exactly the kind of change that needs a human,
# even when the rest of the content drifted safely. (Identical content never
# reaches the envelope: it short-circuits as an unchanged no-op above.)
p -c "UPDATE archetype_catalog_snapshots SET key_schema_version='archetype-key/v0' WHERE is_current" >/dev/null
set +e
SCHEMA_MOVE_OUTPUT="$("$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$UNATTENDED_SNAPSHOT" \
  --apply --unattended --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash auto --confirm-hash "$GROWN_HASH" 2>&1)"
SCHEMA_MOVE_RC=$?
set -e
[ "$SCHEMA_MOVE_RC" -eq 9 ] || { echo "FAIL: schema move should use typed refusal exit 9 (got $SCHEMA_MOVE_RC)" >&2; exit 1; }
printf '%s\n' "$SCHEMA_MOVE_OUTPUT" | grep -Fq 'unattended publication envelope refused: key_schema_version_changed'
p -c "UPDATE archetype_catalog_snapshots SET key_schema_version='archetype-key/v1' WHERE is_current" >/dev/null
[ "$(current_hash)" = "$HASH2" ]
[ "$(snapshot_rows)" = "$SNAPSHOTS_BEFORE" ]

"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$UNATTENDED_SNAPSHOT" \
  --apply --unattended --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash auto --confirm-hash "$GROWN_HASH" | grep -Fq "catalog_snapshot_applied"
[ "$(current_hash)" = "$GROWN_HASH" ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current")" = 1 ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_targets WHERE snapshot_id=(SELECT id FROM archetype_catalog_snapshots WHERE is_current)")" -gt 0 ]
# Publication is catalog-only: no seat or account state moved under an unattended run.
[ "$SEAT_CHECKSUM_BEFORE" = "$(p -tAq -c "$SEAT_CHECKSUM_SQL")" ]
[ "$ACCOUNT_CHECKSUM_BEFORE" = "$(p -tAq -c "$ACCOUNT_CHECKSUM_SQL")" ]
# Restore the exporter publication as current for the fixture lifecycle block below.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2" \
  --apply --database-url "$RUNTIME_DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash "$GROWN_HASH" --confirm-hash "$HASH2" >/dev/null
[ "$(current_hash)" = "$HASH2" ]
cleanup_unattended

rm -f "$EXPORT_SRC" "$EXPORT_SRC2" "$SNAPSHOT2"

# Preserve the pre-existing fixture lifecycle test as a CAS replacement of the
# exporter publication, followed by an idempotent reapply of the fixture hash.
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py" \
  --input "$ROOT/scripts/__tests__/fixtures/archetype_catalog_source.json" \
  --output "$SNAPSHOT"
chmod 0444 "$SNAPSHOT"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" >/dev/null
HASH="$($PY -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT")"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" \
  --apply --database-url "$DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash "$HASH2" --confirm-hash "$HASH"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" \
  --apply --database-url "$DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash "$HASH" --confirm-hash "$HASH" >/dev/null
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current")" = 1 ]
[ "$(p -tAq -c "SELECT current_denominator FROM archetype_catalog_snapshots WHERE is_current")" = "$(p -tAq -c "SELECT count(DISTINCT archetype_key) FROM archetype_catalog_targets WHERE snapshot_id=(SELECT id FROM archetype_catalog_snapshots WHERE is_current)")" ]

# Exercise the real scoped verifier persistence path: proof stays immutable while
# exact-fingerprint divergence reopens, recertification appends, and a material
# fingerprint change supersedes without erasing history.
#
# #1326: a failing pooled gate alone no longer reopens a certified archetype — only
# positive divergence evidence does. The harness therefore passes a real divergent
# contributor row for the reopen step, and adds a final absence-of-evidence step that
# must LATCH instead of reopening. The producer's trailing metadata UPDATE needs these
# live_strategies columns; they are added here, AFTER the read-only exporter snapshot
# above, so no earlier assertion is disturbed.
p >/dev/null <<'SQL'
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS id integer;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS role text;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS archetype_key text;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS archetype_status text;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS updated_at timestamp;
SQL
"$PY" - "$DATABASE_URL" "$ROOT" <<'PY'
import datetime, importlib.util, os, sys
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
url, root = sys.argv[1:]
path = os.path.join(root, 'scripts', 'archetype_verify.py')
spec = importlib.util.spec_from_file_location('av_lifecycle_test', path)
av = importlib.util.module_from_spec(spec); spec.loader.exec_module(av)
Session = sessionmaker(bind=create_engine(url)); db = Session()
key = 'ES|standard|type:lifecycle_test|mid'
base = dict(pooled_matched=24, pooled_t0=0, pooled_regimes=2, distinct_seats=3,
            verified_seats=3, every_contributor_t0_zero=True)
def diverged_row(seat_id=9101):
    # #1326: positive divergence evidence — the only thing that may reopen a certified
    # archetype. seat_execution_status is in av.DIVERGENCE_STATUSES.
    return dict(archetype_key=key, live_strategy_id=seat_id, winner_id=None,
                seat_t0=0, seat_execution_status='exec_failed',
                last_signal_time=None, archetype_status='archetype_unverified')
def publish(at, status, rows=None):
    pooled = dict(base, status=status, reason=status)
    counts = av._persist_live_archetype_state(db, rows or [], {key: pooled}, at)
    db.commit()
    return counts
original_components = dict(av.EXECUTION_FINGERPRINT_COMPONENTS)
publish(datetime.datetime(2026,7,16,1), 'archetype_verified')
reopen_counts = publish(datetime.datetime(2026,7,16,2), 'archetype_unverified', [diverged_row()])
assert reopen_counts == {'latched': 0, 'diverged': 1, 'reopened': 1}, reopen_counts
publish(datetime.datetime(2026,7,16,3), 'archetype_verified')
av.EXECUTION_FINGERPRINT_COMPONENTS = dict(original_components,
    executor_order_translation='cross_trade_executor/vNEXT')
publish(datetime.datetime(2026,7,16,4), 'archetype_verified')
av.EXECUTION_FINGERPRINT_COMPONENTS = original_components
publish(datetime.datetime(2026,7,16,5), 'archetype_verified')
publish(datetime.datetime(2026,7,16,6), 'archetype_verified')
# #1326: same failing gate as step 2, but with NO divergence evidence — must latch.
latch_counts = publish(datetime.datetime(2026,7,16,7), 'archetype_unverified')
assert latch_counts == {'latched': 1, 'diverged': 0, 'reopened': 0}, latch_counts
db.close()
PY
EXPECTED_LIFECYCLE_EVENTS='certified,reopened,recertified,superseded,certified,superseded,recertified,latched'
ACTUAL_LIFECYCLE_EVENTS="$(p -tAq -c "SELECT string_agg(event_type,',' ORDER BY source_run_at,id) FROM archetype_certificate_events WHERE archetype_key='ES|standard|type:lifecycle_test|mid'")"
[ "$ACTUAL_LIFECYCLE_EVENTS" = "$EXPECTED_LIFECYCLE_EVENTS" ] || {
  echo "FAIL: lifecycle event sequence" >&2
  echo "  expected: $EXPECTED_LIFECYCLE_EVENTS" >&2
  echo "  actual:   $ACTUAL_LIFECYCLE_EVENTS" >&2
  exit 1
}
# #1326: the latched publication must leave the AUTHORITATIVE verdict row certified
# (inherit_archetype_bench_strategy reads status+lifecycle_status, not the event stream)
# and must stamp latched_at so an operator can tell latch-held from evidence-held.
# NOTE: `||` renders a boolean as 'true'/'false' (NOT the 't'/'f' that concat_ws yields).
# Verified by executing it — an unexecuted expected string is untested code.
LATCH_STATE="$(p -tAq -c "SELECT status||'/'||lifecycle_status||'/'||(latched_at IS NOT NULL) FROM archetype_verdicts WHERE archetype_key='ES|standard|type:lifecycle_test|mid'")"
EXPECTED_LATCH_STATE='archetype_verified/certified/true'
[ "$LATCH_STATE" = "$EXPECTED_LATCH_STATE" ] || {
  echo "FAIL: latched verdict row: expected $EXPECTED_LATCH_STATE, got $LATCH_STATE" >&2; exit 1; }
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid'")" = 2 ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid' AND superseded_at IS NOT NULL")" = 1 ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid' AND superseded_at IS NULL AND execution_fingerprint=(SELECT execution_fingerprint FROM archetype_verdicts WHERE archetype_key='ES|standard|type:lifecycle_test|mid')")" = 1 ]

echo 'catalog migration, provenance, immutable lifecycle, read-only exporter, and explicit sync passed on ephemeral PostgreSQL'
