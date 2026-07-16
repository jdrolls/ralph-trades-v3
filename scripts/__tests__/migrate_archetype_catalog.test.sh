#!/usr/bin/env bash
# Disposable-only #1098 migration/sync check. Never uses host psql or port 5432.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"; C="ft1098_catalog_test_$$"; DB=ft1098; PW=ft1098
cleanup(){ docker rm -f "$C" >/dev/null 2>&1 || true; rm -f /tmp/ft1098-catalog-snapshot-$$.json; }; trap cleanup EXIT
docker run -d --name "$C" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$C" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
docker exec -e PGPASSWORD="$PW" "$C" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null
p(){ docker exec -e PGPASSWORD="$PW" -i "$C" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
SNAPSHOT="/tmp/ft1098-catalog-snapshot-$$.json"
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
p >/dev/null <<'SQL'
UPDATE archetype_verdicts SET
 key_schema_version='archetype-key/v1',fingerprint_schema_version='execution-fingerprint/v1',
 execution_fingerprint='sha256:semantic',lifecycle_status='certified',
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
[ "$(p -tAq -c "SELECT execution_fingerprint||'|'||source_verifier_run_id FROM archetype_verdicts WHERE archetype_key='ES|standard|type:trend|mid'")" = 'sha256:semantic|archetype_verify/v1' ]
[ "$(p -tAq -c "SELECT contributing_seat_ids::text FROM archetype_certificate_events WHERE execution_fingerprint='sha256:semantic'")" = '[1, 2, 3]' ]
[ "$(p -tAq -c "SELECT count(*) FROM information_schema.columns WHERE table_name='archetype_shadow_verdicts' AND column_name IN ('key_schema_version','execution_fingerprint','fingerprint_schema_version')")" = 3 ]

PY="$ROOT/engine/.venv/bin/python3"; [ -x "$PY" ] || PY=python3
"$PY" "$ROOT/scripts/archetype_catalog_snapshot.py" \
  --input "$ROOT/scripts/__tests__/fixtures/archetype_catalog_source.json" \
  --output "$SNAPSHOT"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" >/dev/null
HASH="$($PY -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT")"
PORT="$(docker port "$C" 5432/tcp | sed 's/.*://')"
DATABASE_URL="postgresql+psycopg2://postgres:$PW@127.0.0.1:$PORT/$DB"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" \
  --apply --database-url "$DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash none --confirm-hash "$HASH"
"$PY" "$ROOT/scripts/archetype_catalog_sync.py" "$SNAPSHOT" \
  --apply --database-url "$DATABASE_URL" --expect-database "$DB" \
  --expect-current-hash "$HASH" --confirm-hash "$HASH" >/dev/null
[ "$(p -tAq -c "SELECT count(*) FROM archetype_catalog_snapshots WHERE is_current")" = 1 ]
[ "$(p -tAq -c "SELECT current_denominator FROM archetype_catalog_snapshots WHERE is_current")" = "$(p -tAq -c "SELECT count(DISTINCT archetype_key) FROM archetype_catalog_targets")" ]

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

echo 'catalog migration, provenance, immutable lifecycle, and explicit sync passed on ephemeral PostgreSQL'
