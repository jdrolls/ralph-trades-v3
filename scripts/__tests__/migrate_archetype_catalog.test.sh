#!/usr/bin/env bash
# Disposable-only #1098 migration/sync check. Never uses host psql or port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1098_catalog_test_$$"; DB=ft1098; PW=ft1098
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; rm -f /tmp/ft1098-catalog-snapshot-$$.json /tmp/ft1098-catalog-export-$$.json /tmp/ft1098-catalog-export2-$$.json /tmp/ft1098-catalog-snapshot-export-$$.json; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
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

[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificate_events")" = 2 ]
[ "$(p -tAq -c "SELECT count(*) FROM information_schema.tables WHERE table_name IN ('archetype_catalog_snapshots','archetype_catalog_targets','archetype_certificate_events')")" = 3 ]
[ "$(p -tAq -c "SELECT fingerprint_schema_version FROM archetype_verdicts WHERE execution_fingerprint LIKE 'legacy:%'")" = execution-fingerprint/legacy-v0 ]
[ "$(p -tAq -c "SELECT execution_fingerprint||'|'||source_verifier_run_id FROM archetype_verdicts WHERE archetype_key='ES|standard|type:trend|mid'")" = "$SEMANTIC_FP|archetype_verify/v1" ]
[ "$(p -tAq -c "SELECT contributing_seat_ids::text FROM archetype_certificate_events WHERE execution_fingerprint='$SEMANTIC_FP'")" = '[1, 2, 3]' ]
[ "$(p -tAq -c "SELECT count(*) FROM information_schema.columns WHERE table_name='archetype_shadow_verdicts' AND column_name IN ('key_schema_version','execution_fingerprint','fingerprint_schema_version')")" = 3 ]

PORT="$(docker port "$C" 5432/tcp | sed 's/.*://')"
DATABASE_URL="postgresql+psycopg2://postgres:$PW@127.0.0.1:$PORT/$DB"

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
  ('w-orb', 1, 'ES.v.0', 'orb', 0.5, '{"sl_ticks": 12}'::jsonb, 'edge_validated', 500, 25, 0.8, 'eval'),
  ('w-trend', 2, 'ES.v.0', 'trend', 1.0, '{"sl_ticks": 20}'::jsonb, 'edge_pending', 800, 40, 0.9, 'eval'),
  ('w-rsi', 1, 'MNQ.v.0', 'rsi_bounce', 0.5, '{"sl_ticks": 8}'::jsonb, 'edge_validated', 350, 20, 0.7, 'eval');
INSERT INTO forward_test_bench VALUES ('w-trend', 'testing');
INSERT INTO live_strategies VALUES ('w-rsi', true);
INSERT INTO prop_farm_accounts VALUES ('acct-1', 'apex', 'active');
SQL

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
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$DATABASE_URL" --expect-database "$DB"   --output "$EXPORT_SRC" 2>/dev/null
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$DATABASE_URL" --expect-database "$DB"   --output "$EXPORT_SRC2" 2>/dev/null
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
echo "$EXPORT_COUNTS" | grep -q "winners:3"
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
"$PY" "$ROOT/scripts/archetype_catalog_export.py"   --database-url "$DATABASE_URL" --expect-database "wrong-db"   --output /dev/null 2>/dev/null
WRONG_RC=$?
set -e
[ "$WRONG_RC" = 1 ]

# Run exporter → snapshot → sync dry-run → exact-hash apply → idempotent reapply.
SNAPSHOT2="/tmp/ft1098-catalog-snapshot-export-$$.json"
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py"   --input "$EXPORT_SRC" --output "$SNAPSHOT2"
chmod 0444 "$SNAPSHOT2"
HASH2="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT2")"
# Dry-run (default) should validate without applying.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2" >/dev/null
# First publication must compare-and-swap from no current snapshot.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2"   --apply --database-url "$DATABASE_URL" --expect-database "$DB"   --expect-current-hash none --confirm-hash "$HASH2" 2>/dev/null
# First publication used --expect-current-hash none; now reapply idempotently.
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT2"   --apply --database-url "$DATABASE_URL" --expect-database "$DB"   --expect-current-hash "$HASH2" --confirm-hash "$HASH2" >/dev/null

# Exactly one current snapshot.
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current")" = 1 ]
# Denominator/target consistency.
[ "$(p -tAq -c "SELECT current_denominator FROM archetype_catalog_snapshots WHERE is_current")" = "$(p -tAq -c "SELECT count(DISTINCT archetype_key) FROM archetype_catalog_targets")" ]

# No source/seat/account mutation after the full export→snapshot→sync pipeline.
SOURCE_CHECKSUM_AFTER="$(p -tAq -c "$SOURCE_CHECKSUM_SQL")"
SEAT_CHECKSUM_AFTER="$(p -tAq -c "$SEAT_CHECKSUM_SQL")"
ACCOUNT_CHECKSUM_AFTER="$(p -tAq -c "$ACCOUNT_CHECKSUM_SQL")"
[ "$SOURCE_CHECKSUM_BEFORE" = "$SOURCE_CHECKSUM_AFTER" ]
[ "$SEAT_CHECKSUM_BEFORE" = "$SEAT_CHECKSUM_AFTER" ]
[ "$ACCOUNT_CHECKSUM_BEFORE" = "$ACCOUNT_CHECKSUM_AFTER" ]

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
def publish(at, status):
    pooled = dict(base, status=status, reason=status)
    av._persist_live_archetype_state(db, [], {key: pooled}, at); db.commit()
original_components = dict(av.EXECUTION_FINGERPRINT_COMPONENTS)
publish(datetime.datetime(2026,7,16,1), 'archetype_verified')
publish(datetime.datetime(2026,7,16,2), 'archetype_unverified')
publish(datetime.datetime(2026,7,16,3), 'archetype_verified')
av.EXECUTION_FINGERPRINT_COMPONENTS = dict(original_components,
    executor_order_translation='cross_trade_executor/vNEXT')
publish(datetime.datetime(2026,7,16,4), 'archetype_verified')
av.EXECUTION_FINGERPRINT_COMPONENTS = original_components
publish(datetime.datetime(2026,7,16,5), 'archetype_verified')
publish(datetime.datetime(2026,7,16,6), 'archetype_verified')
db.close()
PY
[ "$(p -tAq -c "SELECT string_agg(event_type,',' ORDER BY source_run_at,id) FROM archetype_certificate_events WHERE archetype_key='ES|standard|type:lifecycle_test|mid'")" = 'certified,reopened,recertified,superseded,certified,superseded,recertified' ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid'")" = 2 ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid' AND superseded_at IS NOT NULL")" = 1 ]
[ "$(p -tAq -c "SELECT count(*) FROM archetype_certificates WHERE archetype_key='ES|standard|type:lifecycle_test|mid' AND superseded_at IS NULL AND execution_fingerprint=(SELECT execution_fingerprint FROM archetype_verdicts WHERE archetype_key='ES|standard|type:lifecycle_test|mid')")" = 1 ]

echo 'catalog migration, provenance, immutable lifecycle, read-only exporter, and explicit sync passed on ephemeral PostgreSQL'
