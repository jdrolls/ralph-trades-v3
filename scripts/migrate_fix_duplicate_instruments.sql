-- Fix Duplicate Instruments
-- Root cause: V4.0 migration inserted instruments with short IDs (e.g., 'YM')
-- while V3.x instruments use '.v.0' IDs (e.g., 'YM.v.0'). ON CONFLICT didn't
-- trigger because 'YM' != 'YM.v.0', creating duplicates.
--
-- Strategy: Merge short ID data into .v.0 IDs, then remove short ID duplicates.
-- The .v.0 IDs hold 112K+ runs and 2.2K winners; short IDs hold ~3.8K runs and 36 winners.
--
-- Run: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_fix_duplicate_instruments.sql

BEGIN;

-- ============================================================================
-- 1. Copy tradovate_symbol from short IDs to their .v.0 counterparts
-- ============================================================================
UPDATE instruments dst
SET tradovate_symbol = src.tradovate_symbol
FROM instruments src
WHERE dst.id = src.id || '.v.0'
  AND src.tradovate_symbol IS NOT NULL
  AND dst.tradovate_symbol IS NULL
  AND src.id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- Ensure all .v.0 duplicates are active
UPDATE instruments SET active = TRUE
WHERE id IN ('YM.v.0','SIL.v.0','MNG.v.0','MYM.v.0','HG.v.0','RTY.v.0',
             '6C.v.0','M2K.v.0','6A.v.0','6J.v.0','M6E.v.0');

-- ============================================================================
-- 2. Migrate runs from short IDs to .v.0 IDs
-- ============================================================================
UPDATE runs SET instrument_id = instrument_id || '.v.0'
WHERE instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- ============================================================================
-- 3. Migrate winners from short IDs to .v.0 IDs
-- ============================================================================
UPDATE winners SET instrument_id = instrument_id || '.v.0'
WHERE instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- ============================================================================
-- 4. Merge bandit_weights: add short ID stats into .v.0 entries where both exist
-- ============================================================================
UPDATE bandit_weights dst
SET alpha = dst.alpha + src.alpha,
    beta = dst.beta + src.beta,
    total_trials = dst.total_trials + src.total_trials,
    total_wins = dst.total_wins + src.total_wins,
    last_updated = GREATEST(dst.last_updated, src.last_updated)
FROM bandit_weights src
WHERE dst.strategy_type_id = src.strategy_type_id
  AND dst.regime_id = src.regime_id
  AND dst.instrument_id = src.instrument_id || '.v.0'
  AND src.instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- Insert bandit_weights that only exist on short IDs (no .v.0 counterpart for that strategy+regime)
INSERT INTO bandit_weights (strategy_type_id, instrument_id, regime_id, alpha, beta, total_trials, total_wins, last_updated)
SELECT src.strategy_type_id, src.instrument_id || '.v.0', src.regime_id,
       src.alpha, src.beta, src.total_trials, src.total_wins, src.last_updated
FROM bandit_weights src
WHERE src.instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E')
  AND NOT EXISTS (
    SELECT 1 FROM bandit_weights dst
    WHERE dst.strategy_type_id = src.strategy_type_id
      AND dst.regime_id = src.regime_id
      AND dst.instrument_id = src.instrument_id || '.v.0'
  );

-- Delete short ID bandit_weights (now merged)
DELETE FROM bandit_weights
WHERE instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- ============================================================================
-- 5. Delete short ID optimizer_state entries
-- ============================================================================
DELETE FROM optimizer_state
WHERE instrument_id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- ============================================================================
-- 6. Delete the short ID duplicate instruments
-- ============================================================================
DELETE FROM instruments
WHERE id IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E');

-- ============================================================================
-- 7. Verify: no duplicates remain
-- ============================================================================
SELECT 'Remaining instruments' as check_type, COUNT(*) as count FROM instruments WHERE active = TRUE;

SELECT id, symbol, tradovate_symbol, active
FROM instruments
WHERE symbol IN ('YM','SIL','MNG','MYM','HG','RTY','6C','M2K','6A','6J','M6E')
ORDER BY symbol;

SELECT 'Duplicate symbols' as check_type, symbol, COUNT(*) as count
FROM instruments WHERE active = TRUE
GROUP BY symbol HAVING COUNT(*) > 1;

COMMIT;
