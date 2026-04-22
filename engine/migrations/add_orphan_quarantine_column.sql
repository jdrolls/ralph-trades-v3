-- V4.1.16: Orphan-quarantine state for live strategies.
--
-- Set when session-close flatten or post-session sweep fails after retries
-- (broker still has open position). Persists across executor restarts so the
-- strategy stays disabled until manually cleared via clear_orphan CLI.
--
-- Cleared by: scripts via engine/src/live/clear_orphan.py after the operator
-- verifies the broker is flat.

ALTER TABLE live_strategies
    ADD COLUMN IF NOT EXISTS orphan_quarantined_at TIMESTAMP NULL;

CREATE INDEX IF NOT EXISTS idx_live_strategies_orphan_quarantined
    ON live_strategies (orphan_quarantined_at)
    WHERE orphan_quarantined_at IS NOT NULL;
