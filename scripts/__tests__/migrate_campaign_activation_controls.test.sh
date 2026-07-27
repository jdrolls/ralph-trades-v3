#!/usr/bin/env bash
# #1240 disposable migration contract. Never uses host/default Postgres.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1240_campaign_activation_controls_$$"
DB="ft1240_campaign_activation_controls"
PW="ft1240_campaign_activation_controls"
RUNTIME_PW="ft1240_campaign_activation_runtime"
BACKEND=""
PG_TMP=""

cleanup() {
  if [[ "$BACKEND" == docker ]]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  elif [[ "$BACKEND" == local && -n "$PG_TMP" ]]; then
    pg_ctl -D "$PG_TMP/data" -m fast -w stop >/dev/null 2>&1 || true
    if [[ "$PG_TMP" == /tmp/ft1240_campaign_activation_controls.* ]]; then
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
  PG_TMP="$(mktemp -d /tmp/ft1240_campaign_activation_controls.XXXXXX)"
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
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1" >&2; exit 1; }

# Mandatory identity probe before fixture DDL or writes.
echo "fixture host port: $PORT"
admin -c 'SELECT current_database(), inet_server_port();'
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|$SERVER_PORT" ]] || {
  echo 'FAIL: refusing writes outside disposable fixture database' >&2; exit 1;
}

admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW';" >/dev/null

if admin < "$ROOT/scripts/migrate_2026-07-27_campaign_activation_controls.sql" >/dev/null &&
   admin < "$ROOT/scripts/migrate_2026-07-27_campaign_activation_controls.sql" >/dev/null; then
  pass 'migration applies cleanly twice (re-runnable)'
else
  fail 'migration did not apply cleanly twice'
fi

if [[ "$(scalar "SELECT count(*) FROM campaign_activation_modes")" == 10 ]] &&
   [[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='catalog_report_only'")" == t ]] &&
   [[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='controller_observe_only'")" == t ]] &&
   [[ "$(scalar "SELECT count(*) FROM campaign_activation_modes WHERE stage >= 3 AND NOT enabled")" == 8 ]]; then
  pass 'ten fail-closed seed rows are present'
else
  fail 'seed rows or enabled defaults are incorrect'
fi

if unknown_output="$(admin -c "INSERT INTO campaign_activation_modes(mode,stage) VALUES ('unknown_activation_mode',1);" 2>&1)"; then
  fail 'unknown mode key unexpectedly inserted'
elif [[ "$unknown_output" == *campaign_activation_modes_mode_known_check* ]]; then
  pass 'unknown mode key is rejected by the closed-set CHECK'
else
  fail 'unknown mode key was not rejected by the closed-set CHECK'
fi

admin -tAq >/dev/null <<'SQL'
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write', true, 'fixture-actor', 'enable bounded writes', 'disable controller_bounded_write',
  '{"fixture":true}'::jsonb
);
SQL
TRANSITION_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE mode='controller_bounded_write' ORDER BY id")"
if [[ "$(scalar "SELECT count(*) FROM campaign_activation_transitions")" == 1 ]] &&
   [[ "$(scalar "SELECT actor || '|' || previous_enabled || '|' || new_enabled || '|' || rollback_procedure || '|' || (evidence->>'fixture') FROM campaign_activation_transitions WHERE id=$TRANSITION_ID")" == 'fixture-actor|false|true|disable controller_bounded_write|true' ]] &&
   [[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='controller_bounded_write'")" == t ]]; then
  pass 'function writes a complete transition receipt and flips state'
else
  fail 'function transition receipt or state flip is incorrect'
fi

if update_output="$(admin -c "UPDATE campaign_activation_transitions SET actor='mutated' WHERE id=$TRANSITION_ID;" 2>&1)"; then
  fail 'append-only transition UPDATE unexpectedly succeeded'
elif [[ "$update_output" == *'campaign activation transitions are append-only'* ]]; then
  pass 'append-only transition UPDATE raises'
else
  fail 'append-only transition UPDATE did not raise the immutable error'
