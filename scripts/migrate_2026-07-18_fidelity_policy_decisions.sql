-- #1097 slice 2: immutable evaluator calibration and fail-closed policy receipts.
-- Additive/idempotent. This migration creates append-only review state only;
-- it never writes live_strategies, prop_farm_accounts, risk configuration, or deploy state.
-- Inspect this identity receipt and the existing closed-set constraints before DDL.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass AS relation, conname, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid IN (
  COALESCE(to_regclass('public.fidelity_policy_decisions')::oid, 0::oid),
  COALESCE(to_regclass('public.fidelity_evaluator_calibrations')::oid, 0::oid)
)
ORDER BY conrelid::regclass::text, conname;

BEGIN;

CREATE TABLE IF NOT EXISTS fidelity_policy_decisions (
  id bigserial PRIMARY KEY,
  decision_hash text NOT NULL UNIQUE CHECK (decision_hash ~ '^sha256:[0-9a-f]{64}$'),
  bundle_hash text NOT NULL CHECK (bundle_hash ~ '^sha256:[0-9a-f]{64}$'),
  -- Closed set: policy emits only these two literals; there is no implicit/unknown approval.
  decision text NOT NULL CHECK (decision IN ('approve', 'block')),
  reasons jsonb NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),
  evaluator_verdict jsonb NOT NULL CHECK (jsonb_typeof(evaluator_verdict) = 'object'),
  calibration_state text NOT NULL,
  evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
  decided_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fidelity_policy_decisions_bundle
  ON fidelity_policy_decisions(bundle_hash, decided_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS fidelity_evaluator_calibrations (
  id bigserial PRIMARY KEY,
  calibration_hash text NOT NULL UNIQUE CHECK (calibration_hash ~ '^sha256:[0-9a-f]{64}$'),
  -- Closed set: an evaluator is either calibrated or observe-only; absence is handled as observe-only.
  calibration_state text NOT NULL CHECK (calibration_state IN ('calibrated', 'observe_only')),
  labeled_count integer NOT NULL CHECK (labeled_count >= 0),
  false_positive_rate numeric CHECK (false_positive_rate BETWEEN 0 AND 1),
  false_negative_rate numeric CHECK (false_negative_rate BETWEEN 0 AND 1),
  slo jsonb NOT NULL CHECK (jsonb_typeof(slo) = 'object'),
  reason text NOT NULL,
  report jsonb NOT NULL CHECK (jsonb_typeof(report) = 'object'),
  model_id text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fidelity_evaluator_calibrations_latest
  ON fidelity_evaluator_calibrations(created_at DESC, id DESC);

CREATE OR REPLACE FUNCTION fidelity_policy_decision_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'fidelity policy decisions are immutable';
END
$fn$;

DROP TRIGGER IF EXISTS trg_fidelity_policy_decision_immutable
  ON fidelity_policy_decisions;
CREATE TRIGGER trg_fidelity_policy_decision_immutable
  BEFORE UPDATE OR DELETE ON fidelity_policy_decisions
  FOR EACH ROW EXECUTE FUNCTION fidelity_policy_decision_immutable();

CREATE OR REPLACE FUNCTION fidelity_evaluator_calibration_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'fidelity evaluator calibrations are immutable';
END
$fn$;

DROP TRIGGER IF EXISTS trg_fidelity_evaluator_calibration_immutable
  ON fidelity_evaluator_calibrations;
CREATE TRIGGER trg_fidelity_evaluator_calibration_immutable
  BEFORE UPDATE OR DELETE ON fidelity_evaluator_calibrations
  FOR EACH ROW EXECUTE FUNCTION fidelity_evaluator_calibration_immutable();

REVOKE UPDATE, DELETE ON TABLE fidelity_policy_decisions FROM PUBLIC;
REVOKE UPDATE, DELETE ON TABLE fidelity_evaluator_calibrations FROM PUBLIC;
REVOKE ALL ON SEQUENCE fidelity_policy_decisions_id_seq FROM PUBLIC;
REVOKE ALL ON SEQUENCE fidelity_evaluator_calibrations_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION fidelity_policy_decision_immutable() FROM PUBLIC;
REVOKE ALL ON FUNCTION fidelity_evaluator_calibration_immutable() FROM PUBLIC;

-- The audit runtime has append-only custody, never UPDATE/DELETE/TRUNCATE.
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    EXECUTE 'REVOKE UPDATE, DELETE ON TABLE public.fidelity_policy_decisions FROM ralph';
    EXECUTE 'REVOKE UPDATE, DELETE ON TABLE public.fidelity_evaluator_calibrations FROM ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.fidelity_policy_decisions TO ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.fidelity_evaluator_calibrations TO ralph';
    EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.fidelity_policy_decisions_id_seq TO ralph';
    EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.fidelity_evaluator_calibrations_id_seq TO ralph';
  END IF;
END
$grant$;

-- Structural proof: required columns and both closed-set checks must be installed.
DO $verify$
DECLARE missing_columns text[];
BEGIN
  SELECT array_agg(required.table_name || '.' || required.column_name ORDER BY required.table_name, required.column_name)
  INTO missing_columns
  FROM (VALUES
    ('fidelity_policy_decisions', 'decision_hash'),
    ('fidelity_policy_decisions', 'bundle_hash'),
    ('fidelity_policy_decisions', 'evaluator_verdict'),
    ('fidelity_policy_decisions', 'evidence'),
    ('fidelity_evaluator_calibrations', 'calibration_hash'),
    ('fidelity_evaluator_calibrations', 'calibration_state'),
    ('fidelity_evaluator_calibrations', 'report'),
    ('fidelity_evaluator_calibrations', 'model_id')
  ) AS required(table_name, column_name)
  WHERE NOT EXISTS (
    SELECT 1 FROM information_schema.columns c
    WHERE c.table_schema = 'public'
      AND c.table_name = required.table_name
      AND c.column_name = required.column_name
  );
  IF missing_columns IS NOT NULL THEN
    RAISE EXCEPTION '#1097 fidelity policy columns missing: %', missing_columns;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.fidelity_policy_decisions'::regclass
      AND pg_get_constraintdef(oid) LIKE '%approve%block%'
  ) THEN
    RAISE EXCEPTION '#1097 policy decision closed-set CHECK missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.fidelity_evaluator_calibrations'::regclass
      AND pg_get_constraintdef(oid) LIKE '%calibrated%observe_only%'
  ) THEN
    RAISE EXCEPTION '#1097 calibration state closed-set CHECK missing';
  END IF;
END
$verify$;

COMMIT;
