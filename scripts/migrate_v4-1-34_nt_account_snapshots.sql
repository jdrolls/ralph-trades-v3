-- V4.1.34 — issue #201
-- Add nt_account_snapshots table for NT-truth account balances.
--
-- Problem: prop_farm_accounts.current_balance was computed from
-- live_positions.realized_pnl on the SIM MASTER under the assumption that
-- the prop-firm follower P&L equals the sim master's. It does not — the
-- follower fills via a different broker with different slippage (gotcha
-- #83). Result: dashboard showed sim-master math, not actual broker
-- balances. Always inflated, never deflated. 2026-05-08 evidence:
-- BX103090-01 dashboard $51,675 vs NT cash $48,978 — $2,696 inflation.
--
-- Fix (this migration): persist NT-truth account snapshots so the balance
-- updater script can read from broker reality instead of sim P&L.
--
-- Wiring (separate diffs):
--   - RalphFillsExporter.cs subscribes to Account.AccountItemUpdate and
--     POSTs every 60s to /account_snapshot on ralph-nt-webhook.
--   - server.py /account_snapshot inserts here (same shared-secret as /fills).
--   - update_prop_farm_balances.py LATERAL-joins on the latest row per
--     account_name; skips with warning if older than 30 min RTH / 2h off-hours.
--   - PATCH /api/prop-farm/accounts/:id/balance mirrors the same read.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, CREATE INDEX IF NOT EXISTS.

BEGIN;

CREATE TABLE IF NOT EXISTS nt_account_snapshots (
    id              BIGSERIAL PRIMARY KEY,
    account_name    VARCHAR(100)              NOT NULL,
    cash_value      NUMERIC(12, 2)            NOT NULL,
    net_liquidation NUMERIC(12, 2)            NOT NULL,
    realized_pnl    NUMERIC(12, 2),
    unrealized_pnl  NUMERIC(12, 2),
    buying_power    NUMERIC(12, 2),
    observed_at     TIMESTAMP WITH TIME ZONE  NOT NULL,
    received_at     TIMESTAMP WITH TIME ZONE  NOT NULL DEFAULT NOW()
);

-- Latest-per-account lookup uses the LATERAL pattern with an
-- ORDER BY observed_at DESC LIMIT 1; this index serves it directly.
CREATE INDEX IF NOT EXISTS idx_nt_snap_account_observed
    ON nt_account_snapshots (account_name, observed_at DESC);

-- Receive-time index for ops/troubleshooting (e.g. "what arrived in the
-- last hour"). Cheap, narrow.
CREATE INDEX IF NOT EXISTS idx_nt_snap_received_at
    ON nt_account_snapshots (received_at DESC);

COMMIT;
