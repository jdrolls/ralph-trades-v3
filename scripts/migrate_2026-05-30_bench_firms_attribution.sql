-- migrate_2026-05-30_bench_firms_attribution.sql
-- Issue #406 — bench picker cross-firm dedup + firms[] attribution.
--
-- WHY: forward_test_bench is the per-firm scoring ledger (forward_score_pa,
-- forward_score_eval, backtest_*_at_enrollment, expected_weekly_trades are all
-- firm-specific). The picker bug cloned the global top winners once PER FIRM,
-- so the same winner_id appears on up to 6 firm rows that add no execution
-- information (identical SimRalph sim accounts, same market, no firm-specific
-- rule set differentiates the fills — pure redundancy).
--
-- This migration adds a `firms text[]` attribution column to forward_test_bench
-- so a single deduped deployment can record EVERY firm a winner qualified for,
-- preserving firm attribution without keeping N cloned rows. The code-side fix
-- (PR cross-firm dedup) stops creating NEW clones; this column + the operator
-- collapse (Step 2 below, run via refresh_bench) reclaims the existing 23 wasted
-- slots.
--
-- DESIGN NOTE — why firms[] lives on forward_test_bench (not live_strategies):
--   live_strategies is the EXECUTION row (one per sim_account_id; the executor
--   reads it per seat). forward_test_bench is the per-firm SCORING ledger and is
--   the natural home for firm attribution. Keeping firms[] here means the bench
--   row that survives dedup carries the union of qualifying firms; the dashboard
--   /live "Forward Testing (N)" badge reads array_length(firms,1) instead of
--   counting cloned rows.
--
-- SAFETY: idempotent (IF NOT EXISTS). This migration ONLY adds the column and
-- backfills it from existing per-row firm values. It does NOT disable any row and
-- does NOT touch live_strategies / live_positions — so gotcha #83 (never disable a
-- live_strategies row with an open live_positions row) cannot be tripped by this
-- file. The actual 30→7 collapse is performed afterward by `refresh_bench` (which
-- already honors the open-position guard) once this column exists.
--
-- APPLY (operator, on dora):
--   cat scripts/migrate_2026-05-30_bench_firms_attribution.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph"

BEGIN;

-- 1. Add the attribution column (text[] of firm names). NULL-safe; defaults to
--    empty array so downstream array_length / unnest never NPEs.
ALTER TABLE forward_test_bench
  ADD COLUMN IF NOT EXISTS firms text[] NOT NULL DEFAULT '{}';

-- 2. Backfill: each existing active/graduated row seeds firms[] with the union of
--    every firm this winner_id is currently enrolled for (testing/graduated). This
--    captures the cross-firm attribution that the per-firm clone rows encoded
--    implicitly, so when the operator later collapses the clones the surviving row
--    already knows the full firm set.
WITH winner_firm_union AS (
  SELECT winner_id,
         array_agg(DISTINCT firm ORDER BY firm) AS all_firms
  FROM forward_test_bench
  WHERE status IN ('testing','graduated')
  GROUP BY winner_id
)
UPDATE forward_test_bench b
   SET firms = u.all_firms
  FROM winner_firm_union u
 WHERE b.winner_id = u.winner_id
   AND b.status IN ('testing','graduated');

COMMIT;

-- ============================================================================
-- POST-APPLY: collapse the existing clones (run by operator AFTER verifying the
-- column exists). Left as a documented, NON-AUTO step because it disables
-- live_strategies rows and MUST honor gotcha #83. The canonical, position-aware
-- collapse is `refresh_bench` itself — but for a one-time reclaim the operator can
-- run the guarded statement below, which refuses to disable any row whose sim
-- account has an OPEN live_positions row.
--
-- DO NOT run this block as part of the migration. Inspect first:
--
--   -- preview which clone rows would be disabled (keeps the lowest id per winner):
--   WITH ranked AS (
--     SELECT b.id, b.winner_id, b.firm, b.sim_account_id,
--            row_number() OVER (PARTITION BY b.winner_id ORDER BY b.id) AS rn
--     FROM forward_test_bench b
--     WHERE b.status IN ('testing','graduated')
--   )
--   SELECT r.* FROM ranked r WHERE r.rn > 1;  -- these are the redundant clones
--
-- Then collapse via refresh_bench (position-safe) rather than a raw UPDATE, so the
-- reclaimed SimRalph seats are returned to the empty-seat pool and the next picker
-- run enrolls NEW unique winners into them.
-- ============================================================================
