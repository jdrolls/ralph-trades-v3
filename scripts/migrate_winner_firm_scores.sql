-- Multi-Firm Scoring System — V4.1.11
-- Stores per-firm eval/PA scores for winners scored against non-Apex firms
--
-- Usage:
--   PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_winner_firm_scores.sql

CREATE TABLE IF NOT EXISTS winner_firm_scores (
    id SERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    firm VARCHAR(50) NOT NULL,
    account_size INTEGER NOT NULL,
    eval_pass_rate FLOAT,
    eval_avg_days FLOAT,
    eval_score FLOAT,
    pa_survival_rate FLOAT,
    pa_avg_cycles FLOAT,
    pa_avg_extracted FLOAT,
    pa_score FLOAT,
    contract_compatible BOOLEAN DEFAULT true,
    session_calendar_id TEXT,
    session_calendar_version TEXT,
    simulation_contract_version TEXT,
    entry_window_version TEXT,
    early_closes_version TEXT,
    evaluation_expiry_version TEXT,
    evaluation_expiry_days INTEGER,
    payout_qualifying_rule_version TEXT,
    payout_qualifying_days INTEGER,
    payout_min_day_profit DOUBLE PRECISION,
    scored_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(winner_id, firm, account_size)
);

CREATE INDEX IF NOT EXISTS idx_wfs_firm ON winner_firm_scores(firm);
CREATE INDEX IF NOT EXISTS idx_wfs_winner ON winner_firm_scores(winner_id);
CREATE INDEX IF NOT EXISTS idx_wfs_firm_score ON winner_firm_scores(firm, eval_score DESC);
