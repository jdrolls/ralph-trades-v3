-- Issue #388 — live_strategies.total_pnl resets on strategy switch / data
-- refresh; no carry-forward.
--
-- Problem:
--   live_strategies.total_pnl is the input the live risk manager
--   (engine/src/live/risk.py:can_trade) feeds into the max_drawdown circuit
--   breaker. Several code paths reset total_pnl to 0 (strategy switch on a sim
--   account, winner/data refresh re-seeding a row). When that happens the
--   breaker forgets a strategy's accumulated losses and a near-blown account
--   regains a full -max_drawdown headroom it never actually had. This compounds
--   issue #387 (real-balance awareness): a reset total_pnl makes the account
--   look healthier than it is.
--
-- Fix:
--   Add a persistent `historical_pnl` column. The executor loads it alongside
--   total_pnl and the risk manager evaluates the breaker against
--   effective_total = total_pnl + historical_pnl. A reset of total_pnl no
--   longer erases the carried drawdown, because the prior cumulative figure can
--   be parked in historical_pnl by the reset path (follow-up wiring).
--
-- Backfill:
--   Existing rows default to 0 — the SAFE value. A non-zero backfill would
--   require reconstructing per-sim_account cumulative realized P&L, which is
--   error-prone and could WRONGLY trip the breaker on currently-healthy
--   strategies. We deliberately do NOT do that here. With historical_pnl=0 the
--   risk gate behaves byte-identically to pre-#388 for every existing row; the
--   carry-forward only ever makes the breaker MORE conservative once a reset
--   path starts populating the column.
--
-- Safety:
--   ADD COLUMN IF NOT EXISTS is idempotent and re-runnable. No data is mutated.

ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS historical_pnl numeric NOT NULL DEFAULT 0;

COMMENT ON COLUMN live_strategies.historical_pnl IS
    'Issue #388: cumulative P&L carried across total_pnl resets (strategy '
    'switch / data refresh). Added to total_pnl for the max_drawdown breaker '
    'in src.live.risk.can_trade. Existing rows default to 0 (safe / no-op).';
