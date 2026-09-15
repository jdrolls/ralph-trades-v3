#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ralph-1926-store-$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
command -v docker >/dev/null
PYTHON="${EVALUATION_TEST_PYTHON:-$ROOT/.venv312/bin/python}"
[[ -x "$PYTHON" ]]
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -p 127.0.0.1::5432 postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
p() { docker exec -i "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
p < "$ROOT/scripts/__tests__/fixtures/economic_tables_1926.sql" >/dev/null
p >/dev/null <<'SQL'
ALTER TABLE economic_model_epochs ADD PRIMARY KEY(id), ADD UNIQUE(epoch_key);
ALTER TABLE winner_economic_evaluations ADD PRIMARY KEY(id), ADD UNIQUE(evaluation_key);
CREATE TABLE runs (id uuid PRIMARY KEY, optimization_mode text NOT NULL);
CREATE TABLE winners (id uuid PRIMARY KEY, run_id uuid NOT NULL, winner_mode text NOT NULL);
CREATE VIEW economic_active_model_epoch AS SELECT e.id, 'active'::text AS state, now() AS event_at, 'test'::text AS actor, ''::text AS reason FROM economic_model_epochs e WHERE epoch_key='test-active-pa';
INSERT INTO economic_model_epochs(epoch_key,objective_identity,model_version,cost_model_version,fill_model_version,rule_version,source_revision,source_snapshot_id,source_snapshot_hash,data_as_of,effective_at)
VALUES('test-active-pa','pa:cash','m','c','f','r','source','pa-snapshot','pa-hash',now(),now());
SQL
p < "$ROOT/scripts/migrate_2026-09-15_1926_evaluation_publications.sql" >/dev/null
STORE_TEST_PORT="$(docker port "$CONTAINER" 5432 | sed 's/.*://')"
export STORE_TEST_PORT
PYTHONPATH="$ROOT/engine:$ROOT/scripts" "$PYTHON" - <<'PY'
import os
from dataclasses import asdict
from sqlalchemy import create_engine, text
from test_evaluation_publication_store import item, Context
from evaluation_publication_store import publish_report
context=Context()
replay=item(winner_id='00000000-0000-0000-0000-000000000001')
report=dict(source_revision='rev', purchase_context=asdict(context), replays=[replay], excluded=[], inventory_count=1)
engine=create_engine(f"postgresql://postgres:test@127.0.0.1:{int(os.environ['STORE_TEST_PORT'])}/postgres")
with engine.begin() as db:
    db.execute(text("INSERT INTO runs VALUES ('00000000-0000-0000-0000-000000000002','eval')"))
    db.execute(text("INSERT INTO winners VALUES ('00000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-000000000002','eval')"))
    first=publish_report(db, report, context, 'rev')
with engine.begin() as db:
    assert publish_report(db, report, context, 'rev') == first
    assert db.execute(text('SELECT count(*) FROM winner_economic_evaluations')).scalar_one() == 1
    assert db.execute(text('SELECT count(*) FROM opportunity_readable_epochs')).scalar_one() == 2
    assert db.execute(text("SELECT count(*) FROM opportunity_readable_epochs WHERE publication_state='active_pa'")).scalar_one() == 1
    stored=db.execute(text('SELECT lifecycle_result,lifecycle_starts,evaluation_fees,data_as_of,data_end_at FROM winner_economic_evaluations')).mappings().one()
    assert 'lifecycle_starts' not in stored['lifecycle_result']
    assert len(stored['lifecycle_starts']) == 1
    assert stored['evaluation_fees'] == 0
    assert stored['data_as_of'] == stored['data_end_at']
print('PASS production-shaped store INSERT, closure, idempotent retry and PA coexistence')
PY
