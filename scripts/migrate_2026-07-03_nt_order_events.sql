-- 2026-07-03 — issue #752 (AC-5 follow-up to #654 / #661)
-- Add nt_order_events table to capture NT order-lifecycle timestamps so the
-- entry-fill → bracket-stop PLACEMENT gap can be measured DIRECTLY (not inferred).
--
-- Problem: the true "bracket placement" instant (when NT places the local
-- stop/TP after the entry fills) is recorded in NO existing log (#661, PR #748):
--   - Ralph brackets are atomic; the stop/TP are LOCAL NT orders, transmitted
--     to the broker only when triggered → the broker order-routing trace shows
--     no placement event.
--   - NinjaTrader's own Order/ATM trace is disabled.
--   - RalphFillsExporter.cs subscribed to ExecutionUpdate (fills) only, not
--     OrderUpdate — so order submissions were never captured.
--
-- Fix (this migration + sibling diffs): persist NT OrderUpdate events so the
-- entry-fill → stop-submit gap is a durable, queryable, per-instrument series.
-- Confirms the tight-stop placeability window for the #653 stop-floor work.
--
-- Wiring (sibling diffs in this PR):
--   - RalphFillsExporter.cs subscribes to Account.OrderUpdate and POSTs each
--     order-state transition to /order_update on ralph-nt-webhook (same Bearer
--     secret as /fills and /account_snapshot), deduped client-side per
--     (order_id, order_state).
--   - server.py /order_update inserts here.
--   - engine/scripts/analyze_bracket_placement_latency.py joins the stop legs'
--     earliest Submitted/Accepted time against nt_executions entry fills.
--
-- Dedup: UNIQUE (account, order_id, order_state, nt_time). A bare NT OrderId is
-- NOT durably unique across NT sessions — NT restarts daily and can recycle
-- OrderIds (the fill handler composites execution_id from account+orderId+time
-- for the same reason). A (order_id, order_state)-only key would silently drop a
-- recycled OrderId's real event via ON CONFLICT DO NOTHING, under-capturing the
-- forward-looking series with no coverage-gap signal. Including nt_time makes the
-- key drop ONLY exact retries (a network retry re-POSTs the identical event with
-- the same nt_time) while keeping every genuinely-distinct event. The exporter
-- already dedups per (order_id, order_state) within a session client-side, so at
-- most one nt_time per (order_id, order_state) is ever sent per session.
--
-- Forward-looking: no historical data; the series accumulates going forward.
-- Sim-only in intent, but the addon subscribes for every account (like fills).
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, CREATE INDEX IF NOT EXISTS.

BEGIN;

CREATE TABLE IF NOT EXISTS nt_order_events (
    id            BIGSERIAL PRIMARY KEY,
    order_id      VARCHAR(100)             NOT NULL,
    account       VARCHAR(100)             NOT NULL,
    instrument    VARCHAR(100)             NOT NULL,
    order_name    VARCHAR(200),
    order_type    VARCHAR(40),
    order_action  VARCHAR(40),
    order_state   VARCHAR(40)              NOT NULL,
    oco_id        VARCHAR(100),
    quantity      INTEGER,
    limit_price   DOUBLE PRECISION,
    stop_price    DOUBLE PRECISION,
    nt_time       TIMESTAMP WITH TIME ZONE NOT NULL,
    raw_json      JSONB,
    received_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    -- One row per (account, order, state, event-time) — dedups exact retries
    -- without dropping a recycled OrderId's event on a later session.
    CONSTRAINT nt_order_events_uniq UNIQUE (account, order_id, order_state, nt_time)
);

-- Idempotent constraint reconciliation. CREATE TABLE IF NOT EXISTS defines the
-- correct UNIQUE for a FRESH install but cannot alter an EXISTING table's key —
-- so if an earlier draft of this migration had already created the table with
-- UNIQUE (order_id, order_state), a re-apply would COMMIT with only NOTICEs
-- (false success) while the wrong key survived, and server.py's
-- ON CONFLICT (account, order_id, order_state, nt_time) would then 500 on every
-- POST. Drop any superseded key and ensure the intended one exists, so applying
-- fresh, re-applying, or applying over the draft all converge.
ALTER TABLE nt_order_events DROP CONSTRAINT IF EXISTS nt_order_events_order_state_uniq;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'nt_order_events'::regclass
          AND conname = 'nt_order_events_uniq'
    ) THEN
        ALTER TABLE nt_order_events
            ADD CONSTRAINT nt_order_events_uniq UNIQUE (account, order_id, order_state, nt_time);
    END IF;
END $$;

-- Placement-gap join: stop legs by (account, instrument) ordered by time, matched
-- to the preceding entry fill in nt_executions on the same (account, instrument).
CREATE INDEX IF NOT EXISTS idx_nt_order_events_acct_instr_time
    ON nt_order_events (account, instrument, nt_time);

-- Bracket grouping by OCO (stop + TP share an OCO id).
CREATE INDEX IF NOT EXISTS idx_nt_order_events_oco
    ON nt_order_events (oco_id)
    WHERE oco_id IS NOT NULL AND oco_id <> '';

-- Receive-time index for ops/troubleshooting ("what arrived in the last hour").
CREATE INDEX IF NOT EXISTS idx_nt_order_events_received
    ON nt_order_events (received_at DESC);

COMMIT;
