BEGIN;

-- #1936: immutable, append-only evidence for every edge score attempt.  No
-- historical rows are manufactured; legacy winners simply have no receipt.
DO $$ BEGIN
    CREATE TYPE edge_verdict_reason AS ENUM (
        'defer_discovery_boundary_missing', 'defer_backtest_error', 'defer_split_error', 'defer_ci_error', 'defer_regime_error',
        'defer_bad_trade_mark', 'defer_oos_metrics_missing', 'defer_oos_metric_nonfinite',
        'defer_insufficient_oos_trades', 'defer_insample_expectancy_missing',
        'defer_regime_anomalous', 'defer_appeal_not_ripe', 'reject_ci_includes_zero',
        'reject_nonpositive_insample_expectancy', 'reject_expectancy_below_floor',
        'reject_appeal', 'pass_edge_generalizes', 'pass_appeal_overturned',
        'rescore_deferred', 'unknown'
    );
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE edge_verdict_attempt_kind AS ENUM ('validation', 'appeal', 'rescore');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE OR REPLACE FUNCTION edge_failed_conditions_distinct(values_array text[])
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT cardinality(values_array) = count(DISTINCT value)
    FROM unnest(values_array) AS value
$$;

CREATE TABLE IF NOT EXISTS edge_verdict_receipts (
    id BIGSERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    attempt_kind edge_verdict_attempt_kind NOT NULL,
    verdict_status TEXT NOT NULL CHECK (verdict_status IN ('discovered', 'edge_validated', 'edge_rejected', 'edge_rejected_final')),
    decisive_reason edge_verdict_reason NOT NULL,
    failed_conditions TEXT[] NOT NULL DEFAULT '{}',
    human_reason TEXT,
    gate_version TEXT NOT NULL,
    fill_model TEXT NOT NULL,
    scoring_fingerprint CHAR(64) NOT NULL CHECK (scoring_fingerprint ~ '^[0-9a-f]{64}$'),
    gate_config JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(gate_config) = 'object'),
    data_context JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(data_context) = 'object'),
    insample_expectancy DOUBLE PRECISION,
    oos_expectancy DOUBLE PRECISION,
    oos_ci_low DOUBLE PRECISION,
    oos_trade_count INTEGER,
    is_error_defer BOOLEAN NOT NULL DEFAULT false,
    prior_verdict TEXT,
    rescore_batch TEXT,
    appeal_consumed BOOLEAN NOT NULL DEFAULT false,
    CONSTRAINT edge_verdict_receipts_failed_conditions_closed_set CHECK (
      failed_conditions <@ ARRAY[
        'oos_expectancy_missing', 'oos_ci_low_missing', 'oos_trade_count_missing',
        'oos_metric_nonfinite', 'oos_expectancy_nonpositive', 'insufficient_oos_trades', 'ci_includes_zero',
        'insample_expectancy_missing', 'insample_expectancy_nonpositive',
        'expectancy_below_floor', 'regime_anomalous', 'appeal_not_ripe'
      ]::text[]
    ),
    CONSTRAINT edge_verdict_receipts_conditions_distinct CHECK (edge_failed_conditions_distinct(failed_conditions)),
    CONSTRAINT edge_verdict_receipts_trade_count_nonnegative CHECK (oos_trade_count IS NULL OR oos_trade_count >= 0)
);

CREATE INDEX IF NOT EXISTS idx_edge_verdict_receipts_winner_attempt
    ON edge_verdict_receipts (winner_id, attempted_at DESC);

CREATE OR REPLACE FUNCTION prevent_edge_verdict_receipt_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'edge_verdict_receipts is append-only';
END $$;

DROP TRIGGER IF EXISTS edge_verdict_receipts_immutable ON edge_verdict_receipts;
CREATE TRIGGER edge_verdict_receipts_immutable
    BEFORE UPDATE OR DELETE ON edge_verdict_receipts
    FOR EACH ROW EXECUTE FUNCTION prevent_edge_verdict_receipt_mutation();

-- Production runtime cannot CREATE in public. Apply as the migration owner;
-- runtime needs only append/read rights, including after restrictive defaults.
GRANT SELECT, INSERT ON edge_verdict_receipts TO ralph;
GRANT USAGE, SELECT ON SEQUENCE edge_verdict_receipts_id_seq TO ralph;
REVOKE UPDATE, DELETE, TRUNCATE ON edge_verdict_receipts FROM ralph;

DROP TRIGGER IF EXISTS edge_verdict_receipts_no_truncate ON edge_verdict_receipts;
CREATE TRIGGER edge_verdict_receipts_no_truncate
    BEFORE TRUNCATE ON edge_verdict_receipts
    FOR EACH STATEMENT EXECUTE FUNCTION prevent_edge_verdict_receipt_mutation();

COMMENT ON TABLE edge_verdict_receipts IS
    'Issue #1936: one structured receipt per edge score attempt; absent legacy receipts mean unknown, never inferred.';

COMMIT;
