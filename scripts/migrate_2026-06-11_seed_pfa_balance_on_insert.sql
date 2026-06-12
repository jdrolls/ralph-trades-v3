-- Issue #576 — Live seat 278 (CL) blocked ALL session: new prop_farm_accounts row
-- created with NULL balance, balance-refresh never populated it.
--
-- ROOT CAUSE (journal + DB confirmed 2026-06-11):
--   * prop_farm_accounts row 30 (APEX2573690000057) was created 02:47 UTC via the
--     manual seat-deploy SQL (docs/prop-farming/14-NEW-ACCOUNT-CHECKLIST.md template,
--     which omits current_balance/high_water_mark) → NULL balance.
--   * The balance updater (scripts/update_prop_farm_balances.py) keys on
--     nt_account_snapshots by account_name; NT published ZERO snapshots for the new
--     account, so both runs (13:20, 20:05 UTC) logged
--     "[SKIP-STALE] #30 ... no NT snapshot found" and left the NULL in place.
--   * The #550b real-account breaker (engine/src/live/risk.py) correctly fail-safed
--     to soft-block (max_drawdown_real_balance_unloaded, 76 blocks) — the seat sat
--     out its entire first session.
--
-- WHAT THIS DOES (additive, idempotent, self-verifying):
--   1. BEFORE INSERT trigger on prop_farm_accounts: a new row's starting balance is
--      known by definition (account_size), so NULL is never the right initial state.
--        current_balance    IS NULL → account_size
--        high_water_mark    IS NULL → GREATEST(current_balance, account_size)
--        balance_updated_at IS NULL → NOW()  ONLY when the trigger seeded the
--                                            balance (Forge HIGH-2): the seed IS
--                                            fresh truth for a NEW account; a
--                                            caller-provided balance without a
--                                            timestamp is NOT stamped and falls
--                                            to the executor's fail-safe-stale path.
--      A trigger (not a column DEFAULT) because a DEFAULT cannot reference another
--      column (account_size). BEFORE INSERT covers EVERY creation path — manual SQL
--      (row 30's path), the API insert (api/src/routes/prop-farm.ts), and any script.
--   2. Pre-existing non-terminal NULL-balance rows are REPORTED, NOT auto-seeded
--      (Forge re-review NEW-HIGH): account_size is ground truth only AT CREATION;
--      an arbitrary-age NULL row may be a dead/blown feedless account, and seeding
--      it would fabricate fresh health (real_dd=0) on the exact account class
--      auto-blow can never catch. Legacy NULL rows stay soft-blocked and are
--      🚨-alarmed every run by update_prop_farm_balances.py until an operator
--      resolves them. (0 such rows at authoring time.)
--
-- SAFETY POSTURE:
--   * INSERT-only trigger — UPDATEs are untouched, so the balance updater's writes,
--     auto-blown flips, and operator UPDATEs behave exactly as before.
--   * Caller-provided values always win (only NULLs are filled).
--   * account_size is NOT NULL (schema) — the seed can never produce NULL.
--   * high_water_mark uses GREATEST(current_balance, account_size): importing a
--     mid-life account (balance < start) still floors HWM at account start, which
--     is the loosest correct HWM (matches update_prop_farm_balances.py semantics).
--   * Coexists with prop_farm_accounts_block_bench_master (independent columns;
--     both BEFORE INSERT, alphabetical firing order, no interaction).
--   * ⚠️ Re-creating a row for an EXISTING mid-life account MUST pass
--     current_balance explicitly (the 07-ADD-NEW-FIRM-RUNBOOK template does) —
--     an omitted balance is indistinguishable from a new account and will be
--     seeded to account_size until the next balance-refresh corrects it.
--   * ⚠️ Future-proofing (Forge MED-2): BEFORE INSERT also fires on COPY and on
--     the INSERT arm of ON CONFLICT DO UPDATE (where seeded values are discarded
--     if the UPDATE arm runs). No prop_farm_accounts upsert/COPY path exists
--     today; revisit this trigger if one is added.
--
-- Idempotent — CREATE OR REPLACE FUNCTION + DROP TRIGGER IF EXISTS.
-- Self-verifying — final DO block RAISEs if the trigger is not installed.
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately:
--   cat scripts/migrate_2026-06-11_seed_pfa_balance_on_insert.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Seed function + BEFORE INSERT trigger
-- ─────────────────────────────────────────────────────────────────────────

CREATE OR REPLACE FUNCTION seed_prop_farm_account_balance()
RETURNS trigger AS $$
BEGIN
    -- #576: a freshly-created account's starting balance is account_size by
    -- definition. NULL current_balance on an enabled live seat makes the
    -- account UNMEASURABLE and the #550b risk gate soft-blocks every entry.
    IF NEW.current_balance IS NULL THEN
        NEW.current_balance := NEW.account_size;
        -- Stamp ONLY when WE seeded (Forge HIGH-2): for a brand-new account,
        -- balance = account_size IS fresh truth at creation, and the stamp
        -- keeps the #553 staleness alarm armed for the never-refreshed case.
        -- A caller-provided balance WITHOUT a timestamp (e.g. a mid-life
        -- account re-insert) is deliberately NOT stamped — it falls to the
        -- executor's fail-safe-stale path instead of reading as fresh.
        IF NEW.balance_updated_at IS NULL THEN
            NEW.balance_updated_at := NOW();
        END IF;
    END IF;

    IF NEW.high_water_mark IS NULL THEN
        -- Floor at account_size: even a mid-life import (balance < start)
        -- peaked at least at its starting balance.
        NEW.high_water_mark := GREATEST(NEW.current_balance, NEW.account_size);
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS prop_farm_accounts_seed_balance ON prop_farm_accounts;
CREATE TRIGGER prop_farm_accounts_seed_balance
    BEFORE INSERT ON prop_farm_accounts
    FOR EACH ROW
    EXECUTE FUNCTION seed_prop_farm_account_balance();

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Pre-existing non-terminal NULL-balance rows: REPORT-ONLY (Forge
--    re-review NEW-HIGH). Auto-seeding an arbitrary-AGE NULL row at apply
--    time is the same fabricated-fresh-health hazard the updater backstop
--    deliberately avoids: "NULL balance + no broker proof" can be a
--    dead/blown feedless account (auto-blow can never fire for it — it
--    needs a fresh snapshot), and a seeded balance would flip its safe
--    #550b soft-block into trading at real_dd=0. account_size is ground
--    truth ONLY at creation (the trigger's domain). Legacy NULL rows stay
--    NULL → soft-blocked → 🚨-alarmed EVERY run by
--    update_prop_farm_balances.py alarm_unmeasurable_account() until an
--    operator verifies the account at the firm and seeds/closes it manually.
-- ─────────────────────────────────────────────────────────────────────────

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Self-verify — abort LOUD if the trigger is not installed; REPORT any
--    pre-existing NULL-balance rows (operator action items, not auto-fixes)
-- ─────────────────────────────────────────────────────────────────────────

DO $$
DECLARE
    trig_count integer;
    null_rows  integer;
    r RECORD;
BEGIN
    SELECT COUNT(*) INTO trig_count
      FROM pg_trigger
     WHERE tgrelid = 'prop_farm_accounts'::regclass
       AND tgname  = 'prop_farm_accounts_seed_balance'
       AND NOT tgisinternal;
    IF trig_count <> 1 THEN
        RAISE EXCEPTION 'SELF-VERIFY FAILED: prop_farm_accounts_seed_balance trigger not installed (count=%)', trig_count;
    END IF;

    SELECT COUNT(*) INTO null_rows
      FROM prop_farm_accounts
     WHERE current_balance IS NULL
       AND status NOT IN ('blown', 'closed', 'payout_received');
    IF null_rows <> 0 THEN
        RAISE WARNING 'SELF-VERIFY: % pre-existing non-terminal NULL-balance row(s) — NOT auto-seeded (see header). Each stays soft-blocked + 🚨-alarmed until an operator verifies it at the firm and seeds/closes it:', null_rows;
        FOR r IN SELECT id, account_name, firm, status FROM prop_farm_accounts
                  WHERE current_balance IS NULL
                    AND status NOT IN ('blown', 'closed', 'payout_received')
        LOOP
            RAISE WARNING '  → id=% account=% firm=% status=%', r.id, r.account_name, r.firm, r.status;
        END LOOP;
    END IF;

    RAISE NOTICE 'SELF-VERIFY OK: seed trigger installed (% pre-existing NULL-balance rows reported above)', null_rows;
END;
$$;

COMMIT;
