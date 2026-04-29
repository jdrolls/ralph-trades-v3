-- Issue #71: Replace file-mtime heartbeats with real audit artifacts
-- Pre/PostMarketCheck skills INSERT a row at start, UPDATE on completion.
-- /api/health/checks reads DISTINCT ON (check_type) latest row per type.

CREATE TABLE IF NOT EXISTS health_check_runs (
  id                 SERIAL PRIMARY KEY,
  check_type         TEXT NOT NULL,         -- 'pre_market' | 'post_market'
  started_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  completed_at       TIMESTAMPTZ,
  status             TEXT NOT NULL,         -- 'running' | 'pass' | 'fail' | 'partial'
  total_steps        INT,
  passed_steps       INT,
  failed_steps       INT,
  failed_step_names  TEXT[],
  summary            TEXT,
  full_report        JSONB,
  invoked_by         TEXT                   -- 'manual' | 'cron'
);

CREATE INDEX IF NOT EXISTS idx_health_check_runs_type_time
  ON health_check_runs (check_type, started_at DESC);
