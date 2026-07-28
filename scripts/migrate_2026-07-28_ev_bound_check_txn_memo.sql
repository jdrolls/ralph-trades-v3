-- #1291: memoize the deferred plan-actions bound check per transaction.
--
-- Root cause (verified live 2026-07-28): trg_evidence_velocity_plan_actions_bound_*
-- are DEFERRABLE INITIALLY DEFERRED row-level constraint triggers, so a persist of
-- N action rows queues N deferred invocations at COMMIT. Each invocation of
-- assert_evidence_velocity_plan_actions_bound() re-validates the ENTIRE plan:
-- loads the toasted body jsonb, validates it, and loops every body action with a
-- per-action assertion. For the first full allocator persist (854-action plan,
-- 940 action rows) that is ~800k redundant validations — the backend spun at
-- ~97% CPU inside COMMIT for 30+ minutes until TimeoutStartSec killed the unit
-- (twice: pids 2621618, 2641509).
--
-- Fix: transaction-scoped memo via set_config(..., is_local=true). Deferred
-- triggers fire AFTER all statements, at commit — the complete final state
-- exists when the FIRST queued invocation runs, so the first invocation's full
-- validation covers the transaction and the remaining invocations for the same
-- plan are provably redundant. Integrity semantics are unchanged:
--   - the full check still runs at least once per (plan, transaction)
--   - a failing state still raises and aborts the commit
--   - direct (non-deferred) callers inside a txn get the same guarantee; the
--     memo never crosses transaction boundaries (is_local GUC resets on
--     commit/rollback)
--
-- Owner apply — from the BOX's pulled origin/main checkout:
--   ssh ralph-live "cd ~/live/ralph-trades-v3 && git pull --ff-only origin main && \
--     cat scripts/migrate_2026-07-28_ev_bound_check_txn_memo.sql | \
--     sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -"
-- Re-runnable: CREATE OR REPLACE only; no schema or trigger changes.

BEGIN;

CREATE OR REPLACE FUNCTION public.assert_evidence_velocity_plan_actions_bound(p_plan_id bigint)
RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  plan_body jsonb;
  body_action jsonb;
  action_row record;
  expected_count integer;
  actual_count integer;
  memo text;
  memo_key text;
BEGIN
  -- #1291 txn-scoped memo: deferred constraint triggers queue one invocation per
  -- row; the complete final state exists at commit, so after one full validation
  -- of this plan in this transaction the remaining invocations are redundant.
  memo_key := '|' || p_plan_id::text || '|';
  memo := current_setting('ralph.ev_bound_validated_plans', true);
  IF memo IS NOT NULL AND position(memo_key in memo) > 0 THEN
    RETURN;
  END IF;

  SELECT body INTO plan_body FROM evidence_velocity_plans WHERE id = p_plan_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'evidence velocity action parent plan does not exist';
  END IF;
  PERFORM assert_evidence_velocity_plan_body_valid(plan_body);
  expected_count := jsonb_array_length(plan_body->'actions');
  SELECT count(*) INTO actual_count FROM evidence_velocity_actions WHERE plan_id = p_plan_id;
  IF actual_count <> expected_count THEN
    RAISE EXCEPTION 'evidence velocity plan id % has % relational actions; immutable body requires %',
      p_plan_id, actual_count, expected_count;
  END IF;
  FOR body_action IN SELECT value FROM jsonb_array_elements(plan_body->'actions') LOOP
    SELECT * INTO action_row FROM evidence_velocity_actions
     WHERE plan_id = p_plan_id AND action_key = body_action->>'key';
    IF NOT FOUND THEN
      RAISE EXCEPTION 'evidence velocity plan id % is missing relational action %',
        p_plan_id, body_action->>'key';
    END IF;
    PERFORM assert_evidence_velocity_action_bound(
      action_row.plan_id, action_row.action_key, action_row.disposition,
      action_row.classification, action_row.live_strategy_id, action_row.winner_id,
      action_row.fingerprint, action_row.payload);
  END LOOP;

  -- Mark AFTER the full validation succeeded; is_local=true scopes to this txn.
  PERFORM set_config('ralph.ev_bound_validated_plans',
    COALESCE(memo, '') || memo_key, true);
END $$;

COMMIT;
