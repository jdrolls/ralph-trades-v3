-- Migration: Firm scoring metadata (PRD 06-FIRM-SCORING-PRD.md)
-- Date: 2026-04-17
-- Purpose: add staleness + version + error tracking to winner_firm_scores,
--          plus a per-run telemetry table.

BEGIN;

ALTER TABLE winner_firm_scores
  ADD COLUMN IF NOT EXISTS data_end_timestamp   TIMESTAMP,
  ADD COLUMN IF NOT EXISTS score_version        SMALLINT NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS error_message        TEXT,
  ADD COLUMN IF NOT EXISTS scoring_duration_ms  INTEGER;

CREATE INDEX IF NOT EXISTS idx_wfs_stale
  ON winner_firm_scores (data_end_timestamp)
  WHERE error_message IS NULL;

CREATE INDEX IF NOT EXISTS idx_wfs_version
  ON winner_firm_scores (firm, score_version);

CREATE INDEX IF NOT EXISTS idx_wfs_error
  ON winner_firm_scores (error_message)
  WHERE error_message IS NOT NULL;

-- Telemetry: one row per scorer run
CREATE TABLE IF NOT EXISTS firm_score_runs (
  id                   SERIAL PRIMARY KEY,
  started_at           TIMESTAMP NOT NULL DEFAULT NOW(),
  finished_at          TIMESTAMP,
  scored               INTEGER DEFAULT 0,
  errors               INTEGER DEFAULT 0,
  skipped              INTEGER DEFAULT 0,
  time_budget_hit      BOOLEAN DEFAULT false,
  unscored_remaining   INTEGER,
  data_end_timestamp   TIMESTAMP,
  run_mode             VARCHAR(20) DEFAULT 'nightly',  -- nightly | backfill | manual
  notes                TEXT
);

CREATE INDEX IF NOT EXISTS idx_fsr_started
  ON firm_score_runs (started_at DESC);

COMMIT;
