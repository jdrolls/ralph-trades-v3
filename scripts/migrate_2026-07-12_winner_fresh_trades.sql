-- 2026-07-12 -- issue #1013: trailing 30-day FRESH backtest trades for live winners.
-- Producer: scripts/refresh_winner_scores.py (--live cohort only). Consumer: API #1014.
-- TIMESTAMP (naive) chosen to match sibling winner_score_history + winners.fresh_data_end.

BEGIN;

CREATE TABLE IF NOT EXISTS winner_fresh_trades (
    winner_id UUID PRIMARY KEY REFERENCES winners(id) ON DELETE CASCADE,
    computed_at TIMESTAMP NOT NULL DEFAULT now(),
    data_start TIMESTAMP,
    data_end TIMESTAMP,
    window_days INTEGER NOT NULL DEFAULT 30,
    trades JSONB NOT NULL DEFAULT '[]'::jsonb
);

COMMIT;
