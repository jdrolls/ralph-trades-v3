-- Ralph Trades V3.14 Migration: Fractional Contract Sizing
-- Created: 2026-02-02
-- Purpose: Add contract_size column to enable micro contract exploration
--
-- Run with: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f migrate_v3-14_contract_size.sql

BEGIN;

-- Add contract_size to runs table (default 1.0 for existing runs)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS contract_size REAL DEFAULT 1.0;

-- Add contract_size to winners table
ALTER TABLE winners ADD COLUMN IF NOT EXISTS contract_size REAL DEFAULT 1.0;

-- Add discovery_source to winners to track retrospective vs live discovery
ALTER TABLE winners ADD COLUMN IF NOT EXISTS discovery_source VARCHAR(50) DEFAULT 'live';

-- Create index for efficient filtering by contract_size
CREATE INDEX IF NOT EXISTS idx_runs_contract_size ON runs(contract_size);
CREATE INDEX IF NOT EXISTS idx_winners_contract_size ON winners(contract_size);
CREATE INDEX IF NOT EXISTS idx_winners_discovery_source ON winners(discovery_source);

-- Update existing runs to have contract_size = 1.0 (they were all full contracts)
UPDATE runs SET contract_size = 1.0 WHERE contract_size IS NULL;
UPDATE winners SET contract_size = 1.0 WHERE contract_size IS NULL;
UPDATE winners SET discovery_source = 'live' WHERE discovery_source IS NULL;

COMMIT;

-- Verify migration
SELECT 
    'runs' as table_name,
    COUNT(*) as total_rows,
    COUNT(contract_size) as has_contract_size,
    ROUND(AVG(contract_size)::numeric, 2) as avg_contract_size
FROM runs
UNION ALL
SELECT 
    'winners' as table_name,
    COUNT(*) as total_rows,
    COUNT(contract_size) as has_contract_size,
    ROUND(AVG(contract_size)::numeric, 2) as avg_contract_size
FROM winners;
