BEGIN;

-- Issue #1583: snapshot the account used to route each order/position. These
-- columns deliberately remain nullable: NULL is explicit legacy provenance and
-- tells consumers to use the current sim_accounts mapping as a best-effort
-- fallback. Historical mappings cannot be reconstructed deterministically, so
-- this migration must not backfill them from today's account configuration.
ALTER TABLE live_orders
  ADD COLUMN IF NOT EXISTS effective_account TEXT;

COMMENT ON COLUMN live_orders.effective_account IS
  'Execution-time broker account snapshot. NULL means legacy row; consumers use current sim_accounts mapping as a best-effort fallback.';

ALTER TABLE live_positions
  ADD COLUMN IF NOT EXISTS effective_account TEXT;

COMMENT ON COLUMN live_positions.effective_account IS
  'Execution-time broker account snapshot. NULL means legacy row; consumers use current sim_accounts mapping as a best-effort fallback.';

COMMIT;
