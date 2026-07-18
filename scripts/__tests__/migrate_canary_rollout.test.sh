#!/usr/bin/env bash
# #1097 slice-4 disposable migration contract. Never uses host/default Postgres.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1097_canary_rollout_$$"
DB="ft1097_canary_rollout"
PW="ft1097_canary_rollout"
RUNTIME_PW="ft1097_runtime"
BACKEND=""
PG_TMP=""

cleanup() {
  if [[ "$BACKEND" == docker ]]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  elif [[ "$BACKEND" == local && -n "$PG_TMP" ]]; then
    pg_ctl -D "$PG_TMP/data" -m fast -w stop >/dev/null 2>&1 || true
    if [[ "$PG_TMP" == /tmp/ft1097_canary_rollout.* ]]; then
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
  for command_name in initdb pg_ctl psql; do
    command -v "$command_name" >/dev/null 2>&1 || {
      echo "FAIL: neither Docker nor local PostgreSQL command $command_name is available" >&2; exit 1;
    }
  done
  BACKEND="local"
  PG_TMP="$(mktemp -d /tmp/ft1097_canary_rollout.XXXXXX)"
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
admin >/dev/null <<SQL
CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW';
CREATE TABLE executor_feature_flags (
  feature_name text PRIMARY KEY,
  phase text NOT NULL CHECK (phase IN ('disabled','canary','stable')),
  target_commit text,
  updated_by text
);
CREATE TABLE fidelity_policy_decisions (
  id bigserial PRIMARY KEY,
  decision_hash text NOT NULL UNIQUE,
  bundle_hash text NOT NULL,
  decision text NOT NULL CHECK (decision IN ('approve','block')),
  reasons jsonb NOT NULL,
  calibration_state text NOT NULL,
  decided_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
SQL

admin < "$ROOT/scripts/migrate_2026-07-18_canary_rollout.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-18_canary_rollout.sql" >/dev/null

[[ "$(scalar "SELECT mode || '|' || max_actions_per_run FROM canary_rollout_config WHERE id=1")" == 'observe|1' ]]
[[ "$(scalar "SELECT slo_thresholds->>'min_distinct_sessions' FROM canary_rollout_config WHERE id=1")" == 2 ]]
[[ "$(scalar "SELECT count(*) FROM pg_trigger WHERE tgrelid='canary_rollout_events'::regclass AND tgname='trg_canary_rollout_events_immutable' AND NOT tgisinternal")" == 1 ]]
[[ "$(runtime -tAq -c "SELECT current_database() || '|' || current_user")" == "$DB|ralph" ]]
[[ "$(runtime -tAq -c "SELECT config_mode FROM lock_canary_rollout_config()")" == observe ]]

if runtime >/dev/null 2>&1 <<'SQL'
SELECT mode FROM canary_rollout_config WHERE id=1 FOR UPDATE;
SQL
then echo 'FAIL: runtime unexpectedly gained direct config row-lock/UPDATE privilege' >&2; exit 1; fi

if runtime >/dev/null 2>&1 <<'SQL'
SELECT * FROM apply_canary_feature_transition(
  'fixture','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','canary','stable',
  'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
  'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'migration-test'
);
SQL
then echo 'FAIL: observe mode unexpectedly allowed a feature transition' >&2; exit 1; fi

admin >/dev/null <<'SQL'
INSERT INTO executor_feature_flags(feature_name,phase,target_commit,updated_by)
VALUES ('fixture','canary','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','fixture');
INSERT INTO fidelity_policy_decisions(
  decision_hash,bundle_hash,decision,reasons,calibration_state
)
VALUES (
  'sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',
  'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
  'approve','[]','calibrated'
);
UPDATE canary_rollout_config SET mode='bounded',updated_by='migration-test' WHERE id=1;
SQL

runtime >/dev/null <<'SQL'
INSERT INTO canary_rollout_events (
  event_hash,feature_name,action,from_phase,to_phase,target_commit,
  rollback_to_commit,evidence
) VALUES (
  'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'fixture','slo_pass','canary','canary',
  'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  'cccccccccccccccccccccccccccccccccccccccc',
  '{"originating_bundle_hash":"sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","policy_decision_hash":"sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff","planned_reasons":[],"slo_verdict":{"result":"pass","reasons":[],"window":{"elapsed_hours":48},"canary_seats":[{"live_strategy_id":11,"role":"bench","executor_revision":"canary"}],"metrics":{"green_session_count":2,"new_fidelity_defect_count":0,"event_reported_fidelity_categories":[]}}}'
);
SQL
[[ "$(scalar "SELECT action || '|' || target_commit || '|' || rollback_to_commit FROM canary_rollout_events")" == "slo_pass|$(printf 'b%.0s' {1..40})|$(printf 'c%.0s' {1..40})" ]]

# ralph still has no table UPDATE privilege; the guarded security-definer is
# the only bounded transition path and rechecks config, policy, and SLO receipt.
runtime -tAq >/dev/null <<'SQL'
SELECT * FROM apply_canary_feature_transition(
  'fixture','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','canary','stable',
  'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
  'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  'migration-test'
);
SQL
[[ "$(scalar "SELECT phase FROM executor_feature_flags WHERE feature_name='fixture'")" == stable ]]

if runtime >/dev/null 2>&1 <<'SQL'
UPDATE executor_feature_flags SET phase='disabled' WHERE feature_name='fixture';
SQL
then echo 'FAIL: runtime unexpectedly gained direct feature-flag UPDATE' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
UPDATE canary_rollout_events SET action='slo_fail';
SQL
then echo 'FAIL: immutable rollout UPDATE unexpectedly succeeded' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
DELETE FROM canary_rollout_events;
SQL
then echo 'FAIL: immutable rollout DELETE unexpectedly succeeded' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
TRUNCATE canary_rollout_events;
SQL
then echo 'FAIL: immutable rollout TRUNCATE unexpectedly succeeded' >&2; exit 1; fi

if runtime >/dev/null 2>&1 <<'SQL'
UPDATE canary_rollout_config SET mode='bounded';
SQL
then echo 'FAIL: runtime unexpectedly armed bounded mode' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
INSERT INTO canary_rollout_config(id,mode) VALUES (2,'observe');
SQL
then echo 'FAIL: singleton config accepted a second row' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
UPDATE canary_rollout_config SET mode='automatic' WHERE id=1;
SQL
then echo 'FAIL: mode CHECK accepted an unknown literal' >&2; exit 1; fi

if admin >/dev/null 2>&1 <<'SQL'
INSERT INTO canary_rollout_events (
  event_hash,feature_name,action,target_commit,rollback_to_commit,evidence
) VALUES (
  'sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
  'fixture','force_enable',
  'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  'cccccccccccccccccccccccccccccccccccccccc','{}'
);
SQL
then echo 'FAIL: rollout action CHECK accepted an unknown literal' >&2; exit 1; fi

echo 'PASS: #1097 canary rollout observe-default and append-only migration contract'
