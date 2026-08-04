-- Issue #1429 — Gate 8 signal vs order-send timestamp separation
--
-- Problem: Gate 8 (silent-strategy detection) uses `last_signal_time`, which is
-- only advanced when an order is SUCCESSFULLY SENT. A strategy that generates
-- signals but has all orders rejected (e.g., webhook send failures) looks
-- "silent" to Gate 8, triggering the wrong recovery path. The operator is sent
-- down a subscription-oriented diagnosis tree when the real issue is a broker/
-- webhook problem visible only in `live_orders.error_message`.
--
-- Concrete case (2026-08-04 PreMarketCheck, strategy 756): reported as 5 days
-- silent. Actual history: signaled on 2026-07-31, order rejected with "Webhook
-- send failed". Real gap: 4 days, not 5. Gate 8 cannot distinguish:
--   (A) strategy never signaled (dead subscription — Gate 8's designed target)
--   (B) strategy signaled, order send failed (broker/webhook — different fix path)
--
-- Fix: track signal generation separately from order success.
--   - Add `last_signal_generated_at` timestamp column (nullable, no default)
--   - Executor will advance it when the signal is PRODUCED (before order send)
--   - `last_signal_time` stays as-is (backward compat for any existing queries)
--   - Gate 8 will check `last_signal_generated_at` instead of `last_signal_time`
--
-- Anti-criteria honored:
--   - No UPDATE against production rows (new column nullable, no backfill)
--   - Executor sets the column going forward; NULL means "no signal yet"
--   - Idempotent: IF NOT EXISTS guard
--
-- Migration safety (issue #1429 GPT review): Gate 8 uses
-- COALESCE(last_signal_generated_at, last_signal_time) so existing strategies
-- with NULL last_signal_generated_at fall back to the old timestamp. New
-- tracking takes precedence once populated. No false-silent alarms on rollout.
--
-- CRITICAL DEPLOY REQUIREMENT: This migration MUST run BEFORE deploying the
-- executor/Gate 8 code changes. The executor SELECT and UPDATE statements and
-- Gate 8's query all reference the new column. Deploying code first will cause
-- undefined-column errors. Deploy sequence: (1) run this migration, (2) restart
-- executor with the updated code.

BEGIN;

ALTER TABLE live_strategies
  ADD COLUMN IF NOT EXISTS last_signal_generated_at TIMESTAMP;

-- No default, no backfill: NULL means "no signal generated yet under the new
-- tracking." The executor will populate it going forward. Existing strategies
-- with recent `last_signal_time` will populate it on their next signal.
--
-- Gate 8's transition query: COALESCE(last_signal_generated_at, last_signal_time)
-- ensures zero disruption on rollout — strategies created before this migration
-- report their last_signal_time until they signal again and populate the new column.

COMMIT;
