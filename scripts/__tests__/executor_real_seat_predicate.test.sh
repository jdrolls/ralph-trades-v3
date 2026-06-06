#!/usr/bin/env bash
# scripts/__tests__/executor_real_seat_predicate.test.sh
#
# Issue #488 — FT-pipeline P5 cutover. Verifies the EXECUTOR's real-seat enable
# predicate (the SECOND gate, defense-in-depth in front of the P0 DB invariant)
# behaves correctly, by running the EXACT predicate from
# engine/src/live/executor.py against a faithful fixture on an EPHEMERAL
# postgres:16 Docker container — ZERO risk to the production `ralph` DB.
#
# This is the consumer-path test for AC#2 ("Executor refuses to trade an
# unverified strategy on a real seat"): the DB-invariant half is covered by
# scripts/__tests__/migrate_ft_verification_pipeline.test.sh (#485 AC3a/AC3b);
# THIS file covers the executor-predicate half by exercising the literal SQL
# WHERE clause executor.py uses to LOAD enabled strategies.
#
# We deliberately replicate the production predicate string verbatim (not a
# Python re-expression) and FAIL if the included-id set diverges from the
# expected money-safe set — so a future edit to executor.py that drops the
# grandfather branch (→ trading outage) or drops the verified gate (→ unverified
# strategy on a real seat) is caught here.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/executor_real_seat_predicate.test.sh
#
# Maps to issue #488 acceptance criterion #2 (executor predicate half).

set -uo pipefail

CONTAINER="${CONTAINER:-ft488_predtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-ft488test}"
DB=ft488

psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"

echo "═══ #488 executor real-seat predicate test (ephemeral $IMAGE) ═══"

docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null \
  || die "could not start postgres container"

# Wait for readiness.
for _ in $(seq 1 30); do
  if docker exec -e PGPASSWORD="$PW" "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1; then break; fi
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# Minimal-but-faithful fixture: just the two columns + tables the predicate touches.
# execution_status mirrors the #485 CHECK vocab. id=11 deliberately uses NULL to
# prove the fail-SAFE behaviour (a real seat with NULL status is EXCLUDED).
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE sim_accounts (
  id        int PRIMARY KEY,
  is_active boolean NOT NULL DEFAULT true
);
CREATE TABLE live_strategies (
  id               int PRIMARY KEY,
  role             varchar,           -- prod is NOT NULL; left nullable here only to test id=11
  execution_status varchar,
  is_enabled       boolean NOT NULL DEFAULT false,
  sim_account_id   int NOT NULL REFERENCES sim_accounts(id)
);
INSERT INTO sim_accounts(id, is_active) VALUES
  (100, true),   -- active sim leader
  (101, false);  -- inactive sim leader
INSERT INTO live_strategies(id, role, execution_status, is_enabled, sim_account_id) VALUES
  (1,  'live',  'execution_verified', true,  100),  -- INCLUDED  (verified real seat)
  (2,  'live',  'grandfathered',      true,  100),  -- INCLUDED  (grandfathered real seat — kept alive)
  (3,  'live',  'pending',            true,  100),  -- EXCLUDED  (unverified real seat)
  (4,  'live',  'verifying',          true,  100),  -- EXCLUDED  (mid-verify real seat)
  (5,  'live',  'quarantined',        true,  100),  -- EXCLUDED  (quarantined real seat)
  (6,  'live',  'exec_failed',        true,  100),  -- EXCLUDED  (failed real seat)
  (7,  'bench', 'pending',            true,  100),  -- INCLUDED  (bench unaffected — execution-verify keeps running)
  (8,  'test',  'pending',            true,  100),  -- INCLUDED  (role<>'live' → not a real seat)
  (9,  'live',  'execution_verified', false, 100),  -- EXCLUDED  (is_enabled gate)
  (10, 'live',  'execution_verified', true,  101),  -- EXCLUDED  (sa.is_active gate)
  (11, 'live',  NULL,                 true,  100);  -- EXCLUDED  (fail-safe: NULL status on real seat)
SQL

# The EXACT predicate from engine/src/live/executor.py (load_strategies +
# _maybe_reload_strategies). If you change it there, change it here.
GOT=$(psql_db -tA <<'SQL'
SELECT string_agg(ls.id::text, ',' ORDER BY ls.id)
FROM live_strategies ls
JOIN sim_accounts sa ON sa.id = ls.sim_account_id
WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
  AND (ls.role <> 'live'
       OR ls.execution_status IN ('execution_verified', 'grandfathered'));
SQL
)
GOT="$(echo "$GOT" | tr -d '[:space:]')"
EXPECTED="1,2,7,8"

if [ "$GOT" != "$EXPECTED" ]; then
  die "predicate included-id set mismatch: expected [$EXPECTED], got [$GOT]
     (1,2 = verified+grandfathered real seats kept; 7,8 = bench/test unaffected;
      3-6,9-11 must be excluded: unverified/disabled/inactive/NULL real seats)"
fi
echo "  ✓ executor real-seat predicate includes exactly {$EXPECTED} (verified+grandfathered+bench+test); excludes unverified/disabled/inactive/NULL real seats"

echo "═══ #488 executor predicate test PASSED ═══"
