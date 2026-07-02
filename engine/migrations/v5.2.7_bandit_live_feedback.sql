-- ============================================================================
-- v5.2.7_bandit_live_feedback.sql
-- Issue #838 [H12] — close the live->discovery feedback loop.
--
-- WHY: every `bandit.update` reward site lives in main.py and is rewarded by an
-- in-sample BACKTEST pass. Live P&L, exec-verify verdicts, and degradation never
-- update the bandit priors, so the search self-reinforces around its own
-- simulator artifacts: an arm whose graduates repeatedly die live keeps its
-- inflated alpha forever (audit defect #4 / H12, grep-proven absence).
--
-- The fix feeds the live-eval / degradation verdict (winner_performance.
-- degradation_flag, produced daily by jobs/winner_reeval.py) back into
-- bandit_weights as a hard Beta pseudo-count (jobs/live_feedback.py).
--
-- This table is the IDEMPOTENCY LEDGER for that feedback. It records, exactly
-- once per (winner_id, eval_date) verdict, that the penalty was applied. Without
-- it a re-run of the job would re-penalize the same verdict every pass and
-- corrupt the priors — the exact failure the guardrail forbids. The UNIQUE
-- (winner_id, eval_date) constraint + INSERT ... ON CONFLICT DO NOTHING makes the
-- "apply once" decision atomic and race-safe across the discovery workers.
--
-- SCHEMA CHOICE (mirrors v5.2.6_blowout_events.sql style):
--   - Append-only ledger. Never UPDATE'd, never DELETE'd outside maintenance.
--   - Arm key columns (strategy_type_id, instrument_id, regime_id, mode) are
--     DENORMALIZED plain columns so the audit trail survives a winner re-point
--     or a bandit_weights TRUNCATE/reset (gotcha #1) — the record of "we already
--     penalized this verdict" must outlive the mutable rows it acted on.
--   - regime_id / mode are NULLABLE: a verdict whose winner cannot be mapped to
--     an arm (NULL run regime or winner_mode) is still recorded as skipped
--     (arm_matched = FALSE) so the job never reprocesses an unmappable verdict.
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS bandit_live_feedback (
    id                  SERIAL       PRIMARY KEY,
    winner_id           UUID         NOT NULL,           -- the graduated winner that failed live (denormalized)
    eval_date           DATE         NOT NULL,           -- winner_performance.eval_date of the verdict
    strategy_type_id    TEXT,                            -- arm key (denormalized; may be NULL if unmappable)
    instrument_id       TEXT,                            -- arm key
    regime_id           INTEGER,                         -- arm key (from runs.regime_id; NULLABLE)
    mode                VARCHAR(10),                     -- arm key ('eval' | 'pa'; from winners.winner_mode)
    beta_penalty        DOUBLE PRECISION NOT NULL,       -- pseudo-counts added to bandit_weights.beta
    arm_matched         BOOLEAN      NOT NULL DEFAULT FALSE,  -- did an existing bandit_weights row get updated?
    reason              TEXT,                            -- degradation_reason snapshot
    applied_at          TIMESTAMP    NOT NULL DEFAULT now(),

    CONSTRAINT uq_bandit_live_feedback_verdict UNIQUE (winner_id, eval_date)
);

CREATE INDEX IF NOT EXISTS idx_bandit_live_feedback_applied_at
    ON bandit_live_feedback (applied_at);

COMMIT;
