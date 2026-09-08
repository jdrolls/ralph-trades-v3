#!/usr/bin/env bash
# #1100 disposable drill/lease/recovery migration contract. Never uses host/default Postgres.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="ft1100_campaign_activation_drills_$$"
DB="ft1100_campaign_activation_drills"
PW="ft1100_campaign_activation_drills"
RUNTIME_PW="ft1100_campaign_activation_runtime"
PRODUCER="fixture_reverse_check_producer"
PRODUCER_PW="ft1100_campaign_activation_producer"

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
producer() { docker exec -e PGPASSWORD="$PRODUCER_PW" -i "$CONTAINER" psql -X -h 127.0.0.1 -U "$PRODUCER" -d "$DB" -v ON_ERROR_STOP=1 "$@"; }
scalar() { admin -tAq -c "$1"; }
docker exec -e PGPASSWORD="$PW" "$CONTAINER" psql -X -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE $DB" >/dev/null

# Mandatory identity probe before fixture DDL or writes.
echo "fixture host port: $PORT"
[[ "$(scalar "SELECT current_database() || '|' || inet_server_port()")" == "$DB|5432" ]] || \
  fail 'refusing writes outside disposable fixture database'
CLUSTER_ID="$(scalar "SELECT (pg_control_system()).system_identifier::text")"
[[ -n "$CLUSTER_ID" ]] || fail 'fixture could not resolve disposable PostgreSQL cluster identity'
MIGRATION_OWNER=postgres

admin -c "CREATE ROLE ralph LOGIN PASSWORD '$RUNTIME_PW'; CREATE ROLE $PRODUCER LOGIN PASSWORD '$PRODUCER_PW'" >/dev/null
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
-- Minimal activation fixture has no release-drill receipts; every plan is daily.
-- The full receipt/view contract is exercised by test_release_drill_postgres.py.
CREATE VIEW evidence_velocity_daily_plans AS SELECT * FROM evidence_velocity_plans;
GRANT SELECT ON evidence_velocity_plans,evidence_velocity_daily_plans TO ralph;
GRANT SELECT,INSERT ON evidence_velocity_applied_actions TO ralph;
SQL
admin -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" -v campaign_reverse_check_producer_role="$PRODUCER" < "$ROOT/scripts/migrate_2026-07-18_campaign_reverse_check_results.sql" >/dev/null
admin < "$ROOT/scripts/migrate_2026-07-27_campaign_activation_controls.sql" >/dev/null
if admin < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null 2>&1; then
  fail 'drill migration accepted absent database identity preconditions'
fi
if admin -v campaign_expected_database=wrong_database -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null 2>&1; then
  fail 'drill migration accepted a mismatched expected database identity'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id=wrong_cluster -v campaign_expected_owner="$MIGRATION_OWNER" < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null 2>&1; then
  fail 'drill migration accepted a mismatched expected cluster identity'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner=ralph < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null 2>&1; then
  fail 'drill migration accepted an incorrect expected migration owner'
fi
if runtime -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner=ralph < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null 2>&1; then
  fail 'drill migration accepted ralph as the migration owner'
fi
if admin -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null &&
   admin -v campaign_expected_database="$DB" -v campaign_expected_port=5432 -v campaign_expected_cluster_id="$CLUSTER_ID" -v campaign_expected_owner="$MIGRATION_OWNER" < "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" >/dev/null; then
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

