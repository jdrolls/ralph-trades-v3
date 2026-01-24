-- Ralph Trades V3.4.3 Migration
-- Parallel Performance Edition
--
-- This migration adds indexes to improve parallel worker performance.
-- Run on VPS: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph < scripts/migrate_v3_4_3.sql
--

-- ==============================================================================
-- Index for faster duplicate checking (critical for parallel workers)
-- ==============================================================================

-- Check if index exists before creating
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes 
        WHERE indexname = 'idx_runs_parameter_hash_regime'
    ) THEN
        CREATE INDEX CONCURRENTLY idx_runs_parameter_hash_regime 
        ON runs(parameter_hash, regime_id);
        RAISE NOTICE 'Created index idx_runs_parameter_hash_regime';
    ELSE
        RAISE NOTICE 'Index idx_runs_parameter_hash_regime already exists';
    END IF;
END$$;

-- ==============================================================================
-- Index for winner deduplication
-- ==============================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes 
        WHERE indexname = 'idx_winners_dedup'
    ) THEN
        CREATE INDEX CONCURRENTLY idx_winners_dedup 
        ON winners(strategy_type_id, instrument_id, net_profit, sharpe_ratio);
        RAISE NOTICE 'Created index idx_winners_dedup';
    ELSE
        RAISE NOTICE 'Index idx_winners_dedup already exists';
    END IF;
END$$;

-- ==============================================================================
-- Index for recent runs query (dashboard performance)
-- ==============================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes 
        WHERE indexname = 'idx_runs_created_at'
    ) THEN
        CREATE INDEX CONCURRENTLY idx_runs_created_at 
        ON runs(created_at DESC);
        RAISE NOTICE 'Created index idx_runs_created_at';
    ELSE
        RAISE NOTICE 'Index idx_runs_created_at already exists';
    END IF;
END$$;

-- ==============================================================================
-- Index for optimization score filtering
-- ==============================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes 
        WHERE indexname = 'idx_runs_optimization_score'
    ) THEN
        CREATE INDEX CONCURRENTLY idx_runs_optimization_score 
        ON runs(optimization_score DESC NULLS LAST)
        WHERE optimization_score IS NOT NULL;
        RAISE NOTICE 'Created index idx_runs_optimization_score';
    ELSE
        RAISE NOTICE 'Index idx_runs_optimization_score already exists';
    END IF;
END$$;

-- ==============================================================================
-- Add worker_id column to runs table for debugging (optional)
-- ==============================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns 
        WHERE table_name = 'runs' AND column_name = 'worker_id'
    ) THEN
        ALTER TABLE runs ADD COLUMN worker_id INTEGER DEFAULT 0;
        RAISE NOTICE 'Added worker_id column to runs table';
    ELSE
        RAISE NOTICE 'worker_id column already exists';
    END IF;
END$$;

-- ==============================================================================
-- Summary
-- ==============================================================================

SELECT 
    'V3.4.3 Migration Complete' as status,
    (SELECT COUNT(*) FROM pg_indexes WHERE tablename = 'runs') as runs_indexes,
    (SELECT COUNT(*) FROM pg_indexes WHERE tablename = 'winners') as winners_indexes;
