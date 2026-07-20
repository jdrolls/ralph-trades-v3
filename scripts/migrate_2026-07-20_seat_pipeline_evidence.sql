-- #1142: persist verifier coverage and current risk blocks so allocator seats
-- receive pipeline-boundary evidence instead of collapsing to unknown_degraded.
-- NULL unmatched counts remain distinct from a verified zero-opportunity window.
\set ON_ERROR_STOP on

SELECT current_database(), inet_server_port(), current_user;

BEGIN;

ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS unmatched_bt integer;
ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS unmatched_live integer;

CREATE TABLE IF NOT EXISTS live_risk_block_events (
  live_strategy_id integer NOT NULL REFERENCES live_strategies(id) ON DELETE CASCADE,
  session_date date NOT NULL,
  reason text NOT NULL CHECK (length(reason) > 0),
  block_count bigint NOT NULL DEFAULT 0 CHECK (block_count >= 0),
  first_blocked_at timestamp without time zone NOT NULL,
  last_blocked_at timestamp without time zone NOT NULL,
  PRIMARY KEY (live_strategy_id, session_date, reason)
);
CREATE INDEX IF NOT EXISTS idx_live_risk_block_events_seat_last
  ON live_risk_block_events (live_strategy_id, last_blocked_at DESC);
ALTER TABLE live_risk_block_events DROP CONSTRAINT IF EXISTS live_risk_block_events_time_order_check;
ALTER TABLE live_risk_block_events ADD CONSTRAINT live_risk_block_events_time_order_check
  CHECK (last_blocked_at >= first_blocked_at);

COMMIT;
