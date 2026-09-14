-- #1899 — immutable economic model epochs and winner re-evaluation evidence.
--
-- This migration is deliberately additive.  A model epoch is the exact
-- objective/provenance fence used by a population of evaluations; an
-- evaluation is one immutable result for one winner and one product/stage /
-- horizon identity.  Producers may safely retry an INSERT, but may never
-- replace evidence that has already been published.

\set ON_ERROR_STOP on

BEGIN;

SET LOCAL search_path = public;

CREATE TABLE IF NOT EXISTS public.economic_model_epochs (
    id                       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    epoch_key                TEXT NOT NULL UNIQUE,
    model_version            TEXT NOT NULL,
    cost_model_version       TEXT NOT NULL,
    fill_model_version       TEXT NOT NULL,
    rule_version             TEXT NOT NULL,
    source_revision          TEXT NOT NULL,
    source_snapshot_id       TEXT NOT NULL,
    source_snapshot_hash     TEXT NOT NULL,
    data_as_of               TIMESTAMPTZ NOT NULL,
    effective_at             TIMESTAMPTZ NOT NULL,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    metadata                 JSONB NOT NULL DEFAULT '{}'::JSONB,
    CONSTRAINT economic_model_epochs_key_present CHECK (BTRIM(epoch_key) <> ''),
    CONSTRAINT economic_model_epochs_versions_present CHECK (
        BTRIM(model_version) <> '' AND BTRIM(cost_model_version) <> ''
        AND BTRIM(fill_model_version) <> '' AND BTRIM(rule_version) <> ''
    ),
    CONSTRAINT economic_model_epochs_source_present CHECK (
        BTRIM(source_revision) <> '' AND BTRIM(source_snapshot_id) <> ''
        AND BTRIM(source_snapshot_hash) <> ''
    )
);

