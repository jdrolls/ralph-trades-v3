-- ============================================================================
-- v5.2.0a_sim_role_update_guard.sql
-- Forward-Test Bench Pipeline — F1 hardening (Advisor finding, 2026-05-15)
--
-- v5.2.0 placed a BEFORE INSERT-OR-UPDATE trigger on `prop_farm_accounts`
-- (block bench-master from being assigned to a real account row).
--
-- It did NOT cover the inverse: flipping `sim_accounts.role` from
-- 'copy_master' to 'bench' while an active `prop_farm_accounts.status =
-- pa_active/funded` row points at that sim_account_id. Without this trigger,
-- F2 (or a stray UPDATE) can launder a copy_master into the bench pool
-- through the back door.
--
-- This migration adds the paired guard on `sim_accounts`.
-- DEFER APPLY until reviewed; intentionally separate from v5.2.0 so the
-- F1 apply trail is clean.
-- ============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION block_role_change_when_linked_to_real_account()
RETURNS TRIGGER AS $$
DECLARE
    real_account_count INTEGER;
BEGIN
    -- Only fire when role is actually changing
    IF NEW.role = OLD.role THEN
        RETURN NEW;
    END IF;

    -- Flipping TO 'bench' while a pa_active/funded prop_farm_accounts row
    -- references this sim_account_id is the laundering case.
    IF NEW.role = 'bench' THEN
        SELECT COUNT(*) INTO real_account_count
        FROM prop_farm_accounts
        WHERE sim_account_id = NEW.id
          AND status IN ('eval','eval_passed','pa_pending','pa_active','funded');

        IF real_account_count > 0 THEN
            RAISE EXCEPTION 'Cannot change sim_accounts.role to bench while % active prop_farm_accounts row(s) reference sim_account_id=% (status IN eval/pa_pending/pa_active/funded)',
                real_account_count, NEW.id;
        END IF;
    END IF;

    -- Flipping AWAY from 'bench' while a TESTING/GRADUATED bench row references
    -- this sim_account_id is the orphaning case — break the FK invariant.
    IF OLD.role = 'bench' THEN
        SELECT COUNT(*) INTO real_account_count
        FROM forward_test_bench
        WHERE sim_account_id = NEW.id
          AND status IN ('testing','graduated');

        IF real_account_count > 0 THEN
            RAISE EXCEPTION 'Cannot change sim_accounts.role away from bench while % active forward_test_bench row(s) reference sim_account_id=% (status IN testing/graduated)',
                real_account_count, NEW.id;
        END IF;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS sim_accounts_block_role_change ON sim_accounts;
CREATE TRIGGER sim_accounts_block_role_change
    BEFORE UPDATE OF role ON sim_accounts
    FOR EACH ROW
    EXECUTE FUNCTION block_role_change_when_linked_to_real_account();

COMMIT;

-- ===== Verification probe (after apply) ====================================
--   -- Should refuse (assuming SimCT-Apex-2 currently links to a pa_active row):
--   UPDATE sim_accounts SET role='bench' WHERE name='SimCT-Apex-2';
--   -- Should refuse (assuming a SimRalph has an active forward_test_bench row):
--   -- (Run AFTER first enrollment, otherwise no-op.)
--   UPDATE sim_accounts SET role='copy_master' WHERE name='SimRalph-1';
