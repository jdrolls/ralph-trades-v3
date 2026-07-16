-- #1099: daily evidence-velocity allocator state and its deliberately narrow
-- production writer.  This does not install a timer: the post-market pipeline
-- owns ordering and invokes the controller only after reconciliation.
--
-- The writer is intentionally limited to releasing a seat whose *current*
-- certificate is verified.  Repair and replacement remain plan dispositions
-- until their existing, separately guarded bench primitives are invoked by an
-- operator-approved rollout.  A plan can therefore never turn degraded input
-- into an unbounded fleet mutation.
BEGIN;

CREATE TABLE IF NOT EXISTS evidence_velocity_plans (
    id bigserial PRIMARY KEY,
    plan_hash text NOT NULL UNIQUE,
    mode text NOT NULL CHECK (mode IN ('observe','bounded_write','campaign')),
    generated_at timestamptz NOT NULL DEFAULT now(),
    input_as_of timestamptz NOT NULL,
    body jsonb NOT NULL,
    applied_at timestamptz,
    rollback_manifest jsonb NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS evidence_velocity_actions (
    id bigserial PRIMARY KEY,
    plan_id bigint NOT NULL REFERENCES evidence_velocity_plans(id),
    action_key text NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('keep','repair','replace_candidate','release_certified','blocked')),
    live_strategy_id integer,
    winner_id uuid,
    fingerprint text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    applied_at timestamptz,
    outcome jsonb,
    UNIQUE(plan_id, action_key)
);

CREATE INDEX IF NOT EXISTS idx_evidence_velocity_actions_unapplied
    ON evidence_velocity_actions(plan_id, disposition) WHERE applied_at IS NULL;

-- A failed repair remains attached to its fingerprint even after a seat rotates.
-- The controller may count these rows when it enables replacement in a later,
-- separately reviewed rollout; three is a policy limit, not a reset-on-rotation.
CREATE TABLE IF NOT EXISTS evidence_velocity_repair_cycles (
    id bigserial PRIMARY KEY,
    execution_fingerprint text NOT NULL,
    defect_signature text NOT NULL,
    plan_id bigint REFERENCES evidence_velocity_plans(id),
    live_strategy_id integer,
    independently_verified_at timestamptz,
    outcome text NOT NULL CHECK (outcome IN ('planned','verified_failed','verified_fixed')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_evidence_velocity_repair_budget
    ON evidence_velocity_repair_cycles(execution_fingerprint, defect_signature, outcome);

-- Applies exactly one pre-persisted release action.  All checks are repeated
-- under the shared position/open writer lock; a stale plan is a safe no-op.
CREATE OR REPLACE FUNCTION apply_evidence_velocity_release(
    p_plan_id bigint,
    p_action_key text
) RETURNS TABLE(applied boolean, detail text) AS $$
DECLARE
    v_action evidence_velocity_actions%ROWTYPE;
    v_open integer;
    v_fingerprint text;
    v_old_bench jsonb;
    v_retired integer;
BEGIN
    IF p_plan_id IS NULL OR nullif(p_action_key, '') IS NULL THEN
        RAISE EXCEPTION 'apply_evidence_velocity_release: plan and action key are required';
    END IF;
    PERFORM pg_advisory_xact_lock(1163218053);

    SELECT * INTO v_action FROM evidence_velocity_actions
     WHERE plan_id = p_plan_id AND action_key = p_action_key
     FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'apply_evidence_velocity_release: unknown action'; END IF;
    IF v_action.disposition <> 'release_certified' THEN
        RAISE EXCEPTION 'apply_evidence_velocity_release: action is not release_certified';
    END IF;
    IF v_action.applied_at IS NOT NULL THEN
        applied := false; detail := 'idempotent: already applied'; RETURN NEXT; RETURN;
    END IF;

    SELECT count(*) INTO v_open FROM live_positions
     WHERE live_strategy_id = v_action.live_strategy_id AND closed_at IS NULL;
    IF v_open > 0 THEN
        applied := false; detail := format('deferred: %s open position(s)', v_open); RETURN NEXT; RETURN;
    END IF;

    SELECT av.execution_fingerprint INTO v_fingerprint
      FROM live_strategies ls
      JOIN archetype_verdicts av ON av.archetype_key = ls.archetype_key
     WHERE ls.id = v_action.live_strategy_id
       AND ls.role = 'bench' AND ls.is_enabled = true
       AND av.status = 'archetype_verified'
       AND av.lifecycle_status = 'certified'
     FOR UPDATE OF ls;
    IF NOT FOUND OR v_fingerprint IS DISTINCT FROM v_action.fingerprint THEN
        applied := false; detail := 'stale: seat/certificate/fingerprint precondition failed'; RETURN NEXT; RETURN;
    END IF;

    -- Lock the rows in a subquery before aggregating; PostgreSQL rejects FOR
    -- UPDATE directly on an aggregate query.
    SELECT jsonb_agg(to_jsonb(locked)) INTO v_old_bench FROM (
      SELECT b.* FROM forward_test_bench b
       WHERE b.sim_account_id = (SELECT sim_account_id FROM live_strategies WHERE id = v_action.live_strategy_id)
         AND b.winner_id = v_action.winner_id AND b.status IN ('testing','graduated')
       FOR UPDATE
    ) locked;

    UPDATE forward_test_bench
       SET status = 'retired', retire_reason = 'allocator_release_certified'
     WHERE sim_account_id = (SELECT sim_account_id FROM live_strategies WHERE id = v_action.live_strategy_id)
       AND winner_id = v_action.winner_id AND status IN ('testing','graduated');
    GET DIAGNOSTICS v_retired = ROW_COUNT;
    IF v_retired <> 1 THEN
        RAISE EXCEPTION 'apply_evidence_velocity_release: expected exactly one active bench row, got %', v_retired;
    END IF;
    UPDATE live_strategies SET is_enabled = false, updated_at = now()
     WHERE id = v_action.live_strategy_id AND role = 'bench' AND is_enabled = true
       AND NOT EXISTS (SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id = v_action.live_strategy_id AND lp.closed_at IS NULL);
    IF NOT FOUND THEN RAISE EXCEPTION 'apply_evidence_velocity_release: live seat changed during release'; END IF;

    UPDATE evidence_velocity_actions SET applied_at = now(), outcome = jsonb_build_object('result','released')
     WHERE id = v_action.id;
    UPDATE evidence_velocity_plans SET applied_at = COALESCE(applied_at, now()),
      rollback_manifest = rollback_manifest || jsonb_build_array(jsonb_build_object('action_key',p_action_key,'bench_rows',COALESCE(v_old_bench,'[]'::jsonb)))
     WHERE id = p_plan_id;
    applied := true; detail := 'released'; RETURN NEXT;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE src text;
BEGIN
 SELECT pg_get_functiondef('apply_evidence_velocity_release(bigint,text)'::regprocedure) INTO src;
 IF src NOT LIKE '%pg_advisory_xact_lock(1163218053)%' OR src NOT LIKE '%closed_at IS NULL%' THEN
   RAISE EXCEPTION '#1099 migration FAILED: writer missing lock or open-position guard';
 END IF;
END $$;
COMMIT;
