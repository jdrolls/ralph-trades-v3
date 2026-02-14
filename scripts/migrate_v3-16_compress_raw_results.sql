-- V3.16: Compress raw_results column
-- Problem: 61 GB of JSONB data in raw_results column
-- Solution: NULL out raw_results for non-winners (saves 58 GB)
-- 
-- Before: 64 GB total (58 GB non-winners + 2.7 GB winners)
-- After: ~6 GB total (only winners keep raw_results)

-- Step 1: Check current state
SELECT 
  'Before' as state,
  COUNT(*) FILTER (WHERE raw_results IS NOT NULL) as rows_with_data,
  pg_size_pretty(SUM(pg_column_size(raw_results))) as total_size
FROM runs;

-- Step 2: NULL out raw_results for non-winners (passed_filter = false)
-- This saves ~58 GB
UPDATE runs 
SET raw_results = NULL 
WHERE passed_filter = false 
  AND raw_results IS NOT NULL;

-- Step 3: Vacuum to reclaim space
VACUUM FULL runs;

-- Step 4: Check result
SELECT 
  'After' as state,
  COUNT(*) FILTER (WHERE raw_results IS NOT NULL) as rows_with_data,
  pg_size_pretty(SUM(pg_column_size(raw_results))) as total_size
FROM runs;

-- Step 5: Check table size
SELECT 
  relname,
  pg_size_pretty(pg_total_relation_size(relid)) as total_size,
  pg_size_pretty(pg_relation_size(relid)) as table_size
FROM pg_catalog.pg_statio_user_tables
WHERE relname = 'runs';
