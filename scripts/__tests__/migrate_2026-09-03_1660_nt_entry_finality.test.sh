#!/usr/bin/env bash
# Hermetic PostgreSQL contract for #1660 finality migration. Never uses host DB.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FOUNDATION="$ROOT/scripts/migrate_2026-09-02_1659_1660_execution_evidence_foundation.sql"
MIGRATION="$ROOT/scripts/migrate_2026-09-03_1660_nt_entry_finality.sql"
CONTAINER="ralph-1660-finality-test-$$"
DB="nt_entry_finality"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
[[ -f "$FOUNDATION" && -f "$MIGRATION" ]] || { echo 'FAIL: required migration missing'; exit 1; }
# Migration must not impose a migration-wide deadline or historical table scan.
! grep -Eq 'SET[[:space:]]+lock_timeout|UPDATE[[:space:]]+.*nt_order_events' "$MIGRATION" \
  || { echo 'FAIL: migration contains forbidden global lock timeout or backfill'; exit 1; }
! grep -q 'char(64)' "$MIGRATION" || { echo 'FAIL: migration uses padded char fingerprint'; exit 1; }

docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null
p() { docker exec -i "$CONTAINER" psql -X -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
q() { docker exec "$CONTAINER" psql -X -U postgres -d "$DB" -tAq -c "$1"; }
docker exec "$CONTAINER" createdb -U postgres "$DB"
p >/dev/null <<'SQL'
CREATE ROLE ralph LOGIN;
CREATE TABLE live_orders (id integer PRIMARY KEY, status text NOT NULL DEFAULT 'Sent', filled_at timestamptz, error_message text, decision_fingerprint text, live_strategy_id integer);
CREATE TABLE nt_executions (id integer PRIMARY KEY, execution_id text NOT NULL UNIQUE, order_id text, account text NOT NULL, instrument text NOT NULL DEFAULT 'M2K SEP26', side text NOT NULL DEFAULT 'Short', quantity integer NOT NULL DEFAULT 1, nt_time timestamptz NOT NULL);
CREATE TABLE nt_order_events (id integer PRIMARY KEY, order_id text NOT NULL DEFAULT 'NT-1', account text NOT NULL, instrument text NOT NULL DEFAULT 'M2K SEP26', order_action text, quantity integer, nt_time timestamptz NOT NULL, order_state text NOT NULL, raw_json jsonb);
CREATE TABLE live_strategies (id integer PRIMARY KEY, is_enabled boolean NOT NULL DEFAULT true, role text NOT NULL DEFAULT 'live', sim_account_id integer);
CREATE TABLE sim_accounts (id integer PRIMARY KEY, role text NOT NULL DEFAULT 'copy_master');
INSERT INTO live_orders(id) VALUES (1);
SQL
# Establish actual #1659/#1660 prerequisite schema first.
p < "$FOUNDATION" >/dev/null
p < "$MIGRATION" >/dev/null
p < "$MIGRATION" >/dev/null

# Parse and plan the actual fair-batch query against a faithful local schema.
# PREPARE catches SQL scope errors such as ORDER BY a UNION column that was not
# emitted by either branch; no production DB or external service is involved.
python3 - "$ROOT/services/nt-webhook/finality.py" <<'PY' | p >/dev/null
import ast
import sys

path = sys.argv[1]
tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
for node in ast.walk(tree):
    if isinstance(node, ast.Assign) and any(getattr(target, "id", None) == "_INTENTS_SQL" for target in node.targets):
        sql = node.value.value
        break
else:
    raise SystemExit("_INTENTS_SQL not found")
if sql.count("%s") != 2:
    raise SystemExit(f"expected two batch placeholders, found {sql.count('%s')}")
sql = sql.replace("%s", "$1", 1).replace("%s", "$2", 1)
print("PREPARE finality_intent_batch(integer, integer) AS")
print(sql.strip() + ";")
print("DEALLOCATE finality_intent_batch;")
PY

expect() { [[ "$1" == "$2" ]] || { echo "FAIL: expected [$2], got [$1]"; exit 1; }; }
# Insert after both migrations, then prove terminal transition, text checks, and ACL.
p >/dev/null <<'SQL'
INSERT INTO execution_intents(id, live_order_id, source_account, canonical_contract, requested_action, requested_quantity, created_at)
VALUES ('00000000-0000-0000-0000-000000001660', 1, 'SimCT-Tradeify-3', 'M2K 09-26', 'Sell', 1, now());
UPDATE execution_intents SET finality_state='filled', finalized_at=now()
 WHERE id='00000000-0000-0000-0000-000000001660';
SQL
if p -c "UPDATE execution_intents SET finality_state='rejected' WHERE id='00000000-0000-0000-0000-000000001660'" >/dev/null 2>&1; then
  echo 'FAIL: terminal finality transition was accepted'; exit 1
fi
if p -c "INSERT INTO nt_order_events(id, account, nt_time, order_state, decision_fingerprint) VALUES (1, 'a', now(), 'Rejected', repeat('a',63))" >/dev/null 2>&1; then
  echo 'FAIL: short fingerprint was accepted'; exit 1
fi
p -c "INSERT INTO nt_order_events(id, account, nt_time, order_state, decision_fingerprint) VALUES (2, 'a', now(), 'Rejected', repeat('a',64))" >/dev/null
p -c "INSERT INTO execution_finality_events(execution_intent_id, finality_state, evidence_fingerprint) VALUES ('00000000-0000-0000-0000-000000001660', 'filled', repeat('b',64))" >/dev/null
# Retention cleanup is deliberately DELETE-lock based: ralph retains no UPDATE
# privilege on the append-only audit table, yet can remove only a bounded expired
# batch. This is the production ACL contract for finality._purge.
p >/dev/null <<'SQL'
INSERT INTO execution_finality_events(execution_intent_id, finality_state, evidence_fingerprint, created_at)
VALUES
  ('00000000-0000-0000-0000-000000001660', 'uncertain', repeat('c', 64), NOW() - INTERVAL '91 days'),
  ('00000000-0000-0000-0000-000000001660', 'uncertain', repeat('d', 64), NOW() - INTERVAL '91 days');
SET ROLE ralph;
WITH expired AS (
    SELECT id
      FROM execution_finality_events
     WHERE created_at < NOW() - make_interval(days => 90)
     ORDER BY id
     LIMIT 1
)
DELETE FROM execution_finality_events AS event
 USING expired
 WHERE event.id = expired.id
   AND event.created_at < NOW() - make_interval(days => 90);
RESET ROLE;
SQL
expect "$(q "SELECT has_table_privilege('ralph','public.execution_finality_events','INSERT') AND has_table_privilege('ralph','public.execution_intents','UPDATE') AND has_table_privilege('ralph','public.nt_executions','SELECT');")" 't'
expect "$(q "SELECT has_table_privilege('ralph','public.execution_finality_events','UPDATE');")" 'f'
expect "$(q "SELECT count(*) FROM execution_finality_events WHERE created_at < NOW() - INTERVAL '90 days';")" '1'
expect "$(q "SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name='execution_intents' AND column_name='native_order_id';")" 'text'
expect "$(q "SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name='nt_order_events' AND column_name='native_reason';")" 'text'
expect "$(q "SELECT count(*) FROM pg_constraint WHERE conrelid IN ('public.execution_intents'::regclass, 'public.nt_order_events'::regclass, 'public.execution_finality_events'::regclass) AND conname IN ('execution_intents_finality_state_known', 'execution_intents_finality_timestamp_invariant', 'nt_order_events_decision_fingerprint_hex', 'execution_finality_events_state_known', 'execution_finality_events_evidence_ids_array', 'execution_finality_events_fingerprint_hex', 'execution_finality_events_idempotent');")" '7'
expect "$(q "SELECT count(*) FROM pg_trigger WHERE tgrelid='public.execution_intents'::regclass AND tgname='trg_execution_intents_finality_transition' AND NOT tgisinternal;")" '1'
echo 'ALL #1660 FINALITY MIGRATION CHECKS PASSED'
