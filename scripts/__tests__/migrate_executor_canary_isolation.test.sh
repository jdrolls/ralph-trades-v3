#!/usr/bin/env bash
# #1097 slice 3 disposable migration contract. Never uses host/default Postgres.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1097_executor_canary_$$"
DB="ft1097_executor_canary"
PW="ft1097_executor_canary"
RUNTIME_PW="ft1097_runtime"
BACKEND=""
PG_TMP=""
cleanup() {
  if [[ "$BACKEND" == docker ]]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  elif [[ "$BACKEND" == local && -n "$PG_TMP" ]]; then
    pg_ctl -D "$PG_TMP/data" -m fast -w stop >/dev/null 2>&1 || true
    if [[ "$PG_TMP" == /tmp/ft1097_executor_canary.* ]]; then
      rm -rf -- "$PG_TMP"
    fi
  fi
}
trap cleanup EXIT

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  BACKEND="docker"
  docker run -d --name "$CONTAINER" -p 127.0.0.1::5432 \
    -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
  until docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
  PORT="$(docker port "$CONTAINER" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
  [[ -n "$PORT" && "$PORT" != 5432 ]] || {
    echo 'FAIL: expected an ephemeral non-5432 host port' >&2; exit 1;
  }
  SERVER_PORT=5432
  admin() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
  runtime() { docker exec -e PGPASSWORD="$RUNTIME_PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U ralph -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
  docker exec -e PGPASSWORD="$PW" "$CONTAINER" \
    psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 \
    -c "CREATE DATABASE $DB" >/dev/null
else
  # Sandbox/CI fallback: a private, throwaway local cluster under mktemp.
  # No host/default database is contacted.
  for command in initdb pg_ctl psql; do
    command -v "$command" >/dev/null 2>&1 || {
      echo "FAIL: neither Docker nor local PostgreSQL command $command is available" >&2; exit 1;
    }
  done
  BACKEND="local"
  PG_TMP="$(mktemp -d /tmp/ft1097_executor_canary.XXXXXX)"
  mkdir "$PG_TMP/socket"
  initdb -D "$PG_TMP/data" --auth=trust --no-locale -E UTF8 >/dev/null
  PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
  SERVER_PORT="$PORT"
  pg_ctl -D "$PG_TMP/data" -o "-F -p $PORT -k $PG_TMP/socket" -w start >/dev/null
  admin() { PGPASSWORD="$PW" psql -X -h "$PG_TMP/socket" -p "$PORT" -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
  runtime() { PGPASSWORD="$RUNTIME_PW" psql -X -h "$PG_TMP/socket" -p "$PORT" -U ralph -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
  PGPASSWORD="$PW" psql -X -h "$PG_TMP/socket" -p "$PORT" -U postgres -d postgres -v ON_ERROR_STOP=1 \
    -c "CREATE DATABASE $DB" >/dev/null
fi
scalar() { admin -tAq -c "$1"; }

echo "fixture host port: $PORT"
admin -c 'SELECT current_database(), inet_server_port();'
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|$SERVER_PORT" ]] || {
  echo 'FAIL: refusing writes outside disposable fixture database' >&2; exit 1;
}
admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null

# Minimal faithful pre-slice schema. role type and closed set mirror v5.2.0c;
# live_positions carries the exact gotcha-#83 open-row sentinel.
admin >/dev/null <<'SQL'
CREATE TABLE live_strategies (
  id bigserial PRIMARY KEY,
  role varchar(20) NOT NULL DEFAULT 'live'
    CHECK (role IN ('live', 'bench', 'test')),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE live_positions (
  id bigserial PRIMARY KEY,
  live_strategy_id bigint NOT NULL REFERENCES live_strategies(id),
  closed_at timestamptz
);
GRANT SELECT, UPDATE ON live_strategies TO ralph;
SQL

admin < "$ROOT/scripts/migrate_2026-07-18_executor_canary_isolation.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_executor_canary_isolation.sql" >/dev/null

# Column, exact checks, triggers, support tables, and seed all exist after an
# idempotent second apply.
[[ "$(scalar "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='live_strategies' AND column_name='executor_revision' AND data_type='text' AND is_nullable='NO' AND column_default LIKE '%stable%'")" == 1 ]]
[[ "$(scalar "SELECT count(*) FROM pg_constraint WHERE conrelid='live_strategies'::regclass AND conname IN ('live_strategies_executor_revision_check','live_strategies_canary_isolation_check')")" == 2 ]]
[[ "$(scalar "SELECT count(*) FROM pg_trigger WHERE tgrelid='live_strategies'::regclass AND tgname='trg_live_strategies_canary_isolation' AND NOT tgisinternal")" == 1 ]]
[[ "$(scalar "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('executor_feature_flags','executor_canary_events')")" == 2 ]]
[[ "$(scalar "SELECT phase FROM executor_feature_flags WHERE feature_name='canary_selfcheck'")" == canary ]]
[[ "$(scalar "SELECT count(*) FROM pg_trigger WHERE tgrelid='executor_canary_events'::regclass AND tgname='trg_executor_canary_events_immutable' AND NOT tgisinternal")" == 1 ]]

# Trigger and CHECK both defend the real-seat boundary. Exercise INSERT, UPDATE,
# and the role-change route; every form must be rejected.
if admin -c "INSERT INTO live_strategies(role,executor_revision) VALUES ('live','canary')" >/dev/null 2>&1; then
  echo 'FAIL: role=live canary INSERT unexpectedly succeeded' >&2; exit 1
fi
LIVE_ID="$(scalar "INSERT INTO live_strategies(role) VALUES ('live') RETURNING id")"
BENCH_ID="$(scalar "INSERT INTO live_strategies(role) VALUES ('bench') RETURNING id")"
if admin -c "UPDATE live_strategies SET executor_revision='canary' WHERE id=$LIVE_ID" >/dev/null 2>&1; then
  echo 'FAIL: role=live canary UPDATE unexpectedly succeeded' >&2; exit 1
fi
admin -c "UPDATE live_strategies SET executor_revision='canary' WHERE id=$BENCH_ID" >/dev/null
[[ "$(scalar "SELECT executor_revision FROM live_strategies WHERE id=$BENCH_ID")" == canary ]]
if admin -c "UPDATE live_strategies SET role='live' WHERE id=$BENCH_ID" >/dev/null 2>&1; then
  echo 'FAIL: canary bench-to-live role UPDATE unexpectedly succeeded' >&2; exit 1
fi

# Runtime gets append-only custody; owner-level attempts prove the trigger also
# rejects UPDATE/DELETE independently of grants.
runtime -c "INSERT INTO executor_canary_events(event_hash,feature_name,phase,live_strategy_id,executor_revision,detail) VALUES ('sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','fixture','canary',$BENCH_ID,'canary','{}')" >/dev/null
if admin -c "UPDATE executor_canary_events SET phase='stable'" >/dev/null 2>&1; then
  echo 'FAIL: executor_canary_events UPDATE unexpectedly succeeded' >&2; exit 1
fi
if admin -c "DELETE FROM executor_canary_events" >/dev/null 2>&1; then
  echo 'FAIL: executor_canary_events DELETE unexpectedly succeeded' >&2; exit 1
fi
if runtime -c "UPDATE executor_canary_events SET phase='stable'" >/dev/null 2>&1; then
  echo 'FAIL: runtime UPDATE privilege unexpectedly exists' >&2; exit 1
fi
if runtime -c "DELETE FROM executor_canary_events" >/dev/null 2>&1; then
  echo 'FAIL: runtime DELETE privilege unexpectedly exists' >&2; exit 1
fi

# Mutable flags stamp updated_at, while stable rollout history cannot be deleted.
admin -c "INSERT INTO executor_feature_flags(feature_name,phase,updated_at) VALUES ('stable_fixture','stable','2000-01-01')" >/dev/null
[[ "$(scalar "SELECT updated_at > timestamptz '2026-01-01' FROM executor_feature_flags WHERE feature_name='stable_fixture'")" == t ]]
if admin -c "DELETE FROM executor_feature_flags WHERE feature_name='stable_fixture'" >/dev/null 2>&1; then
  echo 'FAIL: stable executor feature flag DELETE unexpectedly succeeded' >&2; exit 1
fi

echo 'PASS: #1097 executor canary isolation migration contract'
