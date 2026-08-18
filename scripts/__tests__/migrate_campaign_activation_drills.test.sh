#!/usr/bin/env bash
# #1100 disposable drill/lease/recovery migration contract. Never uses host/default Postgres.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1100_campaign_activation_drills_$$"
DB="ft1100_campaign_activation_drills"
PW="ft1100_campaign_activation_drills"
RUNTIME_PW="ft1100_campaign_activation_runtime"

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; exit 1; }
pass() { echo "PASS: $1"; }

docker run -d --name "$CONTAINER" -p 127.0.0.1::5432 \
  -e POSTGRES_PASSWORD="$PW" postgres:16 >/dev/null
until docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1; do sleep 1; done
PORT="$(docker port "$CONTAINER" 5432/tcp | sed -E 's/.*:([0-9]+)$/\1/')"
[[ -n "$PORT" && "$PORT" != 5432 ]] || fail 'expected an ephemeral non-5432 host port'
admin() { docker exec -e PGPASSWORD="$PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U postgres -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
runtime() { docker exec -e PGPASSWORD="$RUNTIME_PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U ralph -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar() { admin -tAq -c "$1"; }
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE $DB" >/dev/null

# Mandatory identity probe before fixture DDL or writes.
echo "fixture host port: $PORT"
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|5432" ]] || \
  fail 'refusing writes outside disposable fixture database'

admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW'" >/dev/null
admin >/dev/null <<'SQL'
CREATE TABLE evidence_velocity_plans (
  id bigserial PRIMARY KEY,
  plan_hash text NOT NULL DEFAULT 'fixture-plan',
  mode text NOT NULL CHECK (mode IN ('observe','bounded_write','campaign')),
  input_as_of timestamptz NOT NULL DEFAULT now(),
  applied_at timestamptz
);
CREATE TABLE evidence_velocity_applied_actions (
  plan_id bigint PRIMARY KEY REFERENCES evidence_velocity_plans(id)
);
GRANT SELECT ON evidence_velocity_plans TO ralph;
GRANT SELECT,INSERT ON evidence_velocity_applied_actions TO ralph;
SQL
admin < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-27_campaign_activation_controls.sql" >/dev/null
if admin < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null &&
   admin < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null; then
  pass 'campaign activation drills migration applies cleanly twice'
else
  fail 'campaign activation drills migration is not re-runnable'
fi

# Even an old pause is not abandoned while its owner backend remains alive.
admin -c 'CREATE TABLE fixture_live_backend(pid integer PRIMARY KEY)' >/dev/null
admin -c "BEGIN; INSERT INTO fixture_live_backend VALUES(pg_backend_pid()); COMMIT; SELECT pg_sleep(30)" >/dev/null 2>&1 &
LIVE_BACKEND_JOB=$!
for _ in $(seq 1 50); do
  [[ "$(scalar 'SELECT count(*) FROM fixture_live_backend')" == 1 ]] && break
  sleep 0.1
done
LIVE_BACKEND_PID="$(scalar 'SELECT pid FROM fixture_live_backend')"
[[ -n "$LIVE_BACKEND_PID" ]] || fail 'could not establish a live pause-owner backend fixture'
admin -c "UPDATE campaign_activation_controller_state SET paused=true,pause_token='live-owner',paused_by='fixture',paused_reason='live owner',paused_at=now()-interval '6 minutes',paused_backend_pid=$LIVE_BACKEND_PID WHERE singleton" >/dev/null
if runtime -c "SELECT * FROM recover_abandoned_campaign_activation_pause('fixture-recovery','must refuse live owner')" >/dev/null 2>&1; then
  fail 'stale pause was recovered while its owner backend was still alive'
else
  pass 'stale pause remains protected while its owner backend is alive'
fi
admin -c "SELECT pg_terminate_backend($LIVE_BACKEND_PID)" >/dev/null
wait "$LIVE_BACKEND_JOB" >/dev/null 2>&1 || true
admin -c "UPDATE campaign_activation_controller_state SET paused=false,pause_token=NULL,paused_by=NULL,paused_reason=NULL,paused_at=NULL,paused_backend_pid=NULL WHERE singleton" >/dev/null

# A write without an activation-bound lease must fail, even for the migration owner.
PLAN_ID="$(admin -tAq -c "INSERT INTO evidence_velocity_plans(mode) VALUES('bounded_write') RETURNING id")"
if admin -c "INSERT INTO evidence_velocity_applied_actions(plan_id) VALUES($PLAN_ID)" >/dev/null 2>&1; then
  fail 'applied action unexpectedly bypassed the controller lease'
else
  pass 'applied action requires an activation-bound controller lease'
fi

# Simulate the exact ambiguous-enable failure: enable commits, then the client backend exits
# without resuming the persisted pause.
runtime >/dev/null <<'SQL'
SELECT pause_token FROM pause_campaign_activation_controller('fixture-drill','ambiguous enable fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write',true,'fixture-drill','ambiguous enable','emergency revoke controller_bounded_write','{"fixture":true}'::jsonb
);
SQL
[[ "$(scalar "SELECT paused || '|' || (paused_backend_pid IS NOT NULL) FROM campaign_activation_controller_state")" == 'true|true' ]] || \
  fail 'ambiguous enable did not leave an authoritative persisted pause'
[[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='controller_bounded_write'")" == t ]] || \
  fail 'ambiguous enable did not commit the mode transition'

DATABASE_URL="postgres://ralph:$RUNTIME_PW@127.0.0.1:$PORT/$DB"
if DATABASE_URL="$DATABASE_URL" bun "$ROOT/scripts/campaign_activation_controls.ts" revoke \
  --mode controller_bounded_write --actor fixture-recovery --reason 'fresh recovery must fail' >/dev/null 2>&1; then
  fail 'fresh pause was recoverable before the bounded stale threshold'
else
  pass 'fresh or still-owned pause cannot be recovered'
fi
[[ "$(scalar "SELECT enabled FROM campaign_activation_modes WHERE mode='controller_bounded_write'")" == t ]] || \
  fail 'failed fresh recovery changed activation authority'

# Backdate only inside the disposable fixture; the owner backend recorded by the original
# pause is gone because the psql process above exited.
admin -c "UPDATE campaign_activation_controller_state SET paused_at=now()-interval '6 minutes' WHERE singleton" >/dev/null
RECOVERY_OUTPUT="$(DATABASE_URL="$DATABASE_URL" bun "$ROOT/scripts/campaign_activation_controls.ts" revoke \
  --mode controller_bounded_write --actor fixture-recovery --reason 'recover abandoned ambiguous enable')"
[[ "$RECOVERY_OUTPUT" == *'"recovery": true'* ]] || fail 'revoke CLI did not advertise recovery mode'
[[ "$(scalar "SELECT paused || '|' || enabled FROM campaign_activation_controller_state CROSS JOIN campaign_activation_modes WHERE mode='controller_bounded_write'")" == 'false|false' ]] || \
  fail 'recovery revoke did not clear the pause and disable the mode'
AMBIGUOUS_ENABLE_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-drill' AND new_enabled ORDER BY id DESC LIMIT 1")"
[[ "$(scalar "SELECT rolled_back_from FROM campaign_activation_transitions WHERE actor='fixture-recovery' ORDER BY id DESC LIMIT 1")" == "$AMBIGUOUS_ENABLE_ID" ]] || \
  fail 'recovery revoke was not linked to the ambiguous committed enable'
pass 'abandoned pause recovery revokes and links the ambiguous enable'

# Re-enable under a normal pause, then prove an active lease blocks activation and a bound
# lease permits the legitimate allocator applied-action write.
runtime >/dev/null <<'SQL'
SELECT pause_token FROM pause_campaign_activation_controller('fixture-allocator','enable legitimate allocator') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write',true,'fixture-allocator','enable allocator fixture','disable controller_bounded_write','{"fixture":true}'::jsonb
);
SELECT resume_campaign_activation_controller(:'pause_token','fixture-allocator');
SQL
runtime -c "SELECT acquire_campaign_activation_controller_run('bounded_write','fixture-run','fixture-lease')" >/dev/null
if runtime -c "SELECT * FROM pause_campaign_activation_controller('fixture-drill','must not race allocator')" >/dev/null 2>&1; then
  fail 'activation pause unexpectedly raced an active allocator lease'
else
  pass 'active allocator lease blocks activation pause'
fi
runtime >/dev/null <<SQL
SELECT set_config('campaign.controller_lease_token','fixture-lease',false);
SELECT bind_campaign_activation_controller_run('fixture-lease',$PLAN_ID);
INSERT INTO evidence_velocity_applied_actions(plan_id) VALUES($PLAN_ID);
SELECT set_config('campaign.controller_lease_token','',false);
SELECT release_campaign_activation_controller_run('fixture-lease');
SQL
[[ "$(scalar "SELECT count(*) FROM evidence_velocity_applied_actions WHERE plan_id=$PLAN_ID")" == 1 ]] || \
  fail 'legitimate activation-bound allocator write remained blocked'
pass 'bound allocator lease permits the legitimate applied action'

# SECURITY DEFINER trigger functions must resolve authoritative public tables even when
# the runtime role shadows every guard input in pg_temp.
if runtime >/dev/null 2>&1 <<'SQL'
CREATE TEMP TABLE campaign_activation_controller_state(singleton boolean,paused boolean,pause_token text);
INSERT INTO campaign_activation_controller_state VALUES(true,true,'fake-pause');
SELECT set_config('campaign.activation_pause_token','fake-pause',false);
SELECT * FROM set_campaign_activation_mode(
  'controller_full_campaign',true,'temp-attacker','temp shadow bypass','disable controller_full_campaign','{}'::jsonb
);
SQL
then fail 'temp shadow table bypassed the authoritative controller pause'; else pass 'temp shadow cannot bypass the controller pause guard'; fi
SHADOW_PLAN_ID="$(admin -tAq -c "INSERT INTO evidence_velocity_plans(mode) VALUES('bounded_write') RETURNING id")"
if runtime >/dev/null 2>&1 <<SQL
CREATE TEMP TABLE campaign_activation_controller_runs(lease_token text,plan_id bigint,mode text,released_at timestamptz,expires_at timestamptz);
CREATE TEMP TABLE evidence_velocity_plans(id bigint,mode text);
CREATE TEMP TABLE campaign_activation_controller_state(singleton boolean,paused boolean);
CREATE TEMP TABLE campaign_activation_modes(mode text,enabled boolean);
INSERT INTO campaign_activation_controller_runs VALUES('fake-lease',$SHADOW_PLAN_ID,'bounded_write',NULL,now()+interval '1 hour');
INSERT INTO evidence_velocity_plans VALUES($SHADOW_PLAN_ID,'bounded_write');
INSERT INTO campaign_activation_controller_state VALUES(true,false);
INSERT INTO campaign_activation_modes VALUES('controller_bounded_write',true);
SELECT set_config('campaign.controller_lease_token','fake-lease',false);
INSERT INTO public.evidence_velocity_applied_actions(plan_id) VALUES($SHADOW_PLAN_ID);
SQL
then fail 'temp shadow tables bypassed the authoritative allocator lease'; else pass 'temp shadows cannot bypass the allocator lease guard'; fi

# Build a same-actor enable/rollback pair and authoritative canary receipt for the narrow
# server-side drill writer.
runtime >/dev/null <<'SQL'
SELECT pause_token FROM pause_campaign_activation_controller('fixture-receipt','receipt fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT transition_id AS enable_id FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-receipt','reset for receipt fixture','restore controller_bounded_write','{"fixture":true}'::jsonb
) \gset reset_
SELECT transition_id AS enable_id FROM set_campaign_activation_mode(
  'controller_bounded_write',true,'fixture-receipt','receipt enable','disable controller_bounded_write','{"fixture":true}'::jsonb
) \gset receipt_
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-receipt','receipt rollback','restore controller_bounded_write','{"fixture":true}'::jsonb,
  :'receipt_enable_id'
);
SELECT resume_campaign_activation_controller(:'pause_token','fixture-receipt');
SQL
RECEIPT_ENABLE_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable'")"
RECEIPT_ROLLBACK_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback'")"
CANARY_ID="$(admin -tAq -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload)
VALUES('sha256:drill-canary','healthy','[{\"id\":\"canary_expected_commit_and_canary_first_verified\",\"ok\":true,\"blocking\":true,\"evidence\":{\"result\":\"pass\",\"feature_name\":\"controller\",\"expected_commit\":\"abcdef1\",\"affected_path\":\"scripts/evidence_velocity_allocator.ts\",\"checks\":[{\"id\":\"deployed\",\"ok\":true}],\"reasons\":[]}}]'::jsonb,'{}') RETURNING id")"

