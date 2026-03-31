-- V5.2: Remove micro instrument duplication
-- Merges micro instrument data into parent instruments, deactivates micros.
-- Contract_size now wired to scoring, so micros are redundant
-- (NQ at 0.2 = MNQ at 2.0 = same trade, same fee, same exposure).
--
-- Run: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_remove_micro_instruments.sql

BEGIN;

-- ============================================================================
-- Micro-to-parent mapping (instrument_id uses .v.0 suffix)
-- MNQ.v.0 -> NQ.v.0, MES.v.0 -> ES.v.0, MYM.v.0 -> YM.v.0,
-- M2K.v.0 -> RTY.v.0, MCL.v.0 -> CL.v.0, MNG.v.0 -> NG.v.0
-- ============================================================================

-- ============================================================================
-- 1. Merge bandit_weights: add micro stats into parent entries
--    Must handle V5.1 mode column (eval/pa are separate arms)
-- ============================================================================

-- Where both micro and parent exist for same (strategy, regime, mode): merge
UPDATE bandit_weights dst
SET alpha = dst.alpha + src.alpha - 1.0,
    beta = dst.beta + src.beta - 1.0,
    total_trials = dst.total_trials + src.total_trials,
    total_wins = dst.total_wins + src.total_wins,
    last_updated = GREATEST(dst.last_updated, src.last_updated)
FROM bandit_weights src
WHERE dst.strategy_type_id = src.strategy_type_id
  AND dst.regime_id = src.regime_id
  AND dst.mode = src.mode
  AND (
    (src.instrument_id = 'MNQ.v.0' AND dst.instrument_id = 'NQ.v.0') OR
    (src.instrument_id = 'MES.v.0' AND dst.instrument_id = 'ES.v.0') OR
    (src.instrument_id = 'MYM.v.0' AND dst.instrument_id = 'YM.v.0') OR
    (src.instrument_id = 'M2K.v.0' AND dst.instrument_id = 'RTY.v.0') OR
    (src.instrument_id = 'MCL.v.0' AND dst.instrument_id = 'CL.v.0') OR
    (src.instrument_id = 'MNG.v.0' AND dst.instrument_id = 'NG.v.0')
  );

-- Where micro exists but no parent entry: remap to parent
UPDATE bandit_weights src
SET instrument_id = CASE src.instrument_id
    WHEN 'MNQ.v.0' THEN 'NQ.v.0'
    WHEN 'MES.v.0' THEN 'ES.v.0'
    WHEN 'MYM.v.0' THEN 'YM.v.0'
    WHEN 'M2K.v.0' THEN 'RTY.v.0'
    WHEN 'MCL.v.0' THEN 'CL.v.0'
    WHEN 'MNG.v.0' THEN 'NG.v.0'
  END
WHERE src.instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0')
  AND NOT EXISTS (
    SELECT 1 FROM bandit_weights dst
    WHERE dst.strategy_type_id = src.strategy_type_id
      AND dst.regime_id = src.regime_id
      AND dst.mode = src.mode
      AND dst.instrument_id = CASE src.instrument_id
          WHEN 'MNQ.v.0' THEN 'NQ.v.0'
          WHEN 'MES.v.0' THEN 'ES.v.0'
          WHEN 'MYM.v.0' THEN 'YM.v.0'
          WHEN 'M2K.v.0' THEN 'RTY.v.0'
          WHEN 'MCL.v.0' THEN 'CL.v.0'
          WHEN 'MNG.v.0' THEN 'NG.v.0'
        END
  );

-- Delete any remaining micro bandit_weights (already merged above)
DELETE FROM bandit_weights
WHERE instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

-- ============================================================================
-- 2. Remap winners: micro -> parent, adjust contract_size
--    MNQ contract_size 2.0 -> NQ contract_size 0.2 (multiply by 0.1)
-- ============================================================================
UPDATE winners
SET instrument_id = CASE instrument_id
    WHEN 'MNQ.v.0' THEN 'NQ.v.0'
    WHEN 'MES.v.0' THEN 'ES.v.0'
    WHEN 'MYM.v.0' THEN 'YM.v.0'
    WHEN 'M2K.v.0' THEN 'RTY.v.0'
    WHEN 'MCL.v.0' THEN 'CL.v.0'
    WHEN 'MNG.v.0' THEN 'NG.v.0'
  END,
  contract_size = contract_size * 0.1
WHERE instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

-- ============================================================================
-- 3. Remap runs: micro -> parent (historical tracking)
-- ============================================================================
UPDATE runs
SET instrument_id = CASE instrument_id
    WHEN 'MNQ.v.0' THEN 'NQ.v.0'
    WHEN 'MES.v.0' THEN 'ES.v.0'
    WHEN 'MYM.v.0' THEN 'YM.v.0'
    WHEN 'M2K.v.0' THEN 'RTY.v.0'
    WHEN 'MCL.v.0' THEN 'CL.v.0'
    WHEN 'MNG.v.0' THEN 'NG.v.0'
  END
WHERE instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

-- ============================================================================
-- 4. Deactivate micro instruments
-- ============================================================================
UPDATE instruments SET active = FALSE
WHERE id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

-- ============================================================================
-- 5. Truncate optimizer_state (clean reset — scoring now differs)
-- ============================================================================
TRUNCATE optimizer_state;

-- ============================================================================
-- 6. Verify
-- ============================================================================
SELECT 'Active instruments' as check, COUNT(*) as count
FROM instruments WHERE active = TRUE;

SELECT 'Micro instruments still active' as check, COUNT(*) as count
FROM instruments
WHERE active = TRUE
  AND id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

SELECT 'Micro bandit_weights remaining' as check, COUNT(*) as count
FROM bandit_weights
WHERE instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

SELECT 'Micro winners remaining' as check, COUNT(*) as count
FROM winners
WHERE instrument_id IN ('MNQ.v.0','MES.v.0','MYM.v.0','M2K.v.0','MCL.v.0','MNG.v.0');

SELECT 'Optimizer state rows' as check, COUNT(*) as count
FROM optimizer_state;

COMMIT;
