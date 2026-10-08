-- Issue #2143 — durable per-strategy, per-trading-day daily-loss-limit latch.
--
-- The live executor's DLL gate was stateless: after a protective flatten booked
-- at a frozen NT price, realized P&L sat under the limit and the strategy
-- re-entered within seconds (2026-10-08, strategies 1315/1326). The executor now
-- latches new entries off for the trade date and records each latch here so an
-- executor restart (or a seat being unloaded and reloaded) keeps it.
--
-- Append-only by contract: the executor only ever runs
--   INSERT ... ON CONFLICT (strategy_id, trade_date) DO NOTHING
-- and reads `WHERE trade_date = <ET trade date>`. A new trade date is the clear
-- boundary — no row is ever updated or deleted by the service.
--
-- Additive and idempotent: re-running leaves the existing table and rows intact.
-- Apply as postgres (table owner); the ralph service role gets SELECT + INSERT.

\set ON_ERROR_STOP on

BEGIN;

DO $$
BEGIN
    IF to_regclass('live_strategies') IS NULL THEN
        RAISE EXCEPTION '#2143 refused — live_strategies is missing';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS live_daily_loss_latches (
    strategy_id INTEGER     NOT NULL,
    trade_date  DATE        NOT NULL,
    set_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    source      TEXT        NOT NULL,
    detail      JSONB,
    PRIMARY KEY (strategy_id, trade_date)
);

COMMENT ON TABLE live_daily_loss_latches IS
  '#2143: append-only DLL latch ledger. One row per (strategy_id, ET trade_date) '
  'blocks new entries for that strategy for that trade date. Exits are never gated.';
COMMENT ON COLUMN live_daily_loss_latches.source IS
  'What set the latch: protective_flatten | can_trade | dispatch:<mode> | startup_ledger.';

-- Hydration reads by trade_date across all strategies.
CREATE INDEX IF NOT EXISTS live_daily_loss_latches_trade_date_idx
    ON live_daily_loss_latches (trade_date);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT, INSERT ON live_daily_loss_latches TO ralph;
    END IF;
END $$;

COMMIT;
