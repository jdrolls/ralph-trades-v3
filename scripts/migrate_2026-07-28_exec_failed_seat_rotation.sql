-- 2026-07-28 operator-directed velocity expansion: rotate out exec_failed bench seats.
--
-- Context: archetype certification throughput is bound by verification-seat supply.
-- Seats whose execution_status='exec_failed' have consumed their evidence window
-- (avg ~35 matched trades) and failed the fidelity gates; their 'testing' bench rows
-- hold sim accounts that coverage enrollment needs for fresh archetype-targeted
-- candidates. Operator decision 2026-07-27: reclaim now, debug the failure modes
-- later (#1197 triage remains open for the potentially-fixable linkage artifacts).
--
-- Semantics mirror the daily retire predicates + sanctioned disable path in
-- scripts/refresh_bench.ts:
--   - verification-pinned rows (EITHER the bench row OR the seat) are untouched
--   - rows whose account has an OPEN bench position are excluded (gotcha #83);
--     re-run this migration after flatten to catch stragglers
--   - retire_reason 'rotated_out' (existing CHECK vocabulary)
--   - the paired live_strategies seat is disabled in the same transaction
--   - single-writer serialization on the FT advisory key (1163218053) closes the
--     snapshot->write race against the executor and refresh_bench (gotcha #101)
--   - blast radius is capped: the rotation refuses to touch more than 20 rows
--     (#375 lesson; expected set at authoring time was ~11-13 seats)
--   - both UPDATEs re-assert full pre-state inline and refuse on drift, so a
--     concurrent retire is never overwritten ('rotated_out' cannot clobber
--     'decay'/'timeout')
--
-- Owner apply — from the BOX's pulled origin/main checkout, never a local copy
-- (git is the single deploy plane; GOTCHAS.md #101):
--   ssh ralph-live "cd ~/live/ralph-trades-v3 && git pull --ff-only origin main && \
--     cat scripts/migrate_2026-07-28_exec_failed_seat_rotation.sql | \
--     sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -"
-- Pre-flight identity probe (run first, outside the transaction):
--   sudo -n -u postgres psql -d ralph -tAc "SELECT current_database(), current_setting('port');"
-- Re-runnable: predicates only match live 'testing' rows; a second run is a no-op
-- (RAISE NOTICE on an empty set, not an error).

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '120s';

-- Single-writer FT serialization (same key every runtime FT writer contends).
SELECT pg_advisory_xact_lock(1163218053);

-- Own-delta baseline (#1212 lesson: audit gates must pass STANDING divergence
-- through — assert-clean here would block the rotation on divergence this
-- migration did not create, e.g. a mid-run refresh enrollment). Snapshot the
-- audit BEFORE any write; the postcondition compares against it.
CREATE TEMP TABLE _audit_before ON COMMIT DROP AS
SELECT audit_evidence_velocity_allocator() AS snap;

-- Rotation set: testing bench rows whose paired bench seat is exec_failed.
-- Pin exclusion on BOTH sides; open-position exclusion per gotcha #83.
CREATE TEMP TABLE _rotation_set ON COMMIT DROP AS
SELECT ftb.id AS bench_row_id, ls.id AS live_strategy_id, ftb.sim_account_id
FROM forward_test_bench ftb
JOIN live_strategies ls
  ON ls.sim_account_id = ftb.sim_account_id
 AND ls.winner_id      = ftb.winner_id
 AND ls.role           = 'bench'
WHERE ftb.status = 'testing'
  AND ftb.verification_pin = false
  AND ls.verification_pin  = false
  AND ls.execution_status = 'exec_failed'
  AND NOT EXISTS (
        SELECT 1 FROM live_positions lp
          JOIN live_strategies ls2 ON lp.live_strategy_id = ls2.id
         WHERE ls2.sim_account_id = ftb.sim_account_id
           AND ls2.role = 'bench'
           AND lp.closed_at IS NULL
      );

-- Blast-radius gate (#375: the daily path structurally refuses >10 disables per
-- run; this operator one-shot documents its own ceiling). Runs BEFORE any write.
DO $$
DECLARE
  n integer;
BEGIN
  SELECT COUNT(*) INTO n FROM _rotation_set;
  IF n > 20 THEN
    RAISE EXCEPTION 'exec_failed rotation: set size % exceeds documented ceiling 20 — investigate before applying (mass exec_failed labeling?)', n;
  END IF;
  IF n = 0 THEN
    RAISE NOTICE 'exec_failed rotation: empty set — nothing to rotate (already applied, or stragglers still hold open positions)';
  END IF;
END;
$$;

-- Retire the bench rows; re-assert pre-state inline so a concurrent retire is
-- refused (row drops out of the WHERE) rather than overwritten.
UPDATE forward_test_bench
   SET status = 'retired',
       retired_at = now(),
       retire_reason = 'rotated_out'
 WHERE id IN (SELECT bench_row_id FROM _rotation_set)
   AND status = 'testing'
   AND retire_reason IS NULL
   AND verification_pin = false;

-- Stand down the paired seats; same inline re-assertion discipline as the
-- sanctioned disable path (role + pin re-checked in the UPDATE itself).
UPDATE live_strategies
   SET is_enabled = false,
       updated_at = now()
 WHERE id IN (SELECT live_strategy_id FROM _rotation_set)
   AND role = 'bench'
   AND verification_pin = false;

-- Postconditions: every rotated row is retired as rotated_out, every paired
-- seat disabled, no rotated seat holds an open position. Any drift aborts the
-- whole transaction (fail-closed).
DO $$
DECLARE
  bad integer;
BEGIN
  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN forward_test_bench f ON f.id = r.bench_row_id
   WHERE f.status <> 'retired' OR f.retire_reason IS DISTINCT FROM 'rotated_out';
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % bench rows not retired as rotated_out (concurrent state drift) — aborting', bad;
  END IF;

  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN live_strategies ls ON ls.id = r.live_strategy_id
   WHERE ls.is_enabled;
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % seats still enabled — aborting', bad;
  END IF;

  SELECT COUNT(*) INTO bad
    FROM _rotation_set r
    JOIN live_positions lp ON lp.live_strategy_id = r.live_strategy_id
   WHERE lp.closed_at IS NULL;
  IF bad <> 0 THEN
    RAISE EXCEPTION 'exec_failed rotation: % rotated seats have open positions — aborting', bad;
  END IF;

  -- Own-delta contract (gotcha #101 / #1216 / #1212): the paired retire+disable
  -- must not CREATE divergence. Standing divergence passes through unchanged
  -- (assert-clean would wrongly block on divergence this migration did not
  -- cause); a decrease is also acceptable (retiring a divergent row heals it).
  IF (SELECT (snap).bench_without_live FROM _audit_before)
       < (audit_evidence_velocity_allocator()).bench_without_live
     OR (SELECT (snap).live_without_bench FROM _audit_before)
       < (audit_evidence_velocity_allocator()).live_without_bench
     OR (SELECT (snap).ledger_divergence FROM _audit_before)
       < (audit_evidence_velocity_allocator()).ledger_divergence
  THEN
    RAISE EXCEPTION 'exec_failed rotation: audit divergence GREW (before=%, after=%) — this migration created ledger divergence, aborting',
      (SELECT snap FROM _audit_before), audit_evidence_velocity_allocator();
  END IF;
END;
$$;

-- Report what happened (visible in psql output).
SELECT COUNT(*) AS rotated_rows,
       COUNT(DISTINCT sim_account_id) AS freed_accounts
  FROM _rotation_set;

COMMIT;