# A leaked pause token in a second backend must not grant authority: the
# transition guard binds the enable to the backend that established the pause.
BACKEND_PAUSE_OUTPUT="$(mktemp)"
runtime >"$BACKEND_PAUSE_OUTPUT" 2>&1 <<'SQL' &
SELECT pause_token FROM pause_campaign_activation_controller('fixture-pause-owner','backend-bound transition fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT pg_sleep(3);
SELECT resume_campaign_activation_controller(:'pause_token','fixture-pause-owner');
SQL
BACKEND_PAUSE_JOB=$!
for _ in $(seq 1 50); do
  [[ -n "$(scalar "SELECT pause_token FROM campaign_activation_controller_state WHERE singleton AND paused AND paused_by='fixture-pause-owner'")" ]] && break
  sleep 0.1
done
LEAKED_PAUSE_TOKEN="$(scalar "SELECT pause_token FROM campaign_activation_controller_state WHERE singleton AND paused AND paused_by='fixture-pause-owner'")"
[[ -n "$LEAKED_PAUSE_TOKEN" ]] || fail 'fixture did not establish a live pause-owner backend'
if runtime >/dev/null 2>&1 <<SQL
SELECT set_config('campaign.activation_pause_token','$LEAKED_PAUSE_TOKEN',false);
SELECT * FROM set_campaign_activation_mode('controller_bounded_write',true,'fixture-other-backend','leaked pause token','disable controller_bounded_write','{}'::jsonb);
SQL
then fail 'different backend enabled authority with a leaked pause token'; else pass 'leaked pause token cannot cross Postgres backends for authority enable'; fi
wait "$BACKEND_PAUSE_JOB" || { cat "$BACKEND_PAUSE_OUTPUT" >&2; fail 'pause-owner backend fixture did not resume cleanly'; }
rm -f "$BACKEND_PAUSE_OUTPUT"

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

# Fault-inject the drill's first rollback after its enable committed. The persisted
# pause must survive the failed rollback, so the allocator's guarded write stays
# rejected until an explicit recovery/revocation path repairs the authority state.
PAUSE_TOKEN="$(scalar "SELECT pause_token FROM campaign_activation_controller_state WHERE singleton")"
admin -c 'REVOKE EXECUTE ON FUNCTION set_campaign_activation_mode(text,boolean,text,text,text,jsonb,bigint) FROM ralph' >/dev/null
if runtime >/dev/null 2>&1 <<SQL
SELECT set_config('campaign.activation_pause_token','$PAUSE_TOKEN',false);
SELECT * FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-fault','forced rollback failure','restore controller_bounded_write','{}'::jsonb
);
SQL
then fail 'fault-injected rollback unexpectedly succeeded'; else pass 'fault-injected rollback fails after committed enable'; fi
admin -c 'GRANT EXECUTE ON FUNCTION set_campaign_activation_mode(text,boolean,text,text,text,jsonb,bigint) TO ralph' >/dev/null
[[ "$(scalar "SELECT paused || '|' || enabled FROM campaign_activation_controller_state CROSS JOIN campaign_activation_modes WHERE singleton AND mode='controller_bounded_write'")" == 'true|true' ]] || \
  fail 'failed rollback cleared the persisted pause or authority'
PAUSED_PLAN_ID="$(admin -tAq -c "INSERT INTO evidence_velocity_plans(mode) VALUES('bounded_write') RETURNING id")"
if admin -c "INSERT INTO evidence_velocity_applied_actions(plan_id) VALUES($PAUSED_PLAN_ID)" >/dev/null 2>&1; then
  fail 'allocator write bypassed the persisted pause after rollback failure'
else
  pass 'persisted pause rejects allocator writes after rollback failure'
fi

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

# The canary writer is a separate privileged role. A pre-enable receipt is
# deliberately created first; it must never be accepted as proof of the later arm.
CANARY_CHECKS='[{"id":"canary_expected_commit_and_canary_first_verified","ok":true,"blocking":true,"evidence":{"result":"pass","feature_name":"controller","expected_commit":"abcdef1","affected_path":"scripts/evidence_velocity_allocator.ts","checks":[{"id":"deployed","ok":true}],"reasons":[]}}]'
producer -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES('sha256:drill-pre-enable','healthy','$CANARY_CHECKS'::jsonb,'{}')" >/dev/null
PRE_CANARY_ID="$(scalar "SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-pre-enable'")"
STEPS='[{"id":"observe_only_baseline","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_armed","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_authority_granted","ok":true,"evidence":{"observed":true}},{"id":"canary_blast_radius_verified","ok":true,"evidence":{"observed":true}},{"id":"rolled_back_to_baseline","ok":true,"evidence":{"observed":true}},{"id":"bounded_write_authority_revoked","ok":true,"evidence":{"observed":true}}]'

