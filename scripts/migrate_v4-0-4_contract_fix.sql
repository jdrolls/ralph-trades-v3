-- V4.0.4: Contract Size Fix Migration
-- Fixes fictional fractional contract sizes on instruments that don't support them.
--
-- Problem: The engine explored contract_sizes [0.1, 0.2, 0.5, 1.0, 2.0] universally.
-- Instruments without a mini equivalent (PL, HG, UB, etc.) and instruments that ARE
-- already minis (MES, MNQ, etc.) cannot trade fractional sizes. This corrupted:
--   - Thompson Sampling (bandit_weights) with inflated win counts
--   - Bayesian GP models (optimizer_state) with impossible observations
--   - Winners table with ~571 fictional winners
--
-- Safe to run: No live strategies are currently enabled.
-- Run BEFORE deploying V4.0.4 engine code.

BEGIN;

-- ============================================================================
-- Step 1: Flag fictional winners
-- Winners with fractional contract_size on instruments that have no mini
-- equivalent or ARE already minis.
-- ============================================================================

-- First, add 'invalid_contract_size' to winners status if not already supported
-- (status is TEXT, so no enum migration needed)

UPDATE winners SET status = 'invalid_contract_size', refinement_status = 'skipped'
WHERE contract_size < 1.0
  AND status != 'invalid_contract_size'
  AND instrument_id IN (
    -- No mini equivalent (can only trade full contracts)
    'PL.v.0', 'HG.v.0', 'UB.v.0', 'ZB.v.0', 'ZN.v.0', 'ZF.v.0', 'ZT.v.0',
    '6C.v.0', '6B.v.0', '6S.v.0', '6J.v.0', '6A.v.0',
    'ZC.v.0', 'ZS.v.0', 'ZW.v.0', 'ZM.v.0', 'ZL.v.0',
    'M6A.v.0',
    -- IS already a mini (fractional of a mini makes no sense)
    'MES.v.0', 'MNQ.v.0', 'MYM.v.0', 'M2K.v.0',
    'MGC.v.0', 'MCL.v.0', 'SIL.v.0', 'MNG.v.0', 'QM.v.0',
    'MBT.v.0', 'MET.v.0', 'M6E.v.0'
  );

-- Report how many winners were flagged
DO $$
DECLARE
  cnt INTEGER;
BEGIN
  SELECT COUNT(*) INTO cnt FROM winners WHERE status = 'invalid_contract_size';
  RAISE NOTICE 'Winners flagged as invalid_contract_size: %', cnt;
END $$;

-- ============================================================================
-- Step 2: Delete corrupted Bayesian optimizer states
-- These contain observations at impossible contract_size configurations.
-- The engine will recreate fresh optimizers on restart.
-- ============================================================================

-- Count before deletion
DO $$
DECLARE
  total_before INTEGER;
  to_delete INTEGER;
BEGIN
  SELECT COUNT(*) INTO total_before FROM optimizer_state;
  SELECT COUNT(*) INTO to_delete FROM optimizer_state
  WHERE instrument_id IN (
    'PL.v.0', 'HG.v.0', 'UB.v.0', 'ZB.v.0', 'ZN.v.0', 'ZF.v.0', 'ZT.v.0',
    '6C.v.0', '6B.v.0', '6S.v.0', '6J.v.0', '6A.v.0',
    'ZC.v.0', 'ZS.v.0', 'ZW.v.0', 'ZM.v.0', 'ZL.v.0',
    'M6A.v.0',
    'MES.v.0', 'MNQ.v.0', 'MYM.v.0', 'M2K.v.0',
    'MGC.v.0', 'MCL.v.0', 'SIL.v.0', 'MNG.v.0', 'QM.v.0',
    'MBT.v.0', 'MET.v.0', 'M6E.v.0'
  );
  RAISE NOTICE 'Optimizer states: % total, % to delete, % will remain',
    total_before, to_delete, total_before - to_delete;
END $$;

