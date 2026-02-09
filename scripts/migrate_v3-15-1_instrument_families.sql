-- V3.15.1: Instrument-Aware Parameter Ranges
-- Adds family column to instruments table and resets optimizer state
-- for fresh parameter space exploration with tick-scaled ranges.
--
-- Run: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v3-15-1_instrument_families.sql

BEGIN;

-- 1. Add family column (idempotent)
ALTER TABLE instruments ADD COLUMN IF NOT EXISTS family VARCHAR;

-- 2. Populate families
-- Indices
UPDATE instruments SET family = 'indices'
WHERE id IN ('ES.v.0', 'MES.v.0', 'NQ.v.0', 'MNQ.v.0', 'YM.v.0', 'MYM.v.0', 'RTY.v.0', 'M2K.v.0');

-- Metals
UPDATE instruments SET family = 'metals'
WHERE id IN ('GC.v.0', 'MGC.v.0', 'SI.v.0', 'SIL.v.0', 'PL.v.0', 'HG.v.0');

-- Energy
UPDATE instruments SET family = 'energy'
WHERE id IN ('CL.v.0', 'MCL.v.0', 'NG.v.0', 'MNG.v.0', 'QM.v.0');

-- Currencies
UPDATE instruments SET family = 'currencies'
WHERE id IN ('6A.v.0', 'M6A.v.0', '6C.v.0', '6E.v.0', 'M6E.v.0', '6J.v.0');

-- Rates
UPDATE instruments SET family = 'rates'
WHERE id IN ('ZB.v.0', 'UB.v.0', 'ZN.v.0', 'ZF.v.0', 'ZT.v.0', 'SR3.v.0');

-- 3. Reset optimizer states (tick-scaled ranges change dimension bounds,
--    dimension mismatch guard would discard anyway, this avoids load+discard overhead)
DELETE FROM optimizer_state;

-- Verify
SELECT family, COUNT(*) AS count, STRING_AGG(symbol, ', ' ORDER BY symbol) AS instruments
FROM instruments
GROUP BY family
ORDER BY family;

COMMIT;
