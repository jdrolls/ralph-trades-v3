-- ============================================================================
-- v5.2.6_blowout_events.sql
-- Issue #624 — Durable append-only blowout_events table
-- (producer for the FindStrategy recent-blowout filter, dora-cc#211)
--
-- WHY: the dora-cc FindStrategy `queryRecentBlowouts` filter today reconstructs
-- the blow signal from MUTABLE live state:
--   - live_strategies.total_pnl <= -max_drawdown   (dated by updated_at), and
--   - prop_farm_accounts.status='blown'            (dated by blown_date).
-- Two structural blind spots (Forge MEDIUM on dora-cc#108, PR #208):
--   1. Re-pointed-row erasure — the "replace blown account" flow overwrites
--      live_strategies.winner_id; the instant it does, the blow signal for the
--      OLD winner disappears and the filter can no longer see that winner cliffed.
--   2. NULL-limit bench rows (#565 set bench max_drawdown to NULL) → the
--      `total_pnl <= -max_drawdown` arm evaluates to NULL → bench cliffs become
--      undetectable, re-opening the Quantum-Phoenix re-recommend hazard.
--
-- A durable, append-only event table makes the cliff signal IMMUTABLE (survives
-- the re-point overwrite AND an account purge) and LIMIT-INDEPENDENT (a NULL
-- max_drawdown no longer matters — the breach is recorded as a row, not derived
-- from a mutable column comparison).
--
-- SCHEMA CHOICE (mirrors v5.2.5_eval_manual_overrides.sql style):
--   - Append-only. Never UPDATE'd, never DELETE'd outside operator maintenance.
--   - winner_id and firm are DENORMALIZED (plain columns, NOT FK references) so
--     they survive both the re-point overwrite of live_strategies.winner_id and a
--     prop_farm_accounts purge. A FK would defeat the immutability guarantee this
--     table exists to provide — the whole point is that the row outlives the
--     mutable rows it was sourced from.
--   - max_drawdown_threshold is NULLABLE: a real seat with a NULL/0 max_drawdown
--     (the #565 disarmed case) can still cliff via the real-account drawdown path,
--     and we record the event even when no numeric threshold backed it.
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS blowout_events (
    id                       SERIAL       PRIMARY KEY,
    strategy_id              INTEGER      NOT NULL,           -- live_strategies.id at cliff time
    winner_id                UUID         NOT NULL,           -- the winner that cliffed (immutable; denormalized)
    sim_account_id           INTEGER,                         -- sim_accounts.id (nullable)
    firm                     VARCHAR(50),                     -- prop_farm_accounts.firm at cliff time (nullable; bench seats have none)
    reason                   TEXT         NOT NULL,           -- 'max_drawdown_hit_disabling' | 'max_drawdown_hit_disabling_real'
    cliff_pnl                NUMERIC,                         -- NEGATIVE drawdown at breach: breaker_value (real) / effective_total (in-memory)
    max_drawdown_threshold   NUMERIC,                         -- POSITIVE max_drawdown limit; breach is cliff_pnl <= -threshold (nullable)
    occurred_at              TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_blowout_events_winner
    ON blowout_events(winner_id);
CREATE INDEX IF NOT EXISTS idx_blowout_events_firm_time
    ON blowout_events(firm, occurred_at DESC);

COMMENT ON TABLE  blowout_events IS
  'Append-only durable cliff/blowout event log (issue #624). Producer: engine executor max_drawdown circuit breaker. Consumer: FindStrategy recent-blowout filter (dora-cc#211). Never UPDATE/DELETE.';
COMMENT ON COLUMN blowout_events.strategy_id IS
  'live_strategies.id at cliff time (mutable; winner_id below is the immutable key).';
COMMENT ON COLUMN blowout_events.winner_id IS
  'The winner UUID that cliffed. Denormalized (NOT FK) so it survives the live_strategies.winner_id re-point overwrite and a winners-row change.';
COMMENT ON COLUMN blowout_events.firm IS
  'prop_farm_accounts.firm (real_firm) at cliff time; NULL for pure bench/sim seats. Denormalized so it survives an account purge.';
COMMENT ON COLUMN blowout_events.reason IS
  'Which breaker path tripped: max_drawdown_hit_disabling (in-memory effective_total) | max_drawdown_hit_disabling_real (real-account drawdown).';
COMMENT ON COLUMN blowout_events.cliff_pnl IS
  'NEGATIVE drawdown value at breach: real-account drawdown (real path) or effective_total = total_pnl + historical_pnl (in-memory path).';
COMMENT ON COLUMN blowout_events.max_drawdown_threshold IS
  'POSITIVE max_drawdown limit that was breached (breach condition: cliff_pnl <= -max_drawdown_threshold); NULL when a real seat cliffed with a disarmed (NULL/0) max_drawdown.';

-- ===== Post-apply structural self-verify =====================================
-- RAISEs (does not silently pass) if the table or either named index is missing.
-- Structural only (catalog probes) — NO row-write probe inside the migration:
-- a real INSERT here could abort the prod apply on an unrelated constraint /
-- trigger side-effect. Behavioural assertions live in the pytest harness.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'blowout_events'
    ) THEN
        RAISE EXCEPTION 'v5.2.6 verify FAILED: table blowout_events missing after apply';
    END IF;

    IF (
        SELECT COUNT(*) FROM pg_indexes
        WHERE tablename = 'blowout_events'
          AND indexname IN ('idx_blowout_events_winner', 'idx_blowout_events_firm_time')
    ) <> 2 THEN
        RAISE EXCEPTION 'v5.2.6 verify FAILED: expected both named indexes on blowout_events';
    END IF;

    IF (
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_name = 'blowout_events'
    ) <> 9 THEN
        RAISE EXCEPTION 'v5.2.6 verify FAILED: blowout_events column count != 9';
    END IF;

    RAISE NOTICE 'v5.2.6 verify OK: blowout_events table + 2 indexes + 9 columns present';
END $$;

COMMIT;

-- ===== Manual verification probe (after apply) ==============================
--   \dt blowout_events
--   \d  blowout_events                 -- 9 columns, pkey + 2 named indexes
--   SELECT * FROM blowout_events ORDER BY occurred_at DESC LIMIT 5;