CREATE TABLE IF NOT EXISTS public.winner_economic_evaluations (
    id                       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    evaluation_key           TEXT NOT NULL UNIQUE,
    winner_id                UUID NOT NULL REFERENCES public.winners(id),
    epoch_id                 BIGINT NOT NULL REFERENCES public.economic_model_epochs(id),
    firm                     TEXT NOT NULL,
    product                  TEXT NOT NULL,
    plan                     TEXT NOT NULL,
    stage                    TEXT NOT NULL,
    account_size             INTEGER NOT NULL,
    horizon_days             INTEGER NOT NULL,
    currency                 TEXT NOT NULL,

    -- Repeat the exact identities on the published row.  This makes a row
    -- self-describing even when an epoch is inspected outside its parent.
    model_version            TEXT NOT NULL,
    cost_model_version       TEXT NOT NULL,
    fill_model_version       TEXT NOT NULL,
    rule_version             TEXT NOT NULL,

    source_snapshot_id       TEXT NOT NULL,
    source_snapshot_hash     TEXT NOT NULL,
    source_revision          TEXT NOT NULL,
    data_start_at            TIMESTAMPTZ,
    data_end_at              TIMESTAMPTZ,
    data_as_of               TIMESTAMPTZ NOT NULL,
    evaluated_at              TIMESTAMPTZ NOT NULL,
    available_at              TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Cash is kept in the declared currency.  Fees remain decomposed so a
    -- consumer cannot accidentally subtract them twice from net cash.
    gross_cash_received      NUMERIC(20, 6),
    trader_cash_received     NUMERIC(20, 6),
    account_withdrawal_debits NUMERIC(20, 6),
    evaluation_fees          NUMERIC(20, 6),
    activation_fees          NUMERIC(20, 6),
    renewal_fees             NUMERIC(20, 6),
    payout_fees              NUMERIC(20, 6),
    transaction_fees         NUMERIC(20, 6),
    total_fees               NUMERIC(20, 6),
    net_received_cash        NUMERIC(20, 6),
    expected_purchase_outlay NUMERIC(20, 6),

    uncertainty_method       TEXT,
    effective_sample_size    NUMERIC(20, 6),
    sample_count             INTEGER,
    censored_count           INTEGER,
    net_cash_stddev          NUMERIC(20, 6),
    net_cash_p05             NUMERIC(20, 6),
    net_cash_p50             NUMERIC(20, 6),
    net_cash_p95             NUMERIC(20, 6),

    integrity_status         TEXT NOT NULL,
    integrity_reasons        JSONB NOT NULL DEFAULT '[]'::JSONB,
    source_completeness      NUMERIC(6, 5),
    lifecycle_result         JSONB NOT NULL DEFAULT '{}'::JSONB,
    lifecycle_starts         JSONB NOT NULL DEFAULT '[]'::JSONB,
    provenance               JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT winner_economic_evaluations_key_present CHECK (BTRIM(evaluation_key) <> ''),
    CONSTRAINT winner_economic_evaluations_identity_present CHECK (
        BTRIM(firm) <> '' AND BTRIM(product) <> '' AND BTRIM(plan) <> ''
        AND BTRIM(stage) <> '' AND BTRIM(currency) <> ''
    ),
    CONSTRAINT winner_economic_evaluations_horizon_positive CHECK (horizon_days > 0),
    CONSTRAINT winner_economic_evaluations_account_positive CHECK (account_size > 0),
    CONSTRAINT winner_economic_evaluations_versions_present CHECK (
        BTRIM(model_version) <> '' AND BTRIM(cost_model_version) <> ''
        AND BTRIM(fill_model_version) <> '' AND BTRIM(rule_version) <> ''
    ),
    CONSTRAINT winner_economic_evaluations_source_present CHECK (
        BTRIM(source_revision) <> '' AND BTRIM(source_snapshot_id) <> ''
        AND BTRIM(source_snapshot_hash) <> ''
    ),
    CONSTRAINT winner_economic_evaluations_time_order CHECK (
        (data_end_at IS NULL OR data_start_at IS NULL OR data_end_at >= data_start_at)
        AND evaluated_at >= data_as_of
    ),
    CONSTRAINT winner_economic_evaluations_nonnegative_counts CHECK (
        (sample_count IS NULL OR sample_count >= 0)
        AND (censored_count IS NULL OR censored_count >= 0)
    ),
    CONSTRAINT winner_economic_evaluations_nonnegative_fees CHECK (
        (evaluation_fees IS NULL OR evaluation_fees >= 0)
        AND (activation_fees IS NULL OR activation_fees >= 0)
        AND (renewal_fees IS NULL OR renewal_fees >= 0)
        AND (payout_fees IS NULL OR payout_fees >= 0)
        AND (transaction_fees IS NULL OR transaction_fees >= 0)
        AND (total_fees IS NULL OR total_fees >= 0)
        AND (expected_purchase_outlay IS NULL OR expected_purchase_outlay >= 0)
    ),
    CONSTRAINT winner_economic_evaluations_stage_known CHECK (
        stage IN ('new_eval_attempt', 'fresh_pa_conditional', 'continuation')
    ),
    CONSTRAINT winner_economic_evaluations_effective_sample CHECK (
        effective_sample_size IS NULL OR (
            effective_sample_size >= 0
            AND (sample_count IS NULL OR effective_sample_size <= sample_count)
        )
    ),
    CONSTRAINT winner_economic_evaluations_completeness_range CHECK (
        source_completeness IS NULL OR (source_completeness >= 0 AND source_completeness <= 1)
    ),
    CONSTRAINT winner_economic_evaluations_integrity_known CHECK (
        integrity_status IN ('valid', 'partial', 'unavailable', 'deferred', 'invalid')
    ),
    CONSTRAINT winner_economic_evaluations_json_shapes CHECK (
        jsonb_typeof(integrity_reasons) = 'array'
        AND jsonb_typeof(lifecycle_result) = 'object'
        AND jsonb_typeof(lifecycle_starts) = 'array'
        AND jsonb_typeof(provenance) = 'object'
    ),
    CONSTRAINT winner_economic_evaluations_identity UNIQUE (
        winner_id, epoch_id, firm, product, plan, stage, account_size,
        horizon_days, currency
    )
);

