#!/usr/bin/env bash
# Isolated PostgreSQL behavior test for #1986 normalized PFA identity migration.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-22_1986_pfa_normalized_identity.sql"
CONTAINER="pfa-identity-1986-test-$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "SKIP: docker unavailable — #1986 isolated PostgreSQL test not run."
  exit 0
fi
[ -f "$MIGRATION" ] || { echo "FAIL: migration not found"; exit 1; }
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_DB=ralph postgres:16 >/dev/null
for _ in $(seq 1 30); do docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break; sleep 1; done
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo "FAIL: postgres did not start"; exit 1; }
q() { docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -Atqc "$1"; }
q 'CREATE TABLE prop_farm_accounts(id serial primary key, firm text not null, account_name text);'
q "INSERT INTO prop_farm_accounts(firm,account_name) VALUES (' Apex ',' PA-1 '),('apex','pa-1');"
if docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /dev/stdin < "$MIGRATION" >/dev/null 2>&1; then
  echo "FAIL: duplicate normalized identities were accepted"; exit 1
fi
q "DELETE FROM prop_farm_accounts WHERE id=2;"
docker exec -i "$CONTAINER" psql -U postgres -d ralph -v ON_ERROR_STOP=1 -f /dev/stdin < "$MIGRATION" >/dev/null
if q "INSERT INTO prop_farm_accounts(firm,account_name) VALUES ('APEX','pa-1');" >/dev/null 2>&1; then
  echo "FAIL: normalized unique index did not reject duplicate"; exit 1
fi
q "INSERT INTO prop_farm_accounts(firm,account_name) VALUES ('apex','   ');"
echo "ALL PASSED — #1986 normalized identity migration rejects duplicates and permits blank legacy names."
