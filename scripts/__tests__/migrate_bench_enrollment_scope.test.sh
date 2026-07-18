#!/usr/bin/env bash
# #1121 disposable migration contract: schema identity, idempotence, and CHECK enforcement.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIG="${MIG:-$REPO_ROOT/scripts/migrate_2026-07-18_bench_enrollment_scope.sql}"
CONTAINER="${CONTAINER:-bench_enrollment_scope_migtest}"
IMAGE="${IMAGE:-postgres:16}"
PW="${PW:-scope_test}"
DB="scope_test"

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
die() { echo "FAIL: $*" >&2; exit 1; }
psql_db() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || die "docker not available"
[ -f "$MIG" ] || die "migration not found: $MIG"
cleanup
docker run --rm -d --name "$CONTAINER" -e POSTGRES_PASSWORD="$PW" "$IMAGE" >/dev/null || die "docker run"
for _ in $(seq 1 30); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -U postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DB" >/dev/null || die "createdb"

psql_db >/dev/null <<'SQL' || die "fixture"
CREATE TABLE forward_test_bench (id serial PRIMARY KEY, winner_id uuid, status text);
INSERT INTO forward_test_bench(status) VALUES ('testing');
SQL
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null || die "first migration apply"
psql_db >/dev/null <<'SQL' || die "identity/default contract"
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = 'forward_test_bench'
       AND column_name = 'enrollment_scope' AND data_type = 'text'
       AND is_nullable = 'NO' AND column_default ILIKE '%diversified%'
  ) THEN RAISE EXCEPTION 'enrollment_scope identity/default mismatch'; END IF;
  IF (SELECT enrollment_scope FROM forward_test_bench LIMIT 1) <> 'diversified' THEN
    RAISE EXCEPTION 'existing row did not receive diversified default';
  END IF;
END $$;
INSERT INTO forward_test_bench(status) VALUES ('testing');
DO $$ BEGIN
  IF (SELECT enrollment_scope FROM forward_test_bench ORDER BY id DESC LIMIT 1) <> 'diversified' THEN
    RAISE EXCEPTION 'fresh row did not receive diversified default';
  END IF;
END $$;
SQL
docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -U postgres -d "$DB" -v ON_ERROR_STOP=1 < "$MIG" >/dev/null || die "idempotent second apply"
if psql_db -c "INSERT INTO forward_test_bench(status, enrollment_scope) VALUES ('testing', 'unknown')" >/dev/null 2>&1; then
  die "CHECK accepted unknown enrollment_scope"
fi
echo "PASS: #1121 bench enrollment_scope migration contract"
