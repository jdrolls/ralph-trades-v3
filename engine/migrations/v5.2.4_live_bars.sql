-- ============================================================================
-- v5.2.4_live_bars.sql
-- live_bars — raw OHLCV capture for automated live-vs-backtest drift diff
-- Source spec: GitHub issue #309 (H3 confirmed at 1m + 15m HTF EMA layers)
-- ============================================================================
--
-- Why this table exists
-- ---------------------
-- Issue #309 confirmed that live and backtest disagree on EMA-input data at
-- both the 1-minute and 15-minute HTF state layers. Without raw bar capture
-- in production, drift can ONLY be inferred from signal outcomes (expensive,
-- per-strategy, manual). With a live_bars table populated by the executor's
-- IBKR feed, the drift diff against the parquet cache is automatable across
-- every live strategy at a daily cadence.
--
-- Granularity
-- -----------
-- We store COMPLETED 1-minute bars only (the executor only commits a bar to
-- self._bars after has_new_bar=True from ib_async, which fires when the bar
-- closes — see ibkr_feed._on_bar_update). 5m/15m bars are derived at signal-
-- evaluation time via pandas resample; we capture the 1m primitives so the
-- diff script can re-derive them deterministically on the diff side.
--
-- The `timeframe` column is reserved for forward-compat: today every row is
-- '1m'. If we ever wire in a separate higher-timeframe feed (e.g. for a
-- daily-bar strategy class), the schema accommodates it without migration.
--
-- Idempotency
-- -----------
-- Composite PK on (instrument_id, timeframe, bar_start_utc) lets us UPSERT
-- ON CONFLICT DO NOTHING. The executor may replay historical bars on startup
-- (IBKRFeed._process_historical_bars) and on reconnect — those replays MUST
-- be no-ops, not duplicate-key errors.
--
-- Anti-criteria
-- -------------
--   * Does NOT modify executor signal-emission or trade-execution code paths
--     (writer is wired into the bar-arrival callback ONLY).
--   * Does NOT replace the ibkr_feed in-memory buffer (`self._bars`) — that
--     buffer remains the source of truth for live signal evaluation; this
--     table is a write-through audit ledger for post-hoc drift diffing.
--   * Does NOT enforce retention. A separate cleanup job (TBD, ≥90d retention
--     to cover the longest backtest comparison window) can prune later.
-- ============================================================================

BEGIN;

CREATE TABLE live_bars (
    instrument_id       TEXT          NOT NULL,
    timeframe           TEXT          NOT NULL,
    bar_start_utc       TIMESTAMPTZ   NOT NULL,
    open                DOUBLE PRECISION NOT NULL,
    high                DOUBLE PRECISION NOT NULL,
    low                 DOUBLE PRECISION NOT NULL,
    close               DOUBLE PRECISION NOT NULL,
    volume              BIGINT        NOT NULL,
    captured_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    executor_version    TEXT          NOT NULL,

    -- Composite PK gives us:
    --   1. Idempotent UPSERT (ON CONFLICT DO NOTHING)
    --   2. The natural index for the diff query
    --      (filter by instrument + window, ORDER BY bar_start_utc)
    CONSTRAINT live_bars_pk PRIMARY KEY (instrument_id, timeframe, bar_start_utc),

    -- Sanity guards
    CONSTRAINT live_bars_timeframe_known
        CHECK (timeframe IN ('1m', '5m', '15m', '30m', '1h', '4h', '1d')),
    CONSTRAINT live_bars_ohlc_ordered
        CHECK (low <= open AND low <= close AND high >= open AND high >= close AND high >= low),
    CONSTRAINT live_bars_volume_nonneg
        CHECK (volume >= 0)
);

-- Diff queries scan by instrument over a date window — the PK already covers
-- this efficiently. We add a secondary index on captured_at for ops queries
-- ("show me the most recently written rows", "how stale is the feed").
CREATE INDEX idx_live_bars_captured_at ON live_bars(captured_at DESC);

-- Comment for downstream readers
COMMENT ON TABLE  live_bars                  IS 'Raw OHLCV bars captured live from IBKR feed. Used for live-vs-backtest drift diff (issue #309). Idempotent UPSERT keyed on (instrument_id, timeframe, bar_start_utc).';
COMMENT ON COLUMN live_bars.bar_start_utc    IS 'UTC start of the bar interval. A 1m bar [T, T+60s) is keyed by T.';
COMMENT ON COLUMN live_bars.executor_version IS 'Free-form executor version tag at write time (e.g. "V5.2.4-live-bars"). Lets the diff script attribute drift to specific deploys.';
COMMENT ON COLUMN live_bars.captured_at      IS 'Wall-clock UTC at INSERT. captured_at - bar_start_utc is the write lag.';

COMMIT;

-- ===== Verification probe (run AFTER apply) =================================
--   SELECT
--       (SELECT COUNT(*) FROM information_schema.tables
--          WHERE table_name = 'live_bars')                        AS table_exists,    -- expect 1
--       (SELECT COUNT(*) FROM information_schema.columns
--          WHERE table_name = 'live_bars'
--            AND column_name IN ('instrument_id','timeframe','bar_start_utc',
--                                'open','high','low','close','volume',
--                                'captured_at','executor_version'))
--                                                                 AS required_cols,   -- expect 10
--       (SELECT COUNT(*) FROM pg_indexes
--          WHERE tablename = 'live_bars')                         AS index_count;     -- expect ≥2 (PK + captured_at)
--
-- After first bar arrival on dora (within ~60s of ralph-live startup with
-- IBKR connected), expect ≥1 row with bar_start_utc within the last 5 minutes
-- and captured_at within seconds of bar_start_utc + 60s.
--
-- Schema-population check (per feedback_schema_column_existence_vs_population):
--   SELECT instrument_id, timeframe, COUNT(*), MAX(bar_start_utc) AT TIME ZONE 'America/Denver' AS last_bar_mt
--   FROM live_bars
--   GROUP BY 1, 2 ORDER BY 1, 2;
-- Expect rows per (active instrument, '1m') with last_bar_mt within the
-- last 2 minutes during market hours.
