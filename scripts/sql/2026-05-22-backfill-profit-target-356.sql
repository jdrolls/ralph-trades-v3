-- Backfill prop_farm_accounts.profit_target_amount for active-status rows.
--
-- Issue #356 — INSERT path now sets profit_target_amount via firm-config lookup
-- (api/src/lib/firm-rules.ts → FIRM_PROFIT_TARGET). This migration patches the
-- 5 existing active-status rows that landed pre-fix with profit_target=NULL.
--
-- Per the issue body table:
--   bulenox   1 NULL  (some 50K eval/PA)
--   goat      1 NULL
--   lucid     0 NULL  (table shows 0 NULL — sanity-skipped below)
--   mffu      1 NULL
--   tradeify  2 NULL  — both blown; INTENTIONALLY SKIPPED per acceptance criteria
--
-- Canonical (firm, account_size) → profit_target lookup mirrors:
--   engine/src/core/firm_configs.py FirmConfig.profit_target
--   engine/src/core/apex.py:1461-1482 (apex sizes)
--
-- Active statuses: eval / eval_passed / pa_pending / pa_active / funded
-- Skipped statuses: blown / payout_received / closed
--
-- Apply on dora:
--   PGPASSWORD=ralph psql -h localhost -U ralph -d ralph \
--     -f scripts/sql/2026-05-22-backfill-profit-target-356.sql
--
-- Verification (run after apply):
--   SELECT firm, account_name, account_size, status, profit_target_amount
--     FROM prop_farm_accounts
--    WHERE profit_target_amount IS NULL
--      AND status IN ('eval','eval_passed','pa_pending','pa_active','funded');
--   -> expected: 0 rows

BEGIN;

-- Pre-flight snapshot. Useful for incident archaeology if this re-runs in a year.
SELECT firm, account_name, account_size, status, profit_target_amount AS before_target
  FROM prop_farm_accounts
 WHERE profit_target_amount IS NULL
   AND status IN ('eval','eval_passed','pa_pending','pa_active','funded')
 ORDER BY firm, account_name;

-- The actual backfill — a single UPDATE with a CASE on (firm, account_size).
-- Skips blown/closed/payout_received and skips rows already populated.
UPDATE prop_farm_accounts SET
  profit_target_amount = CASE
    WHEN firm = 'apex'         AND account_size = 25000  THEN 1500
    WHEN firm = 'apex'         AND account_size = 50000  THEN 3000
    WHEN firm = 'apex'         AND account_size = 100000 THEN 6000
    WHEN firm = 'apex'         AND account_size = 150000 THEN 9000
    WHEN firm = 'tradeify'     AND account_size = 50000  THEN 3000
    WHEN firm = 'tradeify'     AND account_size = 100000 THEN 6000
    WHEN firm = 'bulenox'      AND account_size = 50000  THEN 3000
    WHEN firm = 'bulenox'      AND account_size = 100000 THEN 6000
    WHEN firm = 'mffu'         AND account_size = 50000  THEN 3000
    WHEN firm = 'lucid'        AND account_size = 50000  THEN 3000
    WHEN firm = 'lucid'        AND account_size = 100000 THEN 6000
    WHEN firm = 'blusky'       AND account_size = 50000  THEN 3000
    WHEN firm = 'blusky'       AND account_size = 100000 THEN 6000
    WHEN firm = 'goat'         AND account_size = 50000  THEN 3000
    WHEN firm = 'goat'         AND account_size = 100000 THEN 6000
    WHEN firm = 'tradeday'     AND account_size = 50000  THEN 3000
    WHEN firm = 'tradeday'     AND account_size = 100000 THEN 6000
    WHEN firm = 'blueguardian' AND account_size = 50000  THEN 3000
    WHEN firm = 'blueguardian' AND account_size = 100000 THEN 6000
    ELSE NULL
  END,
  updated_at = NOW()
 WHERE profit_target_amount IS NULL
   AND status IN ('eval','eval_passed','pa_pending','pa_active','funded');

-- Post-check: assert no remaining NULL targets on active rows.
DO $$
DECLARE
  remaining_nulls INT;
BEGIN
  SELECT COUNT(*) INTO remaining_nulls
    FROM prop_farm_accounts
   WHERE profit_target_amount IS NULL
     AND status IN ('eval','eval_passed','pa_pending','pa_active','funded');

  IF remaining_nulls > 0 THEN
    RAISE EXCEPTION
      'Backfill incomplete: % active-status rows still have profit_target_amount=NULL. '
      'Likely cause: unknown (firm, account_size) tuple not in CASE statement. '
      'Inspect: SELECT firm, account_name, account_size, status FROM prop_farm_accounts '
      'WHERE profit_target_amount IS NULL AND status IN (''eval'',''eval_passed'',''pa_pending'',''pa_active'',''funded'');',
      remaining_nulls;
  END IF;

  RAISE NOTICE 'Backfill OK: 0 active-status rows with NULL profit_target_amount.';
END $$;

COMMIT;
