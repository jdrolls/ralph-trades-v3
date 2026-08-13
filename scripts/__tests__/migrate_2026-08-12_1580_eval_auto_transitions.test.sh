#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
MIGRATION="$ROOT/scripts/migrate_2026-08-12_1580_eval_auto_transitions.sql"
CONTAINER="ralph-1580-migration-test-$$"
PORT=55480

cleanup() {
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=ralph_1580_test \
  -p "${PORT}:5432" postgres:16 >/dev/null
for _ in $(seq 1 60); do
  if docker exec "$CONTAINER" pg_isready -U postgres -d ralph_1580_test >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

psql_test() {
  docker exec -i "$CONTAINER" psql -v ON_ERROR_STOP=1 -U postgres -d ralph_1580_test "$@"
}

psql_test <<'SQL'
SELECT current_database(), inet_server_port();
CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY);
CREATE TABLE live_strategies (id serial PRIMARY KEY);
INSERT INTO prop_farm_accounts DEFAULT VALUES;
INSERT INTO live_strategies DEFAULT VALUES;
SQL

psql_test -f - < "$MIGRATION"
psql_test -f - < "$MIGRATION"

psql_test <<'SQL'
DO $$
DECLARE first_id bigint;
BEGIN
  INSERT INTO eval_auto_transitions (
    account_id, trigger_strategy_id, source, state, target_balance,
    disabled_strategy_ids
  ) VALUES (1, 1, 'executor_protective_take', 'flattening', 53000, ARRAY[1])
  RETURNING id INTO first_id;

  BEGIN
    INSERT INTO eval_auto_transitions (
      account_id, source, state, target_balance
    ) VALUES (1, 'executor_protective_take', 'awaiting_settlement', 53000);
    RAISE EXCEPTION 'pending uniqueness did not fire';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;

  BEGIN
    INSERT INTO eval_auto_transitions (
      account_id, source, state, target_balance
    ) VALUES (1, 'executor_protective_take', 'made_up', 53000);
    RAISE EXCEPTION 'state constraint did not fire';
  EXCEPTION WHEN check_violation THEN NULL;
  END;

  IF (SELECT disabled_strategy_ids FROM eval_auto_transitions WHERE id=first_id) <> ARRAY[1] THEN
    RAISE EXCEPTION 'disabled_strategy_ids did not round-trip';
  END IF;
END $$;
SQL

echo "PASS: eval_auto_transitions migration idempotency and constraints"
