-- #1100 append-only staged activation-drill receipts: reversal evidence, not a checklist.
-- Owner apply command (tables/functions are owned by postgres):
--   ssh ralph-live "sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -" \
--     < scripts/migrate_2026-08-05_campaign_activation_drills.sql
-- Read-only pre-flight identity probe (must identify the intended database before apply):
--   SELECT current_database(), inet_server_port();
-- Re-runnable: every DDL statement is IF NOT EXISTS, DROP IF EXISTS + ADD, or CREATE OR REPLACE.
BEGIN;

CREATE TABLE IF NOT EXISTS campaign_activation_drill_runs (
  id bigserial PRIMARY KEY,
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  actor text NOT NULL,
  git_head text,
  drilled_mode text NOT NULL REFERENCES campaign_activation_modes(mode),
  drilled_stage smallint NOT NULL,
  outcome text NOT NULL,
  baseline_states jsonb NOT NULL,
  final_states jsonb,
  steps jsonb NOT NULL,
  enable_transition_id bigint REFERENCES campaign_activation_transitions(id),
  rollback_transition_id bigint REFERENCES campaign_activation_transitions(id),
  canary_evidence jsonb,
  failure_reason text
);
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_outcome_known_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_outcome_known_check CHECK (outcome IN ('passed','failed','failed_unreverted'));
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_stage_range_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_stage_range_check CHECK (drilled_stage BETWEEN 1 AND 10);
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_actor_nonblank_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_actor_nonblank_check CHECK (btrim(actor) <> '');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_baseline_states_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_baseline_states_array_check CHECK (jsonb_typeof(baseline_states) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_steps_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_steps_array_check CHECK (jsonb_typeof(steps) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_final_states_array_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_final_states_array_check CHECK (final_states IS NULL OR jsonb_typeof(final_states) = 'array');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_canary_evidence_object_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_canary_evidence_object_check CHECK (canary_evidence IS NULL OR jsonb_typeof(canary_evidence) = 'object');
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_passed_evidenced_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_passed_evidenced_check CHECK (
    outcome <> 'passed' OR (finished_at IS NOT NULL AND final_states IS NOT NULL
      AND enable_transition_id IS NOT NULL AND rollback_transition_id IS NOT NULL AND failure_reason IS NULL)
  );
ALTER TABLE campaign_activation_drill_runs
  DROP CONSTRAINT IF EXISTS campaign_activation_drill_runs_nonpassed_reason_check;
ALTER TABLE campaign_activation_drill_runs
  ADD CONSTRAINT campaign_activation_drill_runs_nonpassed_reason_check CHECK (
    outcome = 'passed' OR btrim(COALESCE(failure_reason,'')) <> ''
  );

CREATE OR REPLACE FUNCTION campaign_activation_drill_runs_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'campaign activation drill runs are append-only';
END;
$$;
DROP TRIGGER IF EXISTS trg_campaign_activation_drill_runs_immutable ON campaign_activation_drill_runs;
CREATE TRIGGER trg_campaign_activation_drill_runs_immutable
  BEFORE UPDATE OR DELETE ON campaign_activation_drill_runs
  FOR EACH ROW EXECUTE FUNCTION campaign_activation_drill_runs_immutable();

CREATE INDEX IF NOT EXISTS campaign_activation_drill_runs_finished_idx
  ON campaign_activation_drill_runs (finished_at DESC, id DESC);

REVOKE ALL ON TABLE campaign_activation_drill_runs FROM PUBLIC;
REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    REVOKE ALL ON TABLE campaign_activation_drill_runs FROM ralph;
    REVOKE ALL ON SEQUENCE campaign_activation_drill_runs_id_seq FROM ralph;
    GRANT SELECT, INSERT ON TABLE campaign_activation_drill_runs TO ralph;
    GRANT USAGE, SELECT ON SEQUENCE campaign_activation_drill_runs_id_seq TO ralph;
  END IF;
END;
$$;

COMMIT;