CREATE INDEX IF NOT EXISTS idx_economic_model_epochs_effective
    ON public.economic_model_epochs (effective_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_winner_economic_evaluations_winner
    ON public.winner_economic_evaluations (winner_id, evaluated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_winner_economic_evaluations_selection
    ON public.winner_economic_evaluations
        (firm, product, plan, stage, horizon_days, currency, net_received_cash DESC);

COMMENT ON TABLE public.economic_model_epochs IS
    '#1899 immutable exact economic objective/provenance fence for strategy inventory re-evaluation.';
COMMENT ON TABLE public.winner_economic_evaluations IS
    '#1899 immutable, idempotently published winner economics; never update or delete an evidence row.';

-- The score cache predates this migration on production, but the version
-- column is part of the guard contract and must exist before the trigger is
-- installed on a fresh or partially upgraded database.
ALTER TABLE public.winner_firm_scores
    ADD COLUMN IF NOT EXISTS score_version SMALLINT NOT NULL DEFAULT 1;

-- Capture the exact mutable cache state before any v9 producer can replace it.
-- IF NOT EXISTS makes this a one-time rollback anchor across migration retries.
DO $$
BEGIN
    IF to_regclass('public.winner_firm_scores_pre_1899') IS NULL
       AND EXISTS (
           SELECT 1 FROM public.winner_firm_scores WHERE score_version >= 9
       ) THEN
        RAISE EXCEPTION
            'refusing to create pre-1899 rollback snapshot after version-9 publication';
    END IF;
END;
$$;
CREATE TABLE IF NOT EXISTS public.winner_firm_scores_pre_1899
AS SELECT * FROM public.winner_firm_scores;
COMMENT ON TABLE public.winner_firm_scores_pre_1899 IS
    '#1899 immutable pre-cutover rollback snapshot; retain while corrected economics are active.';

CREATE OR REPLACE FUNCTION public.reject_economic_epoch_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not permitted', TG_TABLE_NAME, TG_OP
        USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS trg_economic_model_epochs_append_only
    ON public.economic_model_epochs;
CREATE TRIGGER trg_economic_model_epochs_append_only
    BEFORE UPDATE OR DELETE ON public.economic_model_epochs
    FOR EACH ROW EXECUTE FUNCTION public.reject_economic_epoch_mutation();
DROP TRIGGER IF EXISTS trg_economic_model_epochs_append_only_truncate
    ON public.economic_model_epochs;
CREATE TRIGGER trg_economic_model_epochs_append_only_truncate
    BEFORE TRUNCATE ON public.economic_model_epochs
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_economic_epoch_mutation();

DROP TRIGGER IF EXISTS trg_winner_economic_evaluations_append_only
    ON public.winner_economic_evaluations;
CREATE TRIGGER trg_winner_economic_evaluations_append_only
    BEFORE UPDATE OR DELETE ON public.winner_economic_evaluations
    FOR EACH ROW EXECUTE FUNCTION public.reject_economic_epoch_mutation();
DROP TRIGGER IF EXISTS trg_winner_economic_evaluations_append_only_truncate
    ON public.winner_economic_evaluations;
CREATE TRIGGER trg_winner_economic_evaluations_append_only_truncate
    BEFORE TRUNCATE ON public.winner_economic_evaluations
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_economic_epoch_mutation();

DROP TRIGGER IF EXISTS trg_winner_firm_scores_pre_1899_append_only
    ON public.winner_firm_scores_pre_1899;
CREATE TRIGGER trg_winner_firm_scores_pre_1899_append_only
    BEFORE UPDATE OR DELETE ON public.winner_firm_scores_pre_1899
    FOR EACH ROW EXECUTE FUNCTION public.reject_economic_epoch_mutation();
DROP TRIGGER IF EXISTS trg_winner_firm_scores_pre_1899_append_only_truncate
    ON public.winner_firm_scores_pre_1899;
CREATE TRIGGER trg_winner_firm_scores_pre_1899_append_only_truncate
    BEFORE TRUNCATE ON public.winner_firm_scores_pre_1899
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_economic_epoch_mutation();

CREATE OR REPLACE FUNCTION public.validate_winner_economic_evaluation_epoch()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    epoch public.economic_model_epochs%ROWTYPE;
BEGIN
    SELECT * INTO epoch
      FROM public.economic_model_epochs
     WHERE id = NEW.epoch_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'winner_economic_evaluations references missing epoch %', NEW.epoch_id;
    END IF;
    IF NEW.model_version IS DISTINCT FROM epoch.model_version
       OR NEW.cost_model_version IS DISTINCT FROM epoch.cost_model_version
       OR NEW.fill_model_version IS DISTINCT FROM epoch.fill_model_version
       OR NEW.rule_version IS DISTINCT FROM epoch.rule_version
       OR NEW.source_revision IS DISTINCT FROM epoch.source_revision
       OR NEW.source_snapshot_id IS DISTINCT FROM epoch.source_snapshot_id
       OR NEW.source_snapshot_hash IS DISTINCT FROM epoch.source_snapshot_hash THEN
        RAISE EXCEPTION 'winner_economic_evaluations identity does not match economic_model_epochs %', NEW.epoch_id
            USING ERRCODE = '22000';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_winner_economic_evaluations_epoch_identity
    ON public.winner_economic_evaluations;
CREATE TRIGGER trg_winner_economic_evaluations_epoch_identity
    BEFORE INSERT ON public.winner_economic_evaluations
    FOR EACH ROW EXECUTE FUNCTION public.validate_winner_economic_evaluation_epoch();

-- Existing firm-score rows are a mutable current-state cache, but a delayed
-- worker must never overwrite a newer score with an older score_version.
CREATE OR REPLACE FUNCTION public.prevent_winner_firm_scores_score_version_regression()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    current_version SMALLINT;
BEGIN
    IF NEW.score_version IS NULL THEN
        RAISE EXCEPTION 'winner_firm_scores.score_version must not be NULL';
    END IF;

    IF TG_OP = 'UPDATE' AND NEW.score_version < OLD.score_version THEN
        RAISE EXCEPTION 'winner_firm_scores score_version regression for winner %, firm %, account_size %: % -> %',
            NEW.winner_id, NEW.firm, NEW.account_size, OLD.score_version, NEW.score_version
            USING ERRCODE = '22000';
    END IF;

    IF TG_OP = 'INSERT' THEN
        SELECT score_version INTO current_version
          FROM public.winner_firm_scores
         WHERE winner_id = NEW.winner_id
           AND firm = NEW.firm
           AND account_size = NEW.account_size
         LIMIT 1;
        IF current_version IS NOT NULL AND NEW.score_version < current_version THEN
            RAISE EXCEPTION 'winner_firm_scores score_version regression for winner %, firm %, account_size %: existing %, new %',
                NEW.winner_id, NEW.firm, NEW.account_size, current_version, NEW.score_version
                USING ERRCODE = '22000';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_winner_firm_scores_score_version_regression
    ON public.winner_firm_scores;
CREATE TRIGGER trg_winner_firm_scores_score_version_regression
    BEFORE INSERT OR UPDATE ON public.winner_firm_scores
    FOR EACH ROW
    EXECUTE FUNCTION public.prevent_winner_firm_scores_score_version_regression();

DO $$
DECLARE
    required_columns CONSTANT TEXT[] := ARRAY[
        'epoch_key', 'model_version', 'cost_model_version', 'fill_model_version',
        'rule_version', 'source_snapshot_hash', 'data_as_of'
    ];
    required_eval_columns CONSTANT TEXT[] := ARRAY[
        'winner_id', 'epoch_id', 'product', 'plan', 'stage', 'horizon_days',
        'currency', 'net_received_cash', 'total_fees', 'integrity_status',
        'account_withdrawal_debits', 'lifecycle_result', 'provenance'
    ];
    required_column TEXT;
BEGIN
    IF to_regclass('public.economic_model_epochs') IS NULL
       OR to_regclass('public.winner_economic_evaluations') IS NULL THEN
        RAISE EXCEPTION '#1899 verification failed: economic tables are missing';
    END IF;
    FOREACH required_column IN ARRAY required_columns LOOP
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns c
             WHERE c.table_schema = 'public' AND c.table_name = 'economic_model_epochs'
               AND c.column_name = required_column
        ) THEN
            RAISE EXCEPTION '#1899 verification failed: economic_model_epochs.% is missing', required_column;
        END IF;
    END LOOP;
    FOREACH required_column IN ARRAY required_eval_columns LOOP
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns c
             WHERE c.table_schema = 'public' AND c.table_name = 'winner_economic_evaluations'
               AND c.column_name = required_column
        ) THEN
            RAISE EXCEPTION '#1899 verification failed: winner_economic_evaluations.% is missing', required_column;
        END IF;
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = 'public.winner_firm_scores'::regclass
           AND tgname = 'trg_winner_firm_scores_score_version_regression'
           AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION '#1899 verification failed: score-version regression trigger is missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = 'public.winner_economic_evaluations'::regclass
           AND tgname = 'trg_winner_economic_evaluations_epoch_identity'
           AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION '#1899 verification failed: epoch identity trigger is missing';
    END IF;
END;
$$;

COMMIT;
