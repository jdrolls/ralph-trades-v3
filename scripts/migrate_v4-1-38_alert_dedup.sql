-- V4.1.38 / issue #224: Postgres-backed Telegram alert deduplication.
--
-- Three alert classes (orphan-quarantine, follower-divergence, bar-export-short)
-- were spamming identical messages every 5-20 minutes for hours because dedup
-- state was in-memory only and was cleared on executor restart / between alert
-- paths. This table moves dedup to durable state so the same alert key never
-- fires twice inside a configurable window, regardless of process lifecycle.
--
-- Migration order: APPLY THIS SQL FIRST, then redeploy `ralph-live`.
-- The helper at engine/src/live/_alert_dedup.py fails OPEN (returns True =
-- "fire the alert") if the table is missing, so production won't break if
-- the executor restarts before the migration runs — but you'll still get
-- the spam this migration is supposed to fix. Apply SQL first.
--
-- Schema mirrors the issue body verbatim. Two indexes keep the helper's
-- two hot paths fast:
--   1) PK lookup on (alert_type, subject_id) for INSERT ... ON CONFLICT
--   2) ack_at index so a future "clear stale" cron can find unacked rows

CREATE TABLE IF NOT EXISTS alert_dedup (
  alert_type   text        NOT NULL,
  subject_id   text        NOT NULL,
  first_fired  timestamptz NOT NULL,
  last_fired   timestamptz NOT NULL,
  ack_at       timestamptz,
  PRIMARY KEY (alert_type, subject_id)
);

CREATE INDEX IF NOT EXISTS idx_alert_dedup_first_fired
  ON alert_dedup (first_fired);

CREATE INDEX IF NOT EXISTS idx_alert_dedup_ack_at
  ON alert_dedup (ack_at)
  WHERE ack_at IS NULL;

COMMENT ON TABLE alert_dedup IS
  'V4.1.38 / issue #224: Telegram alert dedup state. INSERT/UPDATE on every '
  'alert attempt; helper fires only on first insert or when window_minutes '
  'have elapsed since first_fired. acknowledge() deletes the row.';
