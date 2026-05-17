-- ============================================================================
-- v5.2.1_session_events.sql
-- session_events — per-market-open writer for true session-eligibility
-- Source spec: GitHub issue #262 (FU-2026-05-20-SESSION-EVENTS-TABLE)
-- ============================================================================
--
-- Why this table exists
-- ---------------------
-- scripts/refresh_bench.ts observeSim previously approximated
-- sim_eligible_session_count as `COUNT(DISTINCT DATE(nt_executions.nt_time))`
-- for the master sim_account. That count is a proxy for "how many sessions
-- were the bench strategy eligible to trade", not a measurement of it — it
-- is non-zero only when the strategy actually executed at least one fill
-- that day, which means quiet-but-eligible sessions are silently dropped
-- from the denominator of PRD §8.5's eligibility ratio
-- (sim_eligible_session_count / sim_session_count ≥ 0.70 graduation gate).
--
-- The fix is a per-market-open writer that inserts one row per enabled
-- live_strategy when the executor crosses the day boundary (daily reset).
-- Engine writes regardless of whether the strategy fires a signal; the
-- count of session_events rows therefore is the true eligibility measure.
--
-- Coordinates with: PRD §8.1, §8.2, §8.5. scripts/refresh_bench.ts
-- observeSim queries this table directly with a fallback to the legacy
-- nt_executions distinct-dates approximation when no rows exist for the
-- window (older bench rows enrolled before the writer shipped).
--
-- Anti-criteria
-- -------------
--   * Does NOT touch executor signal-emission or trade-execution code paths
--     (writer is wired into the daily-reset block ONLY).
--   * Does NOT change the schema of forward_test_bench (observeSim still
--     populates sim_eligible_session_count; only the source query changes).
-- ============================================================================

BEGIN;

CREATE TABLE session_events (
    id                          SERIAL       PRIMARY KEY,
    session_date                DATE         NOT NULL,
    live_strategy_id            INTEGER      NOT NULL REFERENCES live_strategies(id) ON DELETE CASCADE,
    sim_account_id              INTEGER      NOT NULL REFERENCES sim_accounts(id)    ON DELETE RESTRICT,
    eligibility_window_start    TIMESTAMPTZ  NOT NULL,
    eligibility_window_end      TIMESTAMPTZ  NOT NULL,
    fired_at                    TIMESTAMPTZ  NOT NULL DEFAULT now(),

    -- One row per (session_date, live_strategy_id). Writer uses
    -- ON CONFLICT DO NOTHING so a same-day re-invocation (post-restart) is
    -- idempotent.
    CONSTRAINT session_events_unique_per_day_strategy
        UNIQUE (session_date, live_strategy_id),

    -- Sanity: end must be after start (windows that cross midnight are
    -- stored as two TIMESTAMPTZ values where end > start in UTC because
    -- the date components carry forward — the SessionConfig in Python is
    -- responsible for resolving overnight windows to end + 1 day before
    -- inserting).
    CONSTRAINT session_events_window_ordered
        CHECK (eligibility_window_end > eligibility_window_start)
);

-- Lookup pattern from observeSim: by sim_account_id within a date window.
-- live_strategy_id index covers the cascade-delete path on live_strategies.
CREATE INDEX idx_session_events_sim_date    ON session_events(sim_account_id, session_date);
CREATE INDEX idx_session_events_strategy    ON session_events(live_strategy_id, session_date DESC);

COMMIT;

-- ===== Verification probe (run AFTER apply) =================================
--   SELECT
--       (SELECT COUNT(*) FROM information_schema.tables
--          WHERE table_name = 'session_events')                    AS table_exists,    -- expect 1
--       (SELECT COUNT(*) FROM information_schema.columns
--          WHERE table_name = 'session_events'
--            AND column_name IN ('session_date','live_strategy_id','sim_account_id',
--                                'eligibility_window_start','eligibility_window_end','fired_at'))
--                                                                  AS required_cols,   -- expect 6
--       (SELECT COUNT(*) FROM pg_indexes
--          WHERE tablename = 'session_events')                     AS index_count;     -- expect ≥3 (PK + 2 named)
--
-- After first market-open run on dora, expect ≥1 row in session_events with
-- a session_date equal to today's ET date and fired_at within seconds of
-- the daily-reset boundary.
