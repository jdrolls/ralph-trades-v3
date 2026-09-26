#!/usr/bin/env bash
# Executable disposable-PostgreSQL regression for #2022 activation contract.
# No host port is published and every DDL statement runs through docker exec.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-25_2022_activation_contract.sql"
CONTAINER="ralph-2022-activation-contract-$$"
DB="ralph_2022_contract"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo 'SKIP: docker unavailable — #2022 migration isolated PostgreSQL regression not run.'
  exit 0
fi
[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found: $MIGRATION" >&2; exit 1; }

docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB="$DB" postgres:16 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$CONTAINER" pg_isready -U postgres -d "$DB" >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -d "$DB" >/dev/null 2>&1 || {
  echo 'FAIL: disposable PostgreSQL never became ready' >&2
  exit 1
}
# This is the first database access and must precede every fixture or migration
# DDL. TCP forces inet_server_port() to identify the disposable Postgres server.
IDENTITY="$(docker exec -e PGPASSWORD=test "$CONTAINER" psql -h 127.0.0.1 -U postgres -d "$DB" -Atq -c "SELECT current_database() || '|' || inet_server_port()::text")"
[[ "$IDENTITY" == "${DB}|5432" ]] || {
  echo "FAIL: unexpected disposable fixture identity: $IDENTITY" >&2
  exit 1
}
echo "disposable fixture identity: ${IDENTITY} (${CONTAINER})"

q() { docker exec -i -e PGPASSWORD=test "$CONTAINER" psql -h 127.0.0.1 -U postgres -d "$DB" -Atq -v ON_ERROR_STOP=1 -c "$1"; }
f() { docker exec -i -e PGPASSWORD=test "$CONTAINER" psql -h 127.0.0.1 -U postgres -d "$DB" -q -v ON_ERROR_STOP=1; }
try() { docker exec -i -e PGPASSWORD=test "$CONTAINER" psql -h 127.0.0.1 -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 -c "$1" >/dev/null 2>&1; }
apply_migration() { docker exec -i -e PGPASSWORD=test "$CONTAINER" psql -h 127.0.0.1 -U postgres -d "$DB" -q -v ON_ERROR_STOP=1 -f /dev/stdin < "$MIGRATION"; }

# Genuine minimal historical trigger behavior: enabled prop-backed seats reject
# absent/zero internal limits before the #2022 forward migration removes it.
f <<'SQL'
CREATE TABLE sim_accounts (id integer PRIMARY KEY);
CREATE TABLE prop_farm_accounts (
  id integer PRIMARY KEY,
  sim_account_id integer NOT NULL REFERENCES sim_accounts(id),
  status text NOT NULL
);
CREATE TABLE live_strategies (
  id integer PRIMARY KEY,
  sim_account_id integer NOT NULL REFERENCES sim_accounts(id),
  is_enabled boolean NOT NULL DEFAULT false,
  daily_loss_limit numeric,
  max_drawdown numeric
);
INSERT INTO sim_accounts(id) VALUES (1);
INSERT INTO prop_farm_accounts(id, sim_account_id, status) VALUES (1, 1, 'pa_active');
CREATE FUNCTION live_strategies_real_seat_breaker_guard_fn() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.is_enabled AND EXISTS (
    SELECT 1 FROM prop_farm_accounts pfa
    WHERE pfa.sim_account_id = NEW.sim_account_id
      AND pfa.status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
  ) AND (NEW.daily_loss_limit IS NULL OR NEW.daily_loss_limit <= 0
         OR NEW.max_drawdown IS NULL OR NEW.max_drawdown <= 0) THEN
    RAISE EXCEPTION 'real seat requires positive DLL and MDD';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER trg_live_strategies_real_seat_breaker
BEFORE INSERT OR UPDATE OF is_enabled, daily_loss_limit, max_drawdown ON live_strategies
FOR EACH ROW EXECUTE FUNCTION live_strategies_real_seat_breaker_guard_fn();
SQL

if try "INSERT INTO live_strategies(id, sim_account_id, is_enabled, daily_loss_limit, max_drawdown) VALUES (1, 1, true, NULL, NULL);"; then
  echo 'FAIL: historical trigger accepted enabled real seat with absent DLL/MDD' >&2
  exit 1
fi
echo 'PASS: historical trigger rejects enabled real seat with absent DLL/MDD'

# Reassert the already-proven named disposable target before migration DDL.
IDENTITY="$(q "SELECT current_database() || '|' || inet_server_port()::text")"
[[ "$IDENTITY" == "${DB}|5432" ]] || {
  echo "FAIL: unexpected migration target identity: $IDENTITY" >&2
  exit 1
}
echo "applying #2022 only to disposable ${CONTAINER}: ${IDENTITY}"
apply_migration

TRIGGER_COUNT="$(q "SELECT count(*) FROM pg_trigger WHERE tgrelid='public.live_strategies'::regclass AND tgname='trg_live_strategies_real_seat_breaker' AND NOT tgisinternal")"
[[ "$TRIGGER_COUNT" == '0' ]] || { echo 'FAIL: #2022 trigger remains installed' >&2; exit 1; }
FUNCTION_COUNT="$(q "SELECT count(*) FROM pg_proc WHERE oid='public.live_strategies_real_seat_breaker_guard_fn()'::regprocedure")"
[[ "$FUNCTION_COUNT" == '1' ]] || { echo 'FAIL: legacy function was unexpectedly removed' >&2; exit 1; }

# NULL/0 are intentionally absent limits after migration; configured positive
# DLL must land as the exact literal supplied, not a model-derived replacement.
q "INSERT INTO live_strategies(id, sim_account_id, is_enabled, daily_loss_limit, max_drawdown) VALUES (2, 1, true, NULL, NULL);" >/dev/null
q "INSERT INTO live_strategies(id, sim_account_id, is_enabled, daily_loss_limit, max_drawdown) VALUES (3, 1, true, 0, 0);" >/dev/null
q "INSERT INTO live_strategies(id, sim_account_id, is_enabled, daily_loss_limit, max_drawdown) VALUES (4, 1, true, 1375, NULL);" >/dev/null
[[ "$(q "SELECT daily_loss_limit::text || '|' || coalesce(max_drawdown::text, 'NULL') FROM live_strategies WHERE id=4")" == '1375|NULL' ]] || {
  echo 'FAIL: positive configured DLL was not preserved unchanged' >&2
  exit 1
}
echo 'PASS: NULL/0 accepted and positive configured DLL persists unchanged'

apply_migration
[[ "$(q "SELECT count(*) FROM pg_trigger WHERE tgrelid='public.live_strategies'::regclass AND tgname='trg_live_strategies_real_seat_breaker' AND NOT tgisinternal")" == '0' ]] || {
  echo 'FAIL: repeated #2022 migration recreated trigger' >&2
  exit 1
}
echo 'PASS: repeated migration is idempotent and trigger remains gone'
