-- Issue #336 — Eval account threshold monitor (auto-flatten on profit-target crossing)
--
-- Adds prop_farm_accounts.profit_target_amount: the dollar amount of profit
-- the eval account must reach above its starting account_size to qualify the
-- eval pass. The "target balance" the monitor checks against is
-- account_size + profit_target_amount.
--
-- We snapshot the target per-account (rather than always recomputing from
-- firm_configs at trigger-time) for three reasons:
--   1. Firm rules drift. The threshold that was in effect when the eval was
--      purchased is the binding rule; a later config edit shouldn't quietly
--      change what counts as "passed".
--   2. Tradeify Straight vs Flex (and MFFU plan variants) carry different
--      profit targets at the SAME account_size — firm + account_size alone
--      is not a unique key, so a per-account override is required.
--   3. Operator override. If we ever need a custom target (promo eval,
--      special agreement), it lands here.
--
-- Backfill (this migration):
--   Bulenox  / Apex / Lucid  $50K → profit_target_amount = 3000.00
--   Bulenox  / Apex / Lucid  $100K → profit_target_amount = 6000.00
--   Tradeify, MFFU, Blusky, Goat, Tradeday, BlueGuardian → left NULL
--     (plan-dependent; operator fills per-account at purchase time, or a
--     follow-up migration adds them once verified per plan).
--
-- The eval_threshold_monitor.py job will SKIP any eval row with
-- profit_target_amount IS NULL and log a Telegram warning so unfilled
-- accounts are visible (silent-failure prevention per CLAUDE.md gotcha
-- guidance; we never auto-act on a NULL threshold).

ALTER TABLE prop_farm_accounts
  ADD COLUMN IF NOT EXISTS profit_target_amount NUMERIC(12,2);

COMMENT ON COLUMN prop_farm_accounts.profit_target_amount IS
  'Profit-target amount in dollars (above account_size) the eval must reach to pass. Per-account snapshot of firm rule at eval purchase time. NULL = unfilled, monitor skips with warning.';

-- Backfill known per-firm thresholds (Phase 1 scope: bulenox / apex / lucid).
-- Tradeify / MFFU / Blusky / Goat / Tradeday / BlueGuardian intentionally
-- left NULL — verify per plan before populating.
UPDATE prop_farm_accounts
   SET profit_target_amount = 3000.00
 WHERE firm IN ('bulenox', 'apex', 'lucid')
   AND account_size = 50000
   AND profit_target_amount IS NULL;

UPDATE prop_farm_accounts
   SET profit_target_amount = 6000.00
 WHERE firm IN ('bulenox', 'apex', 'lucid')
   AND account_size = 100000
   AND profit_target_amount IS NULL;
