-- #1097 slice 1: immutable, fingerprint-pinned execution-fidelity evidence.
-- Additive/idempotent. This migration creates only an append-only evidence table;
-- it never writes live_strategies, prop_farm_accounts, risk configuration, or deploy state.
-- Inspect this identity receipt before allowing any DDL below to run.
SELECT current_database(), inet_server_port();
SELECT conname, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid = COALESCE(to_regclass('public.execution_fidelity_evidence_bundles'), 0::regclass)
ORDER BY conname;

BEGIN;

CREATE TABLE IF NOT EXISTS execution_fidelity_evidence_bundles (
  id bigserial PRIMARY KEY,
  bundle_hash text NOT NULL UNIQUE CHECK (bundle_hash ~ '^sha256:[0-9a-f]{64}$'),
  bundle_schema_version text NOT NULL CHECK (bundle_schema_version = 'execution-fidelity-evidence/v1'),
  audit_date date NOT NULL,
  audit_run_ids jsonb NOT NULL CHECK (jsonb_typeof(audit_run_ids) = 'object' AND audit_run_ids <> '{}'::jsonb),
  archetype_key text NOT NULL CHECK (length(archetype_key) > 0),
  execution_fingerprint text NOT NULL CHECK (execution_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
  fingerprint_schema_version text NOT NULL CHECK (fingerprint_schema_version = 'execution-fingerprint/v1'),
  category text NOT NULL CHECK (category IN (
    'F_COPY_TRADE_PNL_DIVERGENCE', 'F_BUG_PHANTOM_TRADES',
    'F_BUG_DIRECTION_MISMATCH', 'F_BUG_EXTRA_TRADES',
    'F_BUG_PHANTOM_DB_FILL', 'F_BUG_RACE_FILL_MISS',
    'F_BUG_ACCOUNT_COLLISION', 'I_SUPPRESSION_DIVERGENCE'
  )),
  confidence text NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
  evidence_gap_flags jsonb NOT NULL CHECK (jsonb_typeof(evidence_gap_flags) = 'array'),
  live_strategy_id bigint NOT NULL,
  winner_id text NOT NULL,
  instrument_id text NOT NULL,
  session_semantics text NOT NULL,
  account_id text NOT NULL,
  source_versions jsonb NOT NULL CHECK (
    jsonb_typeof(source_versions) = 'object'
    AND source_versions ? 'executor_git_sha'
    AND source_versions ? 'module_blob_shas'
  ),
  bundle jsonb NOT NULL CHECK (
    jsonb_typeof(bundle) = 'object'
    AND bundle ?& ARRAY[
      'schema_version', 'audit_date', 'audit_run_ids', 'archetype_key',
      'execution_fingerprint', 'fingerprint_schema_version', 'category',
      'confidence', 'evidence_gap_flags', 'identity', 'counterfactual',
      'live_timeline', 'referenced_rows', 'source_versions', 'history',
      'expected_vs_observed'
    ]
  ),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_execution_fidelity_evidence_fingerprint
  ON execution_fidelity_evidence_bundles(execution_fingerprint, category, audit_date DESC, id DESC);

CREATE OR REPLACE FUNCTION execution_fidelity_evidence_bundle_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'execution fidelity evidence bundles are immutable';
END
$fn$;

DROP TRIGGER IF EXISTS trg_execution_fidelity_evidence_bundle_immutable
  ON execution_fidelity_evidence_bundles;
CREATE TRIGGER trg_execution_fidelity_evidence_bundle_immutable
  BEFORE UPDATE OR DELETE ON execution_fidelity_evidence_bundles
  FOR EACH ROW EXECUTE FUNCTION execution_fidelity_evidence_bundle_immutable();

REVOKE ALL ON TABLE execution_fidelity_evidence_bundles FROM PUBLIC;
REVOKE ALL ON SEQUENCE execution_fidelity_evidence_bundles_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION execution_fidelity_evidence_bundle_immutable() FROM PUBLIC;

-- The audit runtime needs append-only custody, never UPDATE/DELETE/TRUNCATE.
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.execution_fidelity_evidence_bundles TO ralph';
    EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.execution_fidelity_evidence_bundles_id_seq TO ralph';
  END IF;
END
$grant$;

-- Structural proof: presence and closed-set contracts are asserted after DDL.
DO $verify$
DECLARE missing_columns text[];
BEGIN
  SELECT array_agg(required.column_name ORDER BY required.column_name)
  INTO missing_columns
  FROM (VALUES
    ('bundle_hash'), ('audit_run_ids'), ('execution_fingerprint'),
    ('source_versions'), ('bundle')
  ) AS required(column_name)
  WHERE NOT EXISTS (
    SELECT 1 FROM information_schema.columns c
    WHERE c.table_schema = 'public'
      AND c.table_name = 'execution_fidelity_evidence_bundles'
      AND c.column_name = required.column_name
  );
  IF missing_columns IS NOT NULL THEN
    RAISE EXCEPTION '#1097 evidence bundle columns missing: %', missing_columns;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.execution_fidelity_evidence_bundles'::regclass
      AND pg_get_constraintdef(oid) LIKE '%F_BUG_EXTRA_TRADES%'
  ) THEN
    RAISE EXCEPTION '#1097 evidence category closed-set CHECK missing';
  END IF;
END
$verify$;

COMMIT;
