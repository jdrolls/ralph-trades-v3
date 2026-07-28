-- 2026-07-28 operator-directed velocity expansion: rotate out exec_failed bench seats.
--
-- Context: archetype certification throughput is bound by verification-seat supply.
-- Seats whose execution_status='exec_failed' have consumed their evidence window
-- (avg ~35 matched trades) and failed the fidelity gates; their 'testing' bench rows
-- hold sim accounts that coverage enrollment needs for fresh archetype-targeted
-- candidates. Operator decision 2026-07-27: reclaim now, debug the failure modes
-- later (#1197 triage remains open for the potentially-fixable linkage artifacts).
--
-- Semantics mirror the daily retire predicates in scripts/refresh_bench.ts:
--   - verification-pinned rows are operator-managed and untouched
--   - rows whose account has an OPEN bench position are excluded (gotcha #83);
--     re-run this migration after flatten to catch stragglers
--   - retire_reason 'rotated_out' (existing CHECK vocabulary)
--   - the paired live_strategies seat is disabled in the same transaction
--
-- Owner apply command (forward_test_bench/live_strategies write paths):
--   ssh ralph-live "sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -" \
--     < scripts/migrate_2026-07-28_exec_failed_seat_rotation.sql
-- Re-runnable: predicates only match live 'testing' + enabled rows; a second run
-- is a no-op for rows already rotated.

BEGIN;

-- Rotation set: testing bench rows whose paired bench seat is exec_failed.
CREATE TEMP TABLE _rotation_set ON COMMIT DROP AS
SELECT ftb.id AS bench_row_id, ls.id AS live_strategy_id, ftb.sim_account_id
FROM forward_test_bench ftb
JOIN live_strategies ls
  ON ls.sim_account_id = ftb.sim_account_id
 AND ls.winner_id      = ftb.winner_id
 AND ls.role           = 'bench'
WHERE ftb.status = 'testing'
  AND ftb.verification_pin = false
  AND ls.execution_status = 'exec_failed'
  AND NOT EXISTS (
        SELECT 1 FROM live_positions lp
          JOIN live_strategies ls2 ON lp.live_strategy_id = ls2.id
         WHERE ls2.sim_account_id = ftb.sim_account_id
           AND ls2.role = 'bench'
           AND lp.closed_at IS NULL
      );

UPDATE forward_test_bench
   SET status = 'retired',
       retired_at = now(),
       retire_reason = 'rotated_out'
 WHERE id IN (SELECT bench_row_id FROM _rotation_set);

UPDATE live_strategies
   SET is_enabled = false,
       updated_at = now()
 WHERE id IN (SELECT live_strategy_id FROM _rotation_set);

-- Postconditions: every rotated row is retired, every paired seat disabled,
-- and no rotated seat still holds an open position.
DO $$
DECLARE
  bad integer;
BEGIN
  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN forward_test_bench f ON f.id = r.bench_row_id
   WHERE f.status <> 'retired' OR f.retire_reason IS DISTINCT FROM 'rotated_out';
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % bench rows not retired as rotated_out', bad;
  END IF;

  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN live_strategies ls ON ls.id = r.live_strategy_id
   WHERE ls.is_enabled;
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % seats still enabled', bad;
  END IF;

  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN live_positions lp ON lp.live_strategy_id = r.live_strategy_id
   WHERE lp.closed_at IS NULL;
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % rotated seats have open positions', bad;
  END IF;
END;
$$;

-- Report what happened (visible in psql output).
SELECT COUNT(*) AS rotated_rows,
       COUNT(DISTINCT sim_account_id) AS freed_accounts
  FROM _rotation_set;

COMMIT;
