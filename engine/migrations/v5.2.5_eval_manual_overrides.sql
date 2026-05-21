-- ============================================================================
-- v5.2.5_eval_manual_overrides.sql
-- Issue #341 (Phase 3 of #336) — Operator CLI manual eval-pass override audit
--
-- Audit trail for `scripts/mark_eval_passed.py` invocations. Every manual
-- claim writes one row here so the operator's intent (with firm-confirmation
-- URL evidence) is durable, separate from the auto-trigger workflow's
-- normal `prop_farm_accounts.status='eval_passed'` state transition.
--
-- Schema choice (issue spec "new column OR audit log entry — pick one"):
-- audit table over a new column on `prop_farm_accounts`. Reasoning:
--   1. Keeps the wide `prop_farm_accounts` row schema minimal.
--   2. Captures `firm_confirmation_url` AND operator + timestamp — a column
--      can only carry one fact.
--   3. Aligns with the existing `alert_dedup`/`*_log` pattern in this schema.
--
-- Rows are append-only. Never UPDATE'd; never DELETE'd outside operator
-- maintenance. The FK to `prop_farm_accounts(id)` is ON DELETE CASCADE so an
-- account purge cleans up its overrides automatically.
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS eval_manual_overrides (
    id                     SERIAL       PRIMARY KEY,
    account_id             INTEGER      NOT NULL
                                        REFERENCES prop_farm_accounts(id)
                                        ON DELETE CASCADE,
    peak_balance           NUMERIC      NOT NULL,
    eval_pass_date         DATE         NOT NULL,
    firm_confirmation_url  TEXT         NULL,
    operator               TEXT         NOT NULL DEFAULT 'cli',
    notes                  TEXT         NULL,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_eval_manual_overrides_account_id
    ON eval_manual_overrides(account_id);

CREATE INDEX IF NOT EXISTS idx_eval_manual_overrides_created_at
    ON eval_manual_overrides(created_at DESC);

COMMENT ON TABLE  eval_manual_overrides IS
  'Audit log for scripts/mark_eval_passed.py manual eval-pass claims (issue #341, parent #336).';
COMMENT ON COLUMN eval_manual_overrides.peak_balance IS
  'Operator-asserted intraday peak balance (firm-side evidence).';
COMMENT ON COLUMN eval_manual_overrides.firm_confirmation_url IS
  'URL to firm dashboard screenshot or other evidence of the peak.';
COMMENT ON COLUMN eval_manual_overrides.operator IS
  'Operator identity — defaults to "cli"; can be overridden via --operator flag.';

COMMIT;

-- ===== Verification probe (after apply) ====================================
--
--   -- Should list the new table:
--   \dt eval_manual_overrides
--
--   -- Should show 4 indexes (pkey + 2 named + FK):
--   \d eval_manual_overrides
--
--   -- Functional probe (after the CLI lands):
--   --   python -m scripts.mark_eval_passed --account 21 --peak-balance 53070.38 --dry-run
--   --   (dry-run does NOT write; live run appends one row.)
--   SELECT * FROM eval_manual_overrides ORDER BY created_at DESC LIMIT 5;
