-- V4.1.9: Winner Score Tracking for Degradation Detection
--
-- Adds fresh/forward/recent score columns to winners table and creates
-- an append-only winner_score_history table for trajectory analysis.
--
-- Three scores:
--   fresh_score   — Computed on ALL available data (original + post-discovery)
--   forward_score — Computed on data from winner.created_at forward (pure OOS)
--   recent_score  — Computed on last 30 days only (regime sensitivity)
--
-- Diagnostic power:
--   apex_potential_score high, forward_score low  → overfit at discovery
--   apex_potential_score high, fresh_score low    → regime change
--   fresh_score high, recent_score low            → recent regime change
--   all high                                      → robust winner
--
-- Populated by scripts/refresh_winner_scores.py (weekly Monday 11:00 UTC)

BEGIN;

-- Add score columns to winners (never overwrite apex_potential_score)
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_score REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_score_at TIMESTAMP;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_data_end TIMESTAMP;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS forward_score REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS forward_score_at TIMESTAMP;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS recent_score REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS recent_score_at TIMESTAMP;

-- Raw metrics captured at refresh time (useful for the dashboard + audit)
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_net_profit REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_total_trades INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_win_rate REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_profit_factor REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS fresh_max_drawdown REAL;

-- Append-only history table for trajectory analysis
CREATE TABLE IF NOT EXISTS winner_score_history (
    id SERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id) ON DELETE CASCADE,
    computed_at TIMESTAMP NOT NULL DEFAULT now(),

    -- Scores
    fresh_score REAL,
    forward_score REAL,
    recent_score REAL,

    -- Raw backtest metrics
    net_profit REAL,
    total_trades INTEGER,
    win_rate REAL,
    profit_factor REAL,
    max_drawdown REAL,
    avg_trade REAL,

    -- Data window used
    data_start TIMESTAMP,
    data_end TIMESTAMP,
    data_days INTEGER,

    -- What triggered this refresh
    trigger_type VARCHAR(20),  -- 'weekly', 'manual', 'post_backfill', 'pre_enable'

    -- Notes (optional)
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_winner_score_history_winner
    ON winner_score_history(winner_id, computed_at DESC);

CREATE INDEX IF NOT EXISTS idx_winner_score_history_computed_at
    ON winner_score_history(computed_at DESC);

-- Convenience view: latest score for each winner
CREATE OR REPLACE VIEW winner_latest_scores AS
SELECT DISTINCT ON (winner_id)
    winner_id,
    computed_at,
    fresh_score,
    forward_score,
    recent_score,
    net_profit,
    total_trades,
    win_rate,
    profit_factor,
    max_drawdown,
    data_end,
    trigger_type
FROM winner_score_history
ORDER BY winner_id, computed_at DESC;

COMMIT;
