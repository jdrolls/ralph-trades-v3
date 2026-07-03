#!/usr/bin/env bash
# scripts/__tests__/migrate_backfill_discovery_data_end.test.sh
#
# Verifies the #869 discovery_data_end backfill migration on an EPHEMERAL
# postgres:16 Docker container — ZERO risk to the production `ralph` DB. Spins a
# throwaway container, loads a minimal winners + forward_test_bench fixture, applies
# scripts/migrate_2026-07-03_backfill_discovery_data_end.sql, and asserts every
# backfill rule. Auto-removes the container on exit.
#
# Requirements: a host with `docker`. Run as:
#   bash scripts/__tests__/migrate_backfill_discovery_data_end.test.sh
#
# Acceptance criteria (issue #869):
#   AC1  NULL boundary + no bench row  -> discovery_data_end = created_at
#   AC2  NULL boundary + bench rows    -> discovery_data_end = MAX(training_end) (bench preferred)
#   AC3  existing boundary             -> preserved (untouched)
#   AC4  zero winners left with NULL discovery_data_end + migration self-verify NOTICE OK
#   AC5  idempotent: a second apply is a clean no-op (self-verify still OK)

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-03_backfill_discovery_data_end.sql}"
IMAGE="${IMAGE:-postgres:16}"

command -v docker >/dev/null 2>&1 || { echo "SKIP: docker not available on this host"; exit 0; }

CID=""
cleanup() { [ -n "$CID" ] && docker stop "$CID" >/dev/null 2>&1 || true; }
trap cleanup EXIT

FAILS=0
check() { # check "<label>" "<expected>" "<actual>"
  if [ "$2" = "$3" ]; then echo "  PASS $1"; else echo "  FAIL $1 (expected='$2' actual='$3')"; FAILS=$((FAILS+1)); fi
}

CID=$(docker run -d --rm -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t "$IMAGE") || { echo "FAIL: could not start container"; exit 1; }
# Readiness: poll an ACTUAL query, not just pg_isready — postgres restarts once during
# first-time init, so pg_isready can pass on the bootstrap listener before the `t` DB is
# truly serving, and the first real query then lands empty.
READY=""
for _ in $(seq 1 45); do
  if [ "$(docker exec "$CID" psql -U postgres -d t -tA -c 'SELECT 1' 2>/dev/null)" = "1" ]; then READY=1; break; fi
  sleep 1
done
[ -n "$READY" ] || { echo "FAIL: postgres did not become ready"; exit 1; }

# Confirm we are on the ephemeral test DB, never prod (DB-safety rule 2). Over the
# docker-exec unix socket inet_server_port() is NULL, so assert on the DB name — the
# throwaway container's DB is 't'; the prod ralph DB is 'ralph' on a different host.
CURDB=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT current_database();")
[ "$CURDB" = "t" ] || { echo "FAIL: unexpected DB target '$CURDB' (expected ephemeral 't') — aborting"; exit 1; }

docker exec -i "$CID" psql -U postgres -d t -q <<'SQL'
CREATE TABLE winners (id uuid PRIMARY KEY, discovery_data_end timestamp, created_at timestamp NOT NULL);
CREATE TABLE forward_test_bench (winner_id uuid, backtest_training_end_date date);
-- W1: NULL boundary, no bench row  -> backfill to created_at
INSERT INTO winners VALUES ('11111111-1111-1111-1111-111111111111', NULL, '2026-06-30 10:00:00');
-- W2: NULL boundary, bench rows    -> backfill to MAX(training_end)=2026-05-20 (preferred over created_at)
INSERT INTO winners VALUES ('22222222-2222-2222-2222-222222222222', NULL, '2026-06-29 10:00:00');
INSERT INTO forward_test_bench VALUES ('22222222-2222-2222-2222-222222222222', '2026-05-10');
INSERT INTO forward_test_bench VALUES ('22222222-2222-2222-2222-222222222222', '2026-05-20');
-- W3: existing boundary            -> preserved
INSERT INTO winners VALUES ('33333333-3333-3333-3333-333333333333', '2026-01-15 00:00:00', '2026-01-14 09:00:00');
SQL

docker cp "$MIG" "$CID":/tmp/m.sql >/dev/null

echo "--- AC1-4: apply pass 1 ---"
APPLY1=$(docker exec "$CID" psql -U postgres -d t -v ON_ERROR_STOP=1 -f /tmp/m.sql 2>&1)
echo "$APPLY1" | grep -qE "#869 backfill OK" && echo "  PASS self-verify NOTICE OK" || { echo "  FAIL self-verify NOTICE missing"; FAILS=$((FAILS+1)); }
echo "$APPLY1" | grep -qE "COMMIT" && echo "  PASS committed" || { echo "  FAIL not committed"; FAILS=$((FAILS+1)); }

W1=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT discovery_data_end FROM winners WHERE id='11111111-1111-1111-1111-111111111111';")
W2=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT discovery_data_end FROM winners WHERE id='22222222-2222-2222-2222-222222222222';")
W3=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT discovery_data_end FROM winners WHERE id='33333333-3333-3333-3333-333333333333';")
NULLS=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT COUNT(*) FROM winners WHERE discovery_data_end IS NULL;")
check "AC1 W1=created_at"                 "2026-06-30 10:00:00" "$W1"
check "AC2 W2=bench MAX(training_end)"     "2026-05-20 00:00:00" "$W2"
check "AC3 W3=existing preserved"          "2026-01-15 00:00:00" "$W3"
check "AC4 zero NULL boundaries remain"    "0"                   "$NULLS"

echo "--- AC5: idempotent re-run ---"
APPLY2=$(docker exec "$CID" psql -U postgres -d t -v ON_ERROR_STOP=1 -f /tmp/m.sql 2>&1)
echo "$APPLY2" | grep -qE "#869 backfill OK" && echo "  PASS re-run self-verify OK" || { echo "  FAIL re-run self-verify"; FAILS=$((FAILS+1)); }
NULLS2=$(docker exec "$CID" psql -U postgres -d t -tA -c "SELECT COUNT(*) FROM winners WHERE discovery_data_end IS NULL;")
check "AC5 still zero NULLs after re-run"  "0"                   "$NULLS2"

echo "================================================================"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS — #869 backfill migration verified"; exit 0
else echo "FAILED — $FAILS assertion(s) failed"; exit 1; fi
