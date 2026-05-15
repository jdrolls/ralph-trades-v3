-- ============================================================================
-- v5.2.0b_bench_master_trigger_failclosed.sql
-- Forward-Test Bench Pipeline — Cato CRITICAL finding fix (2026-05-15)
--
-- v5.2.0 installed block_real_account_on_bench_master() as a FAIL-OPEN
-- denylist: it RAISES only when prop_farm_accounts.status is in a hardcoded
-- list of ('eval','eval_passed','pa_pending','pa_active','funded'). Any
-- status OUTSIDE that list (verified live 2026-05-15: 'blown', 'closed',
-- 'archived' are real values in prod) passes silently — i.e., a sim_account
-- with role='bench' could be assigned to a 'blown' or 'closed' or 'archived'
-- prop_farm_accounts row.
--
-- Cato verdict: any bench master appearing on prop_farm_accounts is wrong
-- REGARDLESS of status. Invert to fail-closed: RAISE when role='bench',
-- period.
--
-- Apply: AFTER review (not auto-applied in this session).
-- ============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION block_real_account_on_bench_master()
RETURNS TRIGGER AS $$
DECLARE
    sim_role VARCHAR(20);
BEGIN
    SELECT role INTO sim_role FROM sim_accounts WHERE id = NEW.sim_account_id;
    -- Fail-closed: bench masters never appear on prop_farm_accounts,
    -- regardless of status. (Previous version was a denylist — fail-open
    -- on any status outside the hardcoded enumeration. Cato 2026-05-15.)
    IF sim_role = 'bench' THEN
        RAISE EXCEPTION 'Cannot assign bench master (sim_account_id=%) to prop_farm_accounts (status=%); bench seats never reach real-account binding regardless of status',
            NEW.sim_account_id, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Trigger definition itself unchanged from v5.2.0; only the function body
-- updates. CREATE OR REPLACE FUNCTION above is sufficient; the existing
-- trigger picks up the new body automatically.

COMMIT;

-- ===== Verification probe (after apply) ====================================
--   -- Bench master + ANY status now raises (verify with 'blown' which used to pass):
--   BEGIN;
--   INSERT INTO prop_farm_accounts (account_name, firm, sim_account_id, status, account_size, current_balance)
--   VALUES ('CATO_FIX_TEST', 'apex', (SELECT id FROM sim_accounts WHERE role='bench' LIMIT 1), 'blown', 50000, 0);
--   ROLLBACK;
--   -- Expected: RAISE EXCEPTION 'Cannot assign bench master ... status=blown ...'
--
--   -- Non-bench master + any status still passes (sanity check, no regression):
--   BEGIN;
--   INSERT INTO prop_farm_accounts (account_name, firm, sim_account_id, status, account_size, current_balance)
--   VALUES ('SANITY_NONBENCH', 'apex', (SELECT id FROM sim_accounts WHERE role='copy_master' LIMIT 1), 'eval', 50000, 50000);
--   ROLLBACK;
--   -- Expected: INSERT succeeds, ROLLBACK leaves no row behind.
