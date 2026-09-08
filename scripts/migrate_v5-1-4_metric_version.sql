-- V5.1.4 / issue #1681 and #1683: distinguish legacy and session-return-v2 metrics.
--
-- Apply this migration BEFORE deploying the engine/API. NULL means legacy
-- pre-session-return-v2 scores computed with the old per-trade convention;
-- the value written going forward is session-return-v2.

ALTER TABLE runs ADD COLUMN IF NOT EXISTS metric_version TEXT;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS metric_version TEXT;

COMMENT ON COLUMN runs.metric_version IS
  'Metric contract version. NULL means legacy pre-session-return-v2 scores computed with the old per-trade convention; new scores use session-return-v2.';
COMMENT ON COLUMN winners.metric_version IS
  'Metric contract version. NULL means legacy pre-session-return-v2 scores computed with the old per-trade convention; new scores use session-return-v2.';
