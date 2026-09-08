-- #1686 — immutable research provenance and source/objective identities.
-- Legacy rows remain readable, but NULL identity fields are intentionally not
-- compatible with new duplicate or optimizer lookups.

BEGIN;

ALTER TABLE runs
    ADD COLUMN IF NOT EXISTS evaluated_start TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS evaluated_end TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS train_start TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS train_end TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS holdout_boundary TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS holdout_end TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS dataset_hash VARCHAR(64),
    ADD COLUMN IF NOT EXISTS dataset_manifest JSONB,
    ADD COLUMN IF NOT EXISTS source_contract_policy VARCHAR(100),
    ADD COLUMN IF NOT EXISTS code_revision VARCHAR(128),
    ADD COLUMN IF NOT EXISTS fill_model_version VARCHAR(100),
    ADD COLUMN IF NOT EXISTS calendar_version VARCHAR(100),
    ADD COLUMN IF NOT EXISTS rule_version VARCHAR(100),
    ADD COLUMN IF NOT EXISTS random_seed INTEGER,
    ADD COLUMN IF NOT EXISTS objective_identity VARCHAR(64),
    ADD COLUMN IF NOT EXISTS trial_identity VARCHAR(64),
    ADD COLUMN IF NOT EXISTS provenance JSONB;

ALTER TABLE optimizer_state
    ADD COLUMN IF NOT EXISTS compatibility_key VARCHAR(64);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'runs_dataset_hash_hex' AND conrelid = 'runs'::regclass
    ) THEN
        ALTER TABLE runs ADD CONSTRAINT runs_dataset_hash_hex CHECK (
            dataset_hash IS NULL OR dataset_hash ~ '^[0-9a-f]{64}$'
        );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'runs_trial_identity_hex' AND conrelid = 'runs'::regclass
    ) THEN
        ALTER TABLE runs ADD CONSTRAINT runs_trial_identity_hex CHECK (
            trial_identity IS NULL OR trial_identity ~ '^[0-9a-f]{64}$'
        );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'optimizer_state_compatibility_hex'
          AND conrelid = 'optimizer_state'::regclass
    ) THEN
        ALTER TABLE optimizer_state ADD CONSTRAINT optimizer_state_compatibility_hex CHECK (
            compatibility_key IS NULL OR compatibility_key ~ '^[0-9a-f]{64}$'
        );
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_runs_trial_identity_mode
    ON runs (trial_identity, optimization_mode)
    WHERE trial_identity IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_optimizer_state_compatibility_mode
    ON optimizer_state (compatibility_key, mode)
    WHERE compatibility_key IS NOT NULL;

COMMENT ON COLUMN runs.provenance IS
    'Issue #1686 immutable research provenance: source bytes, evaluated bounds, split, versions, seed, and identities';
COMMENT ON COLUMN runs.trial_identity IS
    'Issue #1686 duplicate identity including source dataset and objective contract; NULL legacy rows are incompatible';
COMMENT ON COLUMN optimizer_state.compatibility_key IS
    'Issue #1686 source/objective compatibility; always queried together with mode';

COMMIT;
