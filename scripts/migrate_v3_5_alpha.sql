-- Ralph V3.5 Alpha Migration: Instrument Families
-- Run by: Dev 1 (Alpha)
-- Branch: feature/3.5-alpha-engine
-- 
-- This migration adds instrument family support for family-aware Thompson Sampling
-- and grouping instruments by asset class.

BEGIN;

-- Add family column to instruments
ALTER TABLE instruments ADD COLUMN IF NOT EXISTS family VARCHAR(20);
ALTER TABLE instruments ADD COLUMN IF NOT EXISTS family_order INT DEFAULT 0;

-- Create family parameter ranges table (for family-specific param tuning)
CREATE TABLE IF NOT EXISTS family_param_ranges (
    id SERIAL PRIMARY KEY,
    family VARCHAR(20) NOT NULL,
    strategy_type_id VARCHAR(50) REFERENCES strategy_types(id),
    param_name VARCHAR(50) NOT NULL,
    min_value FLOAT NOT NULL,
    max_value FLOAT NOT NULL,
    default_value FLOAT,
    created_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(family, strategy_type_id, param_name)
);

-- Create family stats tracking table (for family-level bandit)
CREATE TABLE IF NOT EXISTS family_stats (
    family VARCHAR(20) PRIMARY KEY,
    total_runs INT DEFAULT 0,
    total_winners INT DEFAULT 0,
    coverage_pct FLOAT DEFAULT 0.0,
    best_phase1_pr FLOAT DEFAULT 0.0,
    best_phase2_pr FLOAT DEFAULT 0.0,
    best_phase3_pr FLOAT DEFAULT 0.0,
    bandit_alpha FLOAT DEFAULT 1.0,
    bandit_beta FLOAT DEFAULT 1.0,
    last_updated TIMESTAMP DEFAULT NOW()
);

-- Populate families for existing instruments
UPDATE instruments SET family = 'indices', family_order = 1 
WHERE symbol IN ('ES','MES','NQ','MNQ','YM','MYM','RTY','M2K');

UPDATE instruments SET family = 'metals', family_order = 2 
WHERE symbol IN ('GC','MGC','SI','SIL','HG','PL');

UPDATE instruments SET family = 'energy', family_order = 3 
WHERE symbol IN ('CL','MCL','NG','MNG','QM');

UPDATE instruments SET family = 'currencies', family_order = 4 
WHERE symbol LIKE '6%' OR symbol LIKE 'M6%';

UPDATE instruments SET family = 'rates', family_order = 5 
WHERE symbol IN ('ZB','ZN','ZF','ZT','UB','SR3');

-- Initialize family stats
INSERT INTO family_stats (family) VALUES 
    ('indices'), ('metals'), ('energy'), ('currencies'), ('rates')
ON CONFLICT (family) DO NOTHING;

-- Add robustness validation tracking to winners
ALTER TABLE winners ADD COLUMN IF NOT EXISTS robustness_validated BOOLEAN DEFAULT FALSE;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS robustness_queued_at TIMESTAMP;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS robustness_completed_at TIMESTAMP;

-- Create view for unvalidated winner queue
CREATE OR REPLACE VIEW unvalidated_winners AS
SELECT 
    id, strategy_type_id, instrument_id, 
    sharpe_ratio, apex_potential_score,
    created_at,
    EXTRACT(EPOCH FROM (NOW() - created_at)) / 3600 AS hours_waiting
FROM winners
WHERE robustness_validated = FALSE
ORDER BY apex_potential_score DESC;

-- Create index for family queries
CREATE INDEX IF NOT EXISTS idx_instruments_family ON instruments(family);

-- Create index for robustness queue
CREATE INDEX IF NOT EXISTS idx_winners_robustness ON winners(robustness_validated, created_at DESC);

COMMIT;
