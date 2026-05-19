-- v5.2.2 — add winners bar-range realism columns
--
-- Source: issue #314 discovery-side SL-realism filter.
-- Scope: schema only for winner persistence and downstream auditability.
--
-- WHY: discovery needs to persist how realistic a winner's stop-loss sizing is
-- relative to recent median bar range, plus a discrete penalty reason when the
-- stop is materially tighter than prevailing bar movement. This pass does not
-- integrate the filter into discovery or backfill historical winners; it only
-- adds the storage needed for later passes.

BEGIN;

ALTER TABLE winners
    ADD COLUMN IF NOT EXISTS bar_range_realism_score FLOAT NULL;

ALTER TABLE winners
    ADD COLUMN IF NOT EXISTS discovery_realism_penalty TEXT NULL;

CREATE INDEX IF NOT EXISTS idx_winners_discovery_realism_penalty
    ON winners(discovery_realism_penalty)
    WHERE discovery_realism_penalty IS NOT NULL;

COMMIT;
