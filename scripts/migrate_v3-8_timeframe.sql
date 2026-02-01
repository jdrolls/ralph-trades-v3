-- Ralph Trades V3.8 Migration: Timeframe Exploration
-- Adds timeframe columns to runs and winners tables for Bayesian exploration
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v3-8_timeframe.sql

BEGIN;

-- ============================================================================
-- PHASE 1: Add timeframe columns to runs table
-- ============================================================================

-- base_timeframe: The primary bar size (1m, 5m, 15m, etc.)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS base_timeframe VARCHAR(10) DEFAULT '1m';

-- required_timeframes: Array of all timeframes needed (e.g., ['1m', '15m'] for MTF strategies)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS required_timeframes TEXT[] DEFAULT ARRAY['1m'];

-- ============================================================================
-- PHASE 2: Add timeframe columns to winners table
-- ============================================================================

ALTER TABLE winners ADD COLUMN IF NOT EXISTS base_timeframe VARCHAR(10) DEFAULT '1m';
ALTER TABLE winners ADD COLUMN IF NOT EXISTS required_timeframes TEXT[] DEFAULT ARRAY['1m'];

-- ============================================================================
-- PHASE 3: Backfill existing data
-- ============================================================================

-- All existing runs/winners were on 1m data
UPDATE runs 
SET base_timeframe = '1m', 
    required_timeframes = ARRAY['1m'] 
WHERE base_timeframe IS NULL;

UPDATE winners 
SET base_timeframe = '1m', 
    required_timeframes = ARRAY['1m'] 
WHERE base_timeframe IS NULL;

-- ============================================================================
-- PHASE 4: Create indexes for efficient querying
-- ============================================================================

CREATE INDEX IF NOT EXISTS idx_runs_base_timeframe ON runs(base_timeframe);
CREATE INDEX IF NOT EXISTS idx_winners_base_timeframe ON winners(base_timeframe);

-- Composite index for category grouping (strategy + instrument + timeframe)
CREATE INDEX IF NOT EXISTS idx_runs_category_tf 
ON runs(strategy_type_id, instrument_id, base_timeframe);

CREATE INDEX IF NOT EXISTS idx_winners_category_tf 
ON winners(strategy_type_id, instrument_id, base_timeframe);

-- ============================================================================
-- PHASE 5: Update category_leaderboard view to use new column
-- ============================================================================

-- Drop and recreate the category_stats CTE-based view to use base_timeframe
DROP VIEW IF EXISTS category_leaderboard CASCADE;

CREATE OR REPLACE VIEW category_leaderboard AS
WITH category_stats AS (
    SELECT 
        w.strategy_type_id,
        w.instrument_id,
        COALESCE(w.base_timeframe, '1m') as timeframe,
        w.strategy_type_id || '|' || w.instrument_id || '|' || COALESCE(w.base_timeframe, '1m') AS category_key,
        COUNT(*) as variant_count,
        MAX(w.apex_potential_score) as best_score,
        MAX(w.phase1_score) as best_phase1_score,
        MAX(w.phase2_score) as best_phase2_score,
        MAX(w.phase3_score) as best_phase3_score,
        MAX(w.apex_pass_rate) as best_pass_rate,
        AVG(w.apex_avg_days) FILTER (WHERE w.apex_avg_days > 0) as avg_days
    FROM winners w
    WHERE w.refinement_status IS NULL OR w.refinement_status != 'failed'
    GROUP BY w.strategy_type_id, w.instrument_id, COALESCE(w.base_timeframe, '1m')
),
best_winners AS (
    SELECT DISTINCT ON (strategy_type_id, instrument_id, COALESCE(base_timeframe, '1m'))
        id as best_winner_id,
        strategy_type_id,
        instrument_id,
        COALESCE(base_timeframe, '1m') as timeframe
    FROM winners
    WHERE refinement_status IS NULL OR refinement_status != 'failed'
    ORDER BY strategy_type_id, instrument_id, COALESCE(base_timeframe, '1m'), apex_potential_score DESC NULLS LAST
)
SELECT 
    cs.*,
    bw.best_winner_id,
    CASE 
        WHEN cs.variant_count >= 50 THEN 'converged'
        WHEN cs.variant_count >= 20 THEN 'confident'
        WHEN cs.variant_count >= 5 THEN 'validated'
        ELSE 'emerging'
    END as confidence_tier
FROM category_stats cs
LEFT JOIN best_winners bw 
    ON cs.strategy_type_id = bw.strategy_type_id 
   AND cs.instrument_id = bw.instrument_id 
   AND cs.timeframe = bw.timeframe;

-- ============================================================================
-- PHASE 6: Add constraint for valid timeframes
-- ============================================================================

-- Ensure only valid timeframes can be stored
ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_base_timeframe_check;
ALTER TABLE runs ADD CONSTRAINT runs_base_timeframe_check 
    CHECK (base_timeframe IN ('1m', '2m', '5m', '10m', '15m', '30m', '60m'));

ALTER TABLE winners DROP CONSTRAINT IF EXISTS winners_base_timeframe_check;
ALTER TABLE winners ADD CONSTRAINT winners_base_timeframe_check 
    CHECK (base_timeframe IN ('1m', '2m', '5m', '10m', '15m', '30m', '60m'));

COMMIT;

-- ============================================================================
-- Verification queries (run manually after migration)
-- ============================================================================

-- Check columns exist
-- SELECT column_name, data_type, column_default 
-- FROM information_schema.columns 
-- WHERE table_name IN ('runs', 'winners') 
--   AND column_name IN ('base_timeframe', 'required_timeframes');

-- Check indexes exist
-- SELECT indexname FROM pg_indexes 
-- WHERE tablename IN ('runs', 'winners') 
--   AND indexname LIKE '%timeframe%';

-- Check backfill worked
-- SELECT base_timeframe, COUNT(*) FROM runs GROUP BY base_timeframe;
-- SELECT base_timeframe, COUNT(*) FROM winners GROUP BY base_timeframe;