DELETE FROM optimizer_state
WHERE instrument_id IN (
  'PL.v.0', 'HG.v.0', 'UB.v.0', 'ZB.v.0', 'ZN.v.0', 'ZF.v.0', 'ZT.v.0',
  '6C.v.0', '6B.v.0', '6S.v.0', '6J.v.0', '6A.v.0',
  'ZC.v.0', 'ZS.v.0', 'ZW.v.0', 'ZM.v.0', 'ZL.v.0',
  'M6A.v.0',
  'MES.v.0', 'MNQ.v.0', 'MYM.v.0', 'M2K.v.0',
  'MGC.v.0', 'MCL.v.0', 'SIL.v.0', 'MNG.v.0', 'QM.v.0',
  'MBT.v.0', 'MET.v.0', 'M6E.v.0'
);

-- ============================================================================
-- Step 3: Reconstruct Thompson Sampling (bandit_weights) from runs
-- Recalculate total_trials, total_wins, alpha, beta from the runs table,
-- EXCLUDING fractional runs on no-mini and is-mini instruments.
-- ============================================================================

-- Instruments that HAVE a tradeable mini equivalent (keep fractional runs)
-- ES, NQ, YM, RTY, GC, CL, NG

-- Create temp table with correct counts
CREATE TEMP TABLE reconstructed_bandits AS
SELECT
  bw.strategy_type_id,
  bw.instrument_id,
  bw.regime_id,
  -- Count ALL runs for has-mini instruments, exclude fractional for others
  COALESCE(r.trial_count, 0) AS new_total_trials,
  COALESCE(r.win_count, 0) AS new_total_wins
FROM bandit_weights bw
LEFT JOIN (
  SELECT
    strategy_type_id,
    instrument_id,
    regime_id,
    COUNT(*) AS trial_count,
    COUNT(*) FILTER (WHERE passed_filter = TRUE) AS win_count
  FROM runs
  WHERE
    -- For has-mini instruments: keep all runs (fractional is valid)
    (instrument_id IN ('ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'GC.v.0', 'CL.v.0', 'NG.v.0'))
    OR
    -- For all other instruments: exclude fractional contract_size runs
    (instrument_id NOT IN ('ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'GC.v.0', 'CL.v.0', 'NG.v.0')
     AND (contract_size IS NULL OR contract_size >= 1.0))
  GROUP BY strategy_type_id, instrument_id, regime_id
) r ON r.strategy_type_id = bw.strategy_type_id
   AND r.instrument_id = bw.instrument_id
   AND r.regime_id = bw.regime_id;

-- Report the impact
DO $$
DECLARE
  old_wins BIGINT;
  new_wins BIGINT;
  affected_rows INTEGER;
BEGIN
  SELECT SUM(total_wins) INTO old_wins FROM bandit_weights;
  SELECT SUM(new_total_wins) INTO new_wins FROM reconstructed_bandits;
  SELECT COUNT(*) INTO affected_rows FROM reconstructed_bandits
    WHERE new_total_trials != (SELECT total_trials FROM bandit_weights bw
      WHERE bw.strategy_type_id = reconstructed_bandits.strategy_type_id
        AND bw.instrument_id = reconstructed_bandits.instrument_id
        AND bw.regime_id = reconstructed_bandits.regime_id);
  RAISE NOTICE 'Bandit weights: old total_wins=%, new total_wins=%, rows changed=%',
    old_wins, new_wins, affected_rows;
END $$;

-- Apply the reconstruction
UPDATE bandit_weights bw
SET
  total_trials = rb.new_total_trials,
  total_wins = rb.new_total_wins,
  -- Thompson Sampling priors: alpha = wins + 1, beta = losses + 1
  alpha = rb.new_total_wins + 1.0,
  beta = (rb.new_total_trials - rb.new_total_wins) + 1.0
FROM reconstructed_bandits rb
WHERE bw.strategy_type_id = rb.strategy_type_id
  AND bw.instrument_id = rb.instrument_id
  AND bw.regime_id = rb.regime_id;

DROP TABLE reconstructed_bandits;

-- ============================================================================
-- Verification queries (run these after migration to confirm)
-- ============================================================================

-- Check winners flagged
-- SELECT COUNT(*) FROM winners WHERE status = 'invalid_contract_size';

-- Check optimizer_state count
-- SELECT COUNT(*) FROM optimizer_state;

-- Check bandit_weights for a no-mini instrument (should have reduced wins)
-- SELECT instrument_id, SUM(total_wins), SUM(total_trials)
-- FROM bandit_weights
-- WHERE instrument_id = 'PL.v.0'
-- GROUP BY instrument_id;

COMMIT;
