#!/usr/bin/env bash
# #723 guarded archetype-inheritance migration test on disposable PostgreSQL.

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="$ROOT/scripts/migrate_2026-07-15_activate_archetype_inheritance.sql"
CONTAINER="${CONTAINER:-ft723_inherit_test}"
IMAGE="${IMAGE:-postgres:16}"
PW=ft723test
DB=ft723
PASS=0
ok() { PASS=$((PASS+1)); echo "  ✓ $*"; }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -tAq -c "$1"; }

command -v docker >/dev/null 2>&1 || die "docker unavailable"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

psql_db >/dev/null <<'SQL' || die "schema seed"
CREATE TABLE winners(id uuid PRIMARY KEY, edge_status text NOT NULL);
CREATE TABLE live_strategies(
 id integer PRIMARY KEY, winner_id uuid NOT NULL, role text NOT NULL, is_enabled boolean NOT NULL,
 execution_status text NOT NULL, execution_verified_at timestamp, archetype_key text,
 archetype_status text, inherited_status text, fail_reason text, updated_at timestamp DEFAULT now(),
 t0_count integer NOT NULL DEFAULT 0, matched_trades integer NOT NULL DEFAULT 0,
 regime_buckets_covered integer NOT NULL DEFAULT 0
);
CREATE TABLE live_positions(id serial PRIMARY KEY, live_strategy_id integer, closed_at timestamp);
CREATE TABLE archetype_shadow_verdicts(
 id bigserial PRIMARY KEY, run_at timestamp NOT NULL, archetype_key text NOT NULL,
 live_strategy_id integer NOT NULL, winner_id uuid NOT NULL, archetype_status text, inherited_status text,
 seat_edge_status text, seat_t0 integer, seat_matched integer
);
CREATE OR REPLACE FUNCTION test_transition_guard() RETURNS trigger AS $$
BEGIN
 IF NEW.execution_status='execution_verified' AND NEW.execution_verified_at IS NULL THEN
   RAISE EXCEPTION 'verified_at required';
 END IF;
 IF OLD.execution_status <> NEW.execution_status
    AND NOT ((OLD.execution_status='verifying' AND NEW.execution_status='execution_verified')
         OR (OLD.execution_status='execution_verified' AND NEW.execution_status='verifying')) THEN
   RAISE EXCEPTION 'illegal transition % -> %', OLD.execution_status, NEW.execution_status;
 END IF;
 RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER test_transition BEFORE UPDATE ON live_strategies
 FOR EACH ROW EXECUTE FUNCTION test_transition_guard();

INSERT INTO winners VALUES
 ('a0000000-0000-0000-0000-000000000001','edge_validated'),
 ('a0000000-0000-0000-0000-000000000002','pending');
INSERT INTO live_strategies(id,winner_id,role,is_enabled,execution_status,t0_count,matched_trades,regime_buckets_covered) VALUES
 (1,'a0000000-0000-0000-0000-000000000001','bench',true,'verifying',0,5,1),
 (2,'a0000000-0000-0000-0000-000000000001','bench',true,'verifying',0,5,1),
 (3,'a0000000-0000-0000-0000-000000000002','bench',true,'verifying',0,5,1),
 (4,'a0000000-0000-0000-0000-000000000001','bench',true,'verifying',0,5,1),
 (5,'a0000000-0000-0000-0000-000000000001','bench',true,'verifying',0,4,1);
INSERT INTO live_positions(live_strategy_id,closed_at) VALUES (4,NULL);
SQL
ok "minimal guarded schema seeded"

psql_db < "$MIG" >/dev/null || die "migration apply"
ok "migration applies and self-verifies"

psql_db >/dev/null <<'SQL' || die "verdict seed"
INSERT INTO archetype_verdicts VALUES
 ('MNQ|standard|stop_breakout|tight','archetype_verified',25,0,2,3,3,true,'2026-07-15 12:00:00','fixture',now());
UPDATE live_strategies SET archetype_key='MNQ|standard|stop_breakout|tight';
INSERT INTO archetype_shadow_verdicts
 (run_at,archetype_key,live_strategy_id,winner_id,archetype_status,inherited_status,seat_edge_status,seat_t0,seat_matched)
SELECT '2026-07-15 12:00:00','MNQ|standard|stop_breakout|tight',id,winner_id,
       'archetype_verified','inherit_execution_verified','edge_validated',0,matched_trades
FROM live_strategies;
SQL

PROMOTED=$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(1,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")
[ "$PROMOTED" = t ] || die "valid seat did not promote"
[ "$(scalar "SELECT execution_status FROM live_strategies WHERE id=1")" = execution_verified ] || die "status not verified"
[ "$(scalar "SELECT inherited_status FROM live_strategies WHERE id=1")" = inherited_from_archetype ] || die "provenance missing"
[ "$(scalar "SELECT role||':'||is_enabled FROM live_strategies WHERE id=1")" = bench:true ] || die "role/enabled changed"
ok "valid exact-key seat inherits; provenance set; role/enabled unchanged"

psql_db -c "UPDATE live_strategies SET execution_status='verifying' WHERE id=1" >/dev/null
[ "$(scalar "SELECT inherited_status FROM live_strategies WHERE id=1")" = inheritance_revoked ] || die "demotion retained inherited provenance"
ok "verification revocation also revokes inherited provenance"

[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(2,'WRONG','2026-07-15 12:00:00','test')")" = f ] || die "wrong key promoted"
[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(2,'MNQ|standard|stop_breakout|tight','2026-07-14 12:00:00','test')")" = f ] || die "stale run promoted"
ok "wrong key and stale run fail closed"

UPDATE_ID=$(scalar "UPDATE live_strategies SET winner_id='a0000000-0000-0000-0000-000000000002' WHERE id=2 RETURNING id")
[ "$UPDATE_ID" = 2 ] || die "identity-change fixture failed"
[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(2,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")" = f ] || die "stale winner identity promoted"
ok "same-run proof is pinned to the seat's current winner identity"

[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(3,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")" = f ] || die "non-edge winner promoted"
[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(4,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")" = f ] || die "open-position seat promoted"
[ "$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(5,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")" = f ] || die "below-floor seat promoted"
ok "edge, open-position, and per-seat evidence guards fail closed"

psql_db -c "UPDATE archetype_verdicts SET pooled_matched=19 WHERE archetype_key='MNQ|standard|stop_breakout|tight'" >/dev/null
INSERTED=$(scalar "SELECT promoted FROM inherit_archetype_bench_strategy(2,'MNQ|standard|stop_breakout|tight','2026-07-15 12:00:00','test')")
[ "$INSERTED" = f ] || die "below-floor pooled verdict promoted"
ok "database rechecks pooled floors instead of trusting status literal"

echo "═══ #723 archetype-inheritance migration PASSED ($PASS checks) ═══"
