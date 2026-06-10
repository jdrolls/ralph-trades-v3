#!/usr/bin/env bash
# scripts/__tests__/migrate_verification_pin.test.sh
#
# Verifies the verification_pin migration (scripts/migrate_2026-06-09_verification_pin.sql)
# on an EPHEMERAL postgres:16 Docker container — ZERO risk to the production `ralph` DB.
# Spins a throwaway container, loads a minimal forward_test_bench + live_strategies schema,
# applies the migration, then asserts:
#   AC1  migration runs clean (psql exit 0 + its own DO self-verify block)
#   AC2  both verification_pin columns exist as boolean NOT NULL DEFAULT false
#   AC3  the column actually defaults to false on a fresh INSERT (no explicit value)
#   AC4  the migration is idempotent (safe to re-run — ADD COLUMN IF NOT EXISTS)
# Auto-removes the container on exit.
#
# Requirements: a host with `docker` (the dora host qualifies). Run as:
#   bash scripts/__tests__/migrate_verification_pin.test.sh
# or against a different image/migration path via the MIG / IMAGE env vars.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-06-09_verification_pin.sql}"
CONTAINER="${CONTAINER:-verification_pin_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-vpintest}"
DB=vpin

PASS=0
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
ok()   { echo "  ✓ $*"; PASS=$((PASS+1)); }
die()  { echo "✗ FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available on this host"
[ -f "$MIG" ] || die "migration not found: $MIG"

echo "═══ verification_pin migration test (ephemeral $IMAGE) ═══"

# ── boot container ──
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
  sleep 1
done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

# ── minimal faithful schema: the two tables the migration alters ──
psql_db >/dev/null <<'SQL' || die "schema/seed"
CREATE TABLE forward_test_bench (
  id serial PRIMARY KEY,
  winner_id uuid,
  status text
);
CREATE TABLE live_strategies (
  id serial PRIMARY KEY,
  winner_id uuid,
  sim_account_id integer,
  role varchar,
  is_enabled boolean NOT NULL DEFAULT false
);
INSERT INTO forward_test_bench(status) VALUES ('testing');
INSERT INTO live_strategies(role) VALUES ('bench');
SQL
ok "minimal schema loaded (forward_test_bench + live_strategies, 1 pre-existing row each)"

# ── AC1: the migration runs clean (its own DO-block self-verify must pass) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC1 — migration did not run clean"
ok "AC1 — migration ran clean on the fixture (self-verify passed)"

# ── AC2: both columns exist as boolean NOT NULL DEFAULT false ──
psql_db >/dev/null <<'SQL' || die "AC2 — column shape"
DO $$
DECLARE bad int;
BEGIN
  SELECT COUNT(*) INTO bad
  FROM (VALUES ('forward_test_bench'::text), ('live_strategies'::text)) AS expected(t)
  WHERE NOT EXISTS (
    SELECT 1 FROM information_schema.columns c
    WHERE c.table_schema = 'public'
      AND c.table_name = expected.t
      AND c.column_name = 'verification_pin'
      AND c.data_type = 'boolean'
      AND c.is_nullable = 'NO'
      AND c.column_default ILIKE '%false%'
  );
  IF bad > 0 THEN
    RAISE EXCEPTION '% table(s) missing boolean NOT NULL DEFAULT false verification_pin', bad;
  END IF;
END $$;
SQL
ok "AC2 — both verification_pin columns are boolean NOT NULL DEFAULT false"

# ── AC3: a fresh INSERT with no explicit value defaults to false (pre-existing rows too) ──
psql_db >/dev/null <<'SQL' || die "AC3 — default false"
DO $$
BEGIN
  -- pre-existing rows were backfilled to the default
  IF (SELECT bool_or(verification_pin) FROM forward_test_bench) IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'pre-existing forward_test_bench row not defaulted to false';
  END IF;
  IF (SELECT bool_or(verification_pin) FROM live_strategies) IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'pre-existing live_strategies row not defaulted to false';
  END IF;
END $$;
-- a brand-new INSERT omitting the column gets false
INSERT INTO forward_test_bench(status) VALUES ('testing');
INSERT INTO live_strategies(role) VALUES ('bench');
DO $$
BEGIN
  IF (SELECT count(*) FROM forward_test_bench WHERE verification_pin = true) <> 0 THEN
    RAISE EXCEPTION 'new forward_test_bench row should default verification_pin=false';
  END IF;
  IF (SELECT count(*) FROM live_strategies WHERE verification_pin = true) <> 0 THEN
    RAISE EXCEPTION 'new live_strategies row should default verification_pin=false';
  END IF;
END $$;
SQL
ok "AC3 — new + pre-existing rows default verification_pin=false (zero behavior change)"

# ── AC4: idempotency — the migration is safe to re-run (ADD COLUMN IF NOT EXISTS) ──
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null 2>&1 \
  || die "AC4 — second run of migration failed (not idempotent)"
ok "AC4 — migration re-runs clean (no duplicate columns)"

echo "═══ verification_pin migration: $PASS checks passed ═══"
