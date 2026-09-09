-- #1689 — reserve discovery trials and version optimizer checkpoints.

BEGIN;

CREATE TABLE IF NOT EXISTS trial_claims (
    id BIGSERIAL PRIMARY KEY,
    trial_identity VARCHAR(64) NOT NULL,
    strategy_type_id VARCHAR(64) NOT NULL,
    instrument_id VARCHAR(32) NOT NULL,
    regime_id INTEGER,
    mode VARCHAR(10) NOT NULL DEFAULT 'eval',
    worker_id VARCHAR(64) NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_expires_at TIMESTAMPTZ NOT NULL,
    run_id UUID,
    completed_at TIMESTAMPTZ,
    CONSTRAINT trial_claims_mode_check CHECK (mode IN ('eval', 'pa')),
    CONSTRAINT trial_claims_identity_unique UNIQUE NULLS NOT DISTINCT (trial_identity, regime_id, mode)
);

CREATE INDEX IF NOT EXISTS idx_trial_claims_expiry
    ON trial_claims (lease_expires_at) WHERE run_id IS NULL;

ALTER TABLE optimizer_state
    ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS last_worker_id VARCHAR(64),
    ADD COLUMN IF NOT EXISTS seed BIGINT;

COMMENT ON TABLE trial_claims IS
    'Issue #1689 durable discovery trial reservations; completed rows remain for duplicate discovery.';

COMMIT;