STEPS='[{"id":"observe_only_baseline","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_armed","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_authority_granted","ok":true,"evidence":{"observed":true}},{"id":"canary_blast_radius_verified","ok":true,"evidence":{"observed":true}},{"id":"rolled_back_to_baseline","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_authority_revoked","ok":true,"evidence":{"observed":true}}]'
BASELINE="$(admin -tAq -c "SELECT jsonb_agg(jsonb_build_object('mode',mode,'enabled',enabled) ORDER BY stage) FROM campaign_activation_modes")"
CANARY="$(admin -tAq -c "SELECT jsonb_build_object('id',id,'run_at',run_at::text,'status',status,'checks',checks) FROM evidence_velocity_campaign_reverse_check_results WHERE id=$CANARY_ID")"
STARTED_AT="$(scalar "SELECT transitioned_at-interval '1 second' FROM campaign_activation_transitions WHERE id=$RECEIPT_ENABLE_ID")"

runtime -c "SELECT id FROM record_campaign_activation_drill_run(
  '$STARTED_AT','fixture-receipt','abcdef1','controller_bounded_write',3,'passed',
  '$BASELINE'::jsonb,'$BASELINE'::jsonb,'$STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ROLLBACK_ID,'$CANARY'::jsonb,NULL
)" >/dev/null
[[ "$(scalar 'SELECT count(*) FROM campaign_activation_drill_runs')" == 1 ]] || fail 'validated receipt writer did not persist the passed drill'
pass 'validated writer accepts authoritative transitions, steps, and canary evidence'

