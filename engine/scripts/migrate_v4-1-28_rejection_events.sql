-- V4.1.28 — Issue #102 follower divergence detection.
--
-- Creates nt_rejection_events for audit trail of:
--   * entry_rejection      — V4.1.18 entry-order rejection alerts
--   * position_mismatch    — V4.1.18 sim/DB reconcile mismatch alerts
--   * follower_divergence  — V4.1.28 sim-vs-follower divergence alerts
--   * auto_flatten_attempt — V4.1.28 RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE actions
--
-- Idempotent (information_schema guard) — safe to rerun.
-- Run BEFORE deploying the V4.1.28 executor; the executor's
-- _record_rejection_event swallows write failures, so a missing table
-- only loses audit rows (no crash) but the migration order matters for
-- forensics during the deploy window.

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.tables
    WHERE table_schema = 'public' AND table_name = 'nt_rejection_events'
  ) THEN
    CREATE TABLE nt_rejection_events (
      id                SERIAL PRIMARY KEY,
      strategy_id       INTEGER,
      sim_account       TEXT,
      follower_account  TEXT,
      instrument        TEXT,
      event_type        TEXT NOT NULL,
      sim_pos           INTEGER,
      follower_pos      INTEGER,
      reason            TEXT,
      action_taken      TEXT,
      detected_at       TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX idx_nt_rejection_events_detected_at
      ON nt_rejection_events (detected_at DESC);
    CREATE INDEX idx_nt_rejection_events_event_type
      ON nt_rejection_events (event_type, detected_at DESC);
    RAISE NOTICE 'V4.1.28: nt_rejection_events table created with 2 indexes';
  ELSE
    RAISE NOTICE 'V4.1.28: nt_rejection_events table already exists, skipping';
  END IF;
END $$;