# Keep the originating runtime connection open across begin, enable, rollback, and
# receipt write. The sleeps create deterministic fixture windows for the independent
# producer: one receipt while armed and one after rollback.
RECEIPT_OUTPUT="$(mktemp)"
runtime >"$RECEIPT_OUTPUT" 2>&1 <<SQL &
SELECT pause_token FROM pause_campaign_activation_controller('fixture-receipt','receipt fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT transition_id AS reset_id FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-receipt','reset for receipt fixture','restore controller_bounded_write','{"fixture":true}'::jsonb
) \gset reset_
SELECT session_token FROM begin_campaign_activation_drill('fixture-receipt','controller_bounded_write') \gset drill_
SELECT set_config('campaign.activation_drill_session_token', :'drill_session_token', false);
SELECT transition_id AS enable_id FROM set_campaign_activation_mode(
  'controller_bounded_write',true,'fixture-receipt','receipt enable','disable controller_bounded_write',
  jsonb_build_object('fixture',true,'drill_session_token', :'drill_session_token')
) \gset receipt_
SELECT request_campaign_activation_drill_canary(:'drill_session_token',:'receipt_enable_id',120);
SELECT pg_sleep(3);
SELECT transition_id AS rollback_id FROM set_campaign_activation_mode(
  'controller_bounded_write',false,'fixture-receipt','receipt rollback','restore controller_bounded_write',
  jsonb_build_object('fixture',true,'drill_session_token', :'drill_session_token'), :'receipt_enable_id'
) \gset receipt_
SELECT pg_sleep(3);
SELECT id AS pre_canary_id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-pre-enable' \gset canary_
SELECT id AS mid_canary_id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-armed' \gset canary_
SELECT id AS post_canary_id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-post-rollback' \gset canary_
DO \$\$
BEGIN
  BEGIN
    PERFORM * FROM record_campaign_activation_drill_run(
      current_setting('campaign.activation_drill_session_token'), '$STEPS'::jsonb,
      (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable'),
      (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback'),
      (SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-pre-enable')
    );
    RAISE EXCEPTION 'pre-enable canary unexpectedly accepted';
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM = 'pre-enable canary unexpectedly accepted' OR SQLERRM !~ 'enable-to-rollback transition interval' THEN RAISE; END IF;
  END;
  BEGIN
    PERFORM * FROM record_campaign_activation_drill_run(
      current_setting('campaign.activation_drill_session_token'), '$STEPS'::jsonb,
      (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable'),
      (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback'),
      (SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-post-rollback')
    );
    RAISE EXCEPTION 'post-rollback canary unexpectedly accepted';
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM = 'post-rollback canary unexpectedly accepted' OR SQLERRM !~ 'enable-to-rollback transition interval' THEN RAISE; END IF;
  END;
END
\$\$;
DO \$\$
DECLARE bad record;
BEGIN
  FOR bad IN SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash LIKE 'sha256:malformed-%' LOOP
    BEGIN
      PERFORM * FROM record_campaign_activation_drill_run(
        current_setting('campaign.activation_drill_session_token'), '$STEPS'::jsonb,
        (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable'),
        (SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback'), bad.id);
      RAISE EXCEPTION 'malformed canary unexpectedly accepted';
    EXCEPTION WHEN OTHERS THEN
      IF SQLERRM <> 'drill canary execution is not proven' THEN RAISE; END IF;
    END;
  END LOOP;
END
\$\$;
SELECT id FROM record_campaign_activation_drill_run(:'drill_session_token','$STEPS'::jsonb,:'receipt_enable_id',:'receipt_rollback_id',:'canary_mid_canary_id');
SELECT resume_campaign_activation_controller(:'pause_token','fixture-receipt');
SQL
RECEIPT_JOB=$!
for _ in $(seq 1 50); do
  [[ -n "$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable' LIMIT 1")" ]] && break
  sleep 0.1
done
RECEIPT_ENABLE_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt enable'")"
[[ -n "$RECEIPT_ENABLE_ID" ]] || fail 'fixture did not commit enable transition'

# A different Postgres backend can learn both opaque values but cannot write a receipt:
# session nonce + active pause identity are bound to the original backend PID.
DRILL_SESSION_TOKEN="$(scalar "SELECT session_token FROM campaign_activation_drill_sessions WHERE actor='fixture-receipt' ORDER BY opened_at DESC LIMIT 1")"
PAUSE_TOKEN="$(scalar "SELECT pause_token FROM campaign_activation_controller_state WHERE singleton")"
if runtime >/dev/null 2>&1 <<SQL
SELECT set_config('campaign.activation_pause_token','$PAUSE_TOKEN',false);
SELECT set_config('campaign.activation_drill_session_token','$DRILL_SESSION_TOKEN',false);
SELECT * FROM record_campaign_activation_drill_run('$DRILL_SESSION_TOKEN','$STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ENABLE_ID,$PRE_CANARY_ID);
SQL
then fail 'a different runtime backend used a leaked drill nonce'; else pass 'leaked nonce cannot cross Postgres backends'; fi

producer -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES('sha256:drill-armed','healthy','$CANARY_CHECKS'::jsonb,jsonb_build_object('activation_drill_session_token','$DRILL_SESSION_TOKEN'))" >/dev/null
# Each malformed independently stored receipt must be rejected at the SQL
# boundary even if a runtime caller skips the TypeScript validator entirely.
producer >/dev/null <<SQL
INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload)
SELECT 'sha256:malformed-' || name,'healthy',checks,
  jsonb_build_object('activation_drill_session_token','$DRILL_SESSION_TOKEN')
FROM (VALUES
  ('missing-result', '$CANARY_CHECKS'::jsonb #- '{0,evidence,result}'),
  ('missing-blocking', '$CANARY_CHECKS'::jsonb #- '{0,blocking}'),
  ('advisory', jsonb_set('$CANARY_CHECKS'::jsonb,'{0,blocking}','false')),
  ('string-ok', jsonb_set('$CANARY_CHECKS'::jsonb,'{0,ok}','"true"')),
  ('string-subcheck-ok', jsonb_set('$CANARY_CHECKS'::jsonb,'{0,evidence,checks,0,ok}','"true"'))
) AS malformed(name,checks);
SQL
[[ "$(scalar "SELECT count(*) FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash LIKE 'sha256:malformed-%'")" == 5 ]] || fail 'malformed canary corpus was not populated'
MID_CANARY_ID="$(scalar "SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-armed'")"
[[ -n "$MID_CANARY_ID" ]] || fail 'independent producer did not append armed canary'
for _ in $(seq 1 50); do
  [[ -n "$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback' LIMIT 1")" ]] && break
  sleep 0.1
done
RECEIPT_ROLLBACK_ID="$(scalar "SELECT id FROM campaign_activation_transitions WHERE actor='fixture-receipt' AND reason='receipt rollback'")"
[[ -n "$RECEIPT_ROLLBACK_ID" ]] || fail 'fixture did not commit rollback transition'
# The producer tries to backdate this post-rollback receipt into the armed interval.
# The database-owned run_at trigger must overwrite it, and the writer must reject it.
producer -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,run_at,status,checks,payload) VALUES('sha256:drill-post-rollback','2000-01-01T00:00:00Z','healthy','$CANARY_CHECKS'::jsonb,'{}')" >/dev/null
POST_CANARY_ID="$(scalar "SELECT id FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash='sha256:drill-post-rollback'")"
[[ -n "$POST_CANARY_ID" ]] || fail 'independent producer did not append post-rollback canary'
[[ "$(scalar "SELECT run_at > (SELECT transitioned_at FROM campaign_activation_transitions WHERE id=$RECEIPT_ROLLBACK_ID) FROM evidence_velocity_campaign_reverse_check_results WHERE id=$POST_CANARY_ID")" == t ]] || fail 'database-owned run_at did not expose the post-rollback receipt timing'
wait "$RECEIPT_JOB" || { cat "$RECEIPT_OUTPUT" >&2; fail 'originating runtime session could not write the validated drill receipt'; }
rm -f "$RECEIPT_OUTPUT"
[[ "$(scalar 'SELECT count(*) FROM campaign_activation_drill_runs')" == 1 ]] || fail 'validated receipt writer did not persist the passed drill'
pass 'only a canary inside the enable-to-rollback interval can evidence the drill'

# A normal runtime caller must not be able to replay historical rows and caller-owned
# receipt payload into a second passed drill. The secure lifecycle binds one fresh,
# server-issued session nonce to exactly one enable/rollback/canary window.
if runtime -c "SELECT id FROM record_campaign_activation_drill_run('$DRILL_SESSION_TOKEN','$STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ROLLBACK_ID,$MID_CANARY_ID)" >/dev/null 2>&1; then
  fail 'runtime role replayed historical rows into a forged passed drill receipt'
else
  pass 'runtime cannot replay historical drill inputs into a passed receipt'
fi

# An abandoned session's pause can only rotate through the existing recovery flow;
# its leaked nonce remains bound to the dead original pause/backend after recovery.
runtime >/dev/null <<'SQL'
SELECT pause_token FROM pause_campaign_activation_controller('fixture-abandoned','abandoned nonce fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT session_token FROM begin_campaign_activation_drill('fixture-abandoned','controller_bounded_write') \gset drill_
SELECT set_config('campaign.activation_drill_session_token', :'drill_session_token', false);
SQL
ABANDONED_TOKEN="$(scalar "SELECT session_token FROM campaign_activation_drill_sessions WHERE actor='fixture-abandoned' ORDER BY opened_at DESC LIMIT 1")"
admin -c "UPDATE campaign_activation_controller_state SET paused_at=now()-interval '6 minutes' WHERE singleton" >/dev/null
runtime >/dev/null <<SQL
SELECT pause_token FROM recover_abandoned_campaign_activation_pause('fixture-recovered','recover abandoned nonce fixture') \gset
SELECT set_config('campaign.activation_pause_token', :'pause_token', false);
SELECT set_config('campaign.activation_drill_session_token','$ABANDONED_TOKEN', false);
DO \$\$
BEGIN
  BEGIN
    PERFORM * FROM record_campaign_activation_drill_run('$ABANDONED_TOKEN','$STEPS'::jsonb,$RECEIPT_ENABLE_ID,$RECEIPT_ROLLBACK_ID,$MID_CANARY_ID);
    RAISE EXCEPTION 'recovered pause unexpectedly accepted leaked nonce';
  EXCEPTION WHEN OTHERS THEN
    IF SQLERRM = 'recovered pause unexpectedly accepted leaked nonce' OR SQLERRM !~ 'originating active pause session' THEN RAISE; END IF;
  END;
END
\$\$;
SELECT resume_campaign_activation_controller(:'pause_token','fixture-recovered');
SQL
pass 'recovered pause cannot revive a leaked abandoned drill nonce'

if runtime -c "INSERT INTO campaign_activation_drill_runs(started_at,actor,drilled_mode,drilled_stage,outcome,baseline_states,steps,failure_reason) VALUES(now(),'forger','controller_bounded_write',3,'failed','[]','[]','forged')" >/dev/null 2>&1; then
  fail 'runtime role directly inserted a forged drill receipt'
else
  pass 'runtime role cannot insert drill receipts directly'
fi
if runtime -c "INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,status,checks,payload) VALUES('sha256:runtime-forgery','healthy','[]'::jsonb,'{}'::jsonb)" >/dev/null 2>&1; then
  fail 'runtime role directly inserted a fresh drill canary receipt'
else
  pass 'runtime role cannot forge a fresh drill canary receipt'
fi
if [[ "$(scalar "SELECT concat_ws(',',has_table_privilege('ralph','campaign_activation_drill_runs','INSERT')::text,has_function_privilege('ralph','begin_campaign_activation_drill(text,text)','EXECUTE')::text,has_function_privilege('ralph','record_campaign_activation_drill_run(text,jsonb,bigint,bigint,bigint)','EXECUTE')::text,has_table_privilege('ralph','evidence_velocity_campaign_reverse_check_results','TRUNCATE')::text,has_table_privilege('$PRODUCER','evidence_velocity_campaign_reverse_check_results','INSERT')::text)")" == 'false,true,true,false,true' ]]; then
  pass 'runtime and independent producer privileges are minimally separated'
else
  fail 'runtime drill receipt privileges are broader or narrower than intended'
fi

grep -Fq 'v_canary.run_at <= r.expires_at' "$ROOT/scripts/migrate_2026-08-05_campaign_activation_drills.sql" \
  || fail 'late independent canary receipts are not rejected by the durable request expiry condition'
pass 'late request receipts cannot satisfy the durable canary acceptance window'
echo 'ALL CHECKS PASSED'
