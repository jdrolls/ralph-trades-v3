BEGIN;

-- Issue #1653: bounded candidate-decision receipts. This is an audit ledger,
-- not a market-data archive. source_bars is a 64-bar human-inspection tail;
-- source_window.fingerprint proves the exact full raw frame without retaining it.
CREATE TABLE IF NOT EXISTS live_signal_decisions (
    id BIGSERIAL PRIMARY KEY,
    live_strategy_id BIGINT NOT NULL REFERENCES live_strategies(id),
    candidate_time TIMESTAMPTZ NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('Buy', 'Sell')),
    signal_reason TEXT NOT NULL DEFAULT '',
    decision_fingerprint CHAR(64) NOT NULL,
    source_bars JSONB NOT NULL,
    source_window JSONB NOT NULL,
    strategy_snapshot JSONB NOT NULL,
    candidate JSONB NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT live_signal_decisions_source_bar_count
        CHECK (jsonb_typeof(source_bars) = 'array'
               AND jsonb_array_length(source_bars) BETWEEN 1 AND 64),
    CONSTRAINT live_signal_decisions_source_window_shape
        CHECK (jsonb_typeof(source_window) = 'object'
               AND source_window ? 'fingerprint'
               AND source_window ? 'count'
               AND source_window ? 'start'
               AND source_window ? 'end'
               AND jsonb_typeof(source_window->'fingerprint') = 'string'
               AND source_window->>'fingerprint' ~ '^[0-9a-f]{64}$'
               AND jsonb_typeof(source_window->'count') = 'number'
               AND (source_window->>'count')::bigint >= jsonb_array_length(source_bars)),
    CONSTRAINT live_signal_decisions_strategy_snapshot_shape
        CHECK (jsonb_typeof(strategy_snapshot) = 'object'
               AND strategy_snapshot ? 'base_timeframe'
               AND strategy_snapshot ? 'parameters'
               AND strategy_snapshot ? 'fingerprint'
               AND jsonb_typeof(strategy_snapshot->'fingerprint') = 'string'
               AND strategy_snapshot->>'fingerprint' ~ '^[0-9a-f]{64}$'),
    CONSTRAINT live_signal_decisions_candidate_object
        CHECK (jsonb_typeof(candidate) = 'object'),
    CONSTRAINT live_signal_decisions_fingerprint_hex
        CHECK (decision_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT live_signal_decisions_unique_candidate
        UNIQUE (live_strategy_id, candidate_time, action, decision_fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_live_signal_decisions_strategy_time
    ON live_signal_decisions (live_strategy_id, candidate_time);

COMMENT ON TABLE live_signal_decisions IS
    'Issue #1653 deterministic candidate inputs: full source-frame digest plus a bounded 64-bar inspection tail; never a full market-data archive.';

COMMIT;
