-- Ralph V3.5.1 Migration: Winner Qualification Criteria
-- Adds profit_factor, trades_per_tradeable_day, and apex_potential_score to winners table
-- Run: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v3_5_1_winner_criteria.sql

BEGIN;

-- Add new columns to winners table
ALTER TABLE winners 
ADD COLUMN IF NOT EXISTS profit_factor FLOAT,
ADD COLUMN IF NOT EXISTS trades_per_tradeable_day FLOAT,
ADD COLUMN IF NOT EXISTS apex_potential_score FLOAT;

-- Create index for robustness queue ordering by score
CREATE INDEX IF NOT EXISTS idx_winners_refinement_score 
ON winners (refinement_status, apex_potential_score DESC NULLS LAST);

-- Backfill existing winners from their associated runs
UPDATE winners w
SET 
    profit_factor = r.profit_factor,
    trades_per_tradeable_day = r.trades_per_tradeable_day,
    apex_potential_score = r.apex_potential_score
FROM runs r
WHERE w.run_id = r.id
  AND (w.profit_factor IS NULL OR w.trades_per_tradeable_day IS NULL OR w.apex_potential_score IS NULL);

COMMIT;

-- Verify migration
SELECT 
    'winners with profit_factor' as metric,
    COUNT(*) FILTER (WHERE profit_factor IS NOT NULL) as count,
    COUNT(*) as total
FROM winners;
