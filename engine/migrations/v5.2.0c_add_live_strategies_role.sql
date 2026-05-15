-- v5.2.0c — add live_strategies.role column
--
-- Source: HANDOFF-2026-05-15C-RECONCILIATION.md Phantom-3 design decision.
-- Issue: #259 (forward-test pipeline — 7 schema phantoms)
--
-- WHY: scripts/refresh_bench.ts predicates need to distinguish bench live_strategies rows
-- from real-account live_strategies rows. v5.2.0 added `role` to sim_accounts only.
-- Tying race-protection through the sim_accounts JOIN works but is implicit; an explicit
-- column on live_strategies is cleaner, mirrors forward_test_bench.status, and makes
-- future race-protection clauses (`AND ls.role = 'bench'`) trivial.
--
-- Backfill: any live_strategies row whose sim_account maps to sim_accounts.role='bench'
-- becomes role='bench'; sim_accounts.role='test' becomes role='test'; everything else
-- defaults to 'live'.

BEGIN;

ALTER TABLE live_strategies
    ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'live'
        CHECK (role IN ('live','bench','test'));

UPDATE live_strategies ls
   SET role = 'bench'
  FROM sim_accounts sa
 WHERE sa.id = ls.sim_account_id
   AND sa.role = 'bench';

UPDATE live_strategies ls
   SET role = 'test'
  FROM sim_accounts sa
 WHERE sa.id = ls.sim_account_id
   AND sa.role = 'test';

CREATE INDEX IF NOT EXISTS idx_live_strategies_role ON live_strategies(role);

COMMIT;
