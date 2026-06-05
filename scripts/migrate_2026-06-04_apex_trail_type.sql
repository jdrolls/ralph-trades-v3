-- #455: record Apex trail type (EOD-Trail vs Intraday-Trail) per account.
--
-- prop_farm_accounts.drawdown_type stores 'trailing' for ALL Apex accounts —
-- too coarse to distinguish EOD-Trail (real $1,000 daily-loss limit) from
-- Intraday-Trail (no DLL). This additive column records the product per account
-- so the DLL can be derived from ground truth instead of a generic default.
--
-- Backfill scope: the 3 ACTIVE Apex evals (the $45 EOD-Trail product,
-- operator-confirmed from apextraderfunding.com screenshots 2026-06-02) are
-- tagged 'eod'. The 3 blown/historical Apex accounts are left NULL — their trail
-- type is genuinely unknown (they predate the current EOD product) and they are
-- inert, so an invented value would be worse than NULL.
--
-- Idempotent (ADD COLUMN IF NOT EXISTS, IS DISTINCT FROM guard), self-verifying
-- (RAISE aborts the transaction on a bad backfill), and metadata-only (does NOT
-- touch any trading parameter). Apply on dora:
--   cat scripts/migrate_2026-06-04_apex_trail_type.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"

BEGIN;

ALTER TABLE prop_farm_accounts
    ADD COLUMN IF NOT EXISTS apex_trail_type VARCHAR;

-- Constrain to the known vocabulary. NULL allowed (non-Apex / unknown).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'prop_farm_accounts_apex_trail_type_chk'
    ) THEN
        ALTER TABLE prop_farm_accounts
            ADD CONSTRAINT prop_farm_accounts_apex_trail_type_chk
            CHECK (apex_trail_type IS NULL OR apex_trail_type IN ('eod', 'intraday'));
    END IF;
END $$;

-- Backfill: active Apex evals are the EOD-Trail product.
UPDATE prop_farm_accounts
SET apex_trail_type = 'eod', updated_at = NOW()
WHERE LOWER(firm) = 'apex'
  AND status <> 'blown'
  AND apex_trail_type IS DISTINCT FROM 'eod';

-- Verify: every non-blown Apex account is now tagged 'eod'. Abort otherwise.
DO $$
DECLARE
    untagged INT;
BEGIN
    SELECT COUNT(*) INTO untagged
    FROM prop_farm_accounts
    WHERE LOWER(firm) = 'apex'
      AND status <> 'blown'
      AND apex_trail_type IS DISTINCT FROM 'eod';
    IF untagged > 0 THEN
        RAISE EXCEPTION '#455 migration failed: % active Apex account(s) not tagged eod', untagged;
    END IF;
END $$;

COMMIT;