fi
if delete_output="$(admin -c "DELETE FROM campaign_activation_transitions WHERE id=$TRANSITION_ID;" 2>&1)"; then
  fail 'append-only transition DELETE unexpectedly succeeded'
elif [[ "$delete_output" == *'campaign activation transitions are append-only'* ]]; then
  pass 'append-only transition DELETE raises'
else
  fail 'append-only transition DELETE did not raise the immutable error'
fi

if [[ "$(scalar "SELECT changed FROM set_campaign_activation_mode('controller_bounded_write',true,'fixture-actor','repeat enable','disable controller_bounded_write','{}'::jsonb)")" == f ]] &&
   [[ "$(scalar "SELECT count(*) FROM campaign_activation_transitions")" == 1 ]]; then
  pass 'idempotent function call writes no second receipt'
else
  fail 'idempotent function call changed state or wrote another receipt'
fi

if admin >/dev/null 2>&1 <<'SQL'
SELECT * FROM set_campaign_activation_mode(
  'auto_merge_sim_canary_executor',true,'fixture-actor','skip stages','disable stage nine','{}'::jsonb
);
SQL
then fail 'stage nine enable unexpectedly bypassed disabled prerequisites'; else pass 'enable refuses a disabled prerequisite stage'; fi

if admin >/dev/null 2>&1 <<'SQL'
SELECT * FROM set_campaign_activation_mode(
  'controller_observe_only',false,'fixture-actor','disable stage two','restore stage two','{}'::jsonb
);
SQL
then fail 'stage two disable unexpectedly left stage three enabled'; else pass 'disable refuses an enabled dependent stage'; fi

for invalid_case in \
  "'controller_bounded_write',false,'   ','blank actor','restore','{}'::jsonb" \
  "'controller_bounded_write',false,'fixture','   ','restore','{}'::jsonb" \
  "'controller_bounded_write',false,'fixture','blank rollback','   ','{}'::jsonb" \
  "'controller_bounded_write',false,'fixture','array evidence','restore','[]'::jsonb"; do
  if admin -c "SELECT * FROM set_campaign_activation_mode($invalid_case);" >/dev/null 2>&1; then
    fail "invalid function input unexpectedly succeeded: $invalid_case"
  fi
done
pass 'blank actor/reason/rollback procedure and non-object evidence raise'

if [[ "$(runtime -tAq -c "SELECT count(*) FROM campaign_activation_modes")" == 10 ]] &&
   [[ "$(runtime -tAq -c "SELECT count(*) FROM campaign_activation_transitions")" == 1 ]] &&
   [[ "$(runtime -tAq -c "SELECT changed FROM set_campaign_activation_mode('controller_bounded_write',true,'ralph','idempotent runtime call','rollback','{}'::jsonb)")" == f ]]; then
  :
else
  fail 'ralph cannot SELECT both tables or EXECUTE the function'
fi
if runtime >/dev/null 2>&1 <<'SQL'
UPDATE campaign_activation_modes SET enabled=false WHERE mode='controller_bounded_write';
SQL
then fail 'ralph direct activation mode UPDATE unexpectedly succeeded'; else pass 'ralph can read/execute but direct state UPDATE is denied'; fi

admin -tAq >/dev/null <<SQL
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-actor','rollback bounded write','restore controller_bounded_write','{"rollback":true}'::jsonb,
  $TRANSITION_ID
);
SQL
if [[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='controller_bounded_write'")" == f ]] &&
   [[ "$(scalar "SELECT count(*) FROM campaign_activation_transitions")" == 2 ]] &&
   [[ "$(scalar "SELECT rolled_back_from FROM campaign_activation_transitions WHERE id=(SELECT max(id) FROM campaign_activation_transitions)")" == "$TRANSITION_ID" ]]; then
  pass 'rollback restores state and appends a receipt linked to the original transition'
else
  fail 'rollback did not restore state or append the linked receipt'
fi

echo 'ALL CHECKS PASSED'