if runtime -c "INSERT INTO campaign_activation_drill_runs(started_at,actor,drilled_mode,drilled_stage,outcome,baseline_states,steps,failure_reason)
VALUES(now(),'forger','controller_bounded_write',3,'failed','[]','[]','forged')" >/dev/null 2>&1; then
  fail 'runtime role directly inserted a forged drill receipt'
else
  pass 'runtime role cannot insert drill receipts directly'
fi
if runtime -c "SELECT id FROM record_campaign_activation_drill_run(
  '$STARTED_AT','fixture-receipt','abcdef1','controller_bounded_write',4,'passed',
  '$BASELINE'::jsonb,'$BASELINE'::jsonb,'$STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ROLLBACK_ID,'$CANARY'::jsonb,NULL
)" >/dev/null 2>&1; then
  fail 'mode/stage-mismatched passed receipt was accepted'
else
  pass 'mode/stage-mismatched passed receipt is rejected'
fi
FORGED_STEPS="${STEPS/\{\"observed\":true\}/\{\}}"
if runtime -c "SELECT id FROM record_campaign_activation_drill_run(
  '$STARTED_AT','fixture-receipt','abcdef1','controller_bounded_write',3,'passed',
  '$BASELINE'::jsonb,'$BASELINE'::jsonb,'$FORGED_STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ROLLBACK_ID,'$CANARY'::jsonb,NULL
)" >/dev/null 2>&1; then
  fail 'empty-evidence passed receipt was accepted'
else
  pass 'empty-evidence passed receipt is rejected'
fi

if [[ "$(scalar "SELECT concat_ws(',',has_table_privilege('ralph','campaign_activation_drill_runs','INSERT')::text,has_function_privilege('ralph','record_campaign_activation_drill_run(timestamptz,text,text,text,integer,text,jsonb,jsonb,jsonb,bigint,bigint,jsonb,text)','EXECUTE')::text)")" == 'false,true' ]]; then
  pass 'runtime privileges expose only the validated receipt writer'
else
  fail 'runtime drill receipt privileges are broader or narrower than intended'
fi

echo 'ALL CHECKS PASSED'
