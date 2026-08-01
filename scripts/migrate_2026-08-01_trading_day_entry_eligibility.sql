-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-01_trading_day_entry_eligibility.sql — #1390
--
-- Persist the conservative eligibility decision for the trading-day entry model,
-- plus the model provenance needed to prevent a mixed evidence baseline.
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Per-(instrument, strategy) decision ledger.  Metrics are retained with
--    the policy constant and source label so each admission remains auditable.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trading_day_entry_eligibility (
    instrument                       TEXT NOT NULL,
    strategy                         TEXT NOT NULL,
    verdict                          TEXT NOT NULL,
    cell_count                       INTEGER NOT NULL,
    live_seat_count                  INTEGER NOT NULL,
    bench_count                      INTEGER NOT NULL,
    worst_dd_increase_usd            NUMERIC,
    worst_headroom_consumed_pct      NUMERIC,
    worst_net_profit_delta_pct       NUMERIC,
    min_cushion_usd                  NUMERIC,
    headroom_budget_pct              NUMERIC NOT NULL,
    globex_reachable_seats           INTEGER NOT NULL,
    panel_source                     TEXT NOT NULL,
    evaluated_at                     TIMESTAMP NOT NULL DEFAULT now(),
    evidence                         JSONB,
    PRIMARY KEY (instrument, strategy),
    CONSTRAINT trading_day_entry_eligibility_verdict_check CHECK (
        verdict IN (
            'admitted', 'rejected_dd_headroom', 'rejected_profit_regression',
            'rejected_no_cushion', 'no_effect'
        )
    )
);

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Entry-model provenance.  Defaults truthfully describe all pre-#1390
--    data: RALPH_TRADING_DAY_ENTRIES has never been enabled.
-- ─────────────────────────────────────────────────────────────────────────
-- Add nullable first: the CLOSED-SET CHECKs below must exist before this
-- migration writes the new model literal into pre-existing rows.
ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS session_entry_model TEXT,
    ADD COLUMN IF NOT EXISTS evidence_entry_model TEXT;

ALTER TABLE winners
    ADD COLUMN IF NOT EXISTS metrics_entry_model TEXT;

ALTER TABLE live_strategies
    DROP CONSTRAINT IF EXISTS live_strategies_session_entry_model_check;
ALTER TABLE live_strategies
    ADD CONSTRAINT live_strategies_session_entry_model_check
    CHECK (session_entry_model IN ('calendar_day', 'trading_day'));

ALTER TABLE live_strategies
    DROP CONSTRAINT IF EXISTS live_strategies_evidence_entry_model_check;
ALTER TABLE live_strategies
    ADD CONSTRAINT live_strategies_evidence_entry_model_check
    CHECK (evidence_entry_model IS NULL OR evidence_entry_model IN ('calendar_day', 'trading_day'));

ALTER TABLE winners
    DROP CONSTRAINT IF EXISTS winners_metrics_entry_model_check;
ALTER TABLE winners
    ADD CONSTRAINT winners_metrics_entry_model_check
    CHECK (metrics_entry_model IN ('calendar_day', 'trading_day'));

-- The literal is now admitted by its closed-set CHECK before it is written.
ALTER TABLE live_strategies
    ALTER COLUMN session_entry_model SET DEFAULT 'calendar_day';
ALTER TABLE winners
    ALTER COLUMN metrics_entry_model SET DEFAULT 'calendar_day';

-- A re-run does not overwrite a later trading_day row. NULL values can arise
-- only from a partial prior apply and are backfilled to the known historic model.
UPDATE live_strategies
   SET session_entry_model = 'calendar_day'
 WHERE session_entry_model IS NULL;

UPDATE winners
   SET metrics_entry_model = 'calendar_day'
 WHERE metrics_entry_model IS NULL;

-- Existing verified evidence was necessarily computed under calendar_day;
-- unverified rows deliberately remain NULL because no evidence exists to name.
UPDATE live_strategies
   SET evidence_entry_model = 'calendar_day'
 WHERE execution_verified_at IS NOT NULL
   AND evidence_entry_model IS NULL;

ALTER TABLE live_strategies
    ALTER COLUMN session_entry_model SET NOT NULL;
ALTER TABLE winners
    ALTER COLUMN metrics_entry_model SET NOT NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Structural self-check.  No decision row is written by this migration.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_missing TEXT;
BEGIN
    IF to_regclass('trading_day_entry_eligibility') IS NULL
       OR to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL THEN
        RAISE EXCEPTION '#1390 migration FAILED — required eligibility/provenance table is missing';
    END IF;

    SELECT string_agg(required.column_name, ', ' ORDER BY required.column_name)
      INTO v_missing
      FROM (VALUES
          ('live_strategies', 'session_entry_model'),
          ('live_strategies', 'evidence_entry_model'),
          ('winners', 'metrics_entry_model')
      ) AS required(table_name, column_name)
     WHERE NOT EXISTS (
          SELECT 1 FROM information_schema.columns c
           WHERE c.table_schema = current_schema()
             AND c.table_name = required.table_name
             AND c.column_name = required.column_name
     );
    IF v_missing IS NOT NULL THEN
        RAISE EXCEPTION '#1390 migration FAILED — provenance columns missing: %', v_missing;
    END IF;

    RAISE NOTICE '#1390 migration OK — eligibility ledger and calendar_day provenance installed';
END $$;

COMMIT;
