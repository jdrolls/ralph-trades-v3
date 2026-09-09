-- #1704 — durable gzip-json research trade artifacts.
-- Compact metrics stay on runs.*; the full trade series is a checksummed BYTEA
-- row shared by discovery and the API (PostgreSQL on ralph-live). Additive and
-- idempotent. Does not strip historical raw_results.trades — that is the
-- bounded backfill in scripts/backfill_run_trade_artifacts.py.

BEGIN;

CREATE TABLE IF NOT EXISTS run_trade_artifacts (
    run_id UUID PRIMARY KEY REFERENCES runs(id),
    schema_version TEXT NOT NULL,
    codec TEXT NOT NULL,
    checksum_sha256 TEXT NOT NULL,
    byte_size BIGINT NOT NULL,
    trade_count INTEGER NOT NULL,
    payload BYTEA NOT NULL,
    source TEXT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_schema_version_check'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_schema_version_check
            CHECK (schema_version = 'run-trades/v1');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_codec_check'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_codec_check
            CHECK (codec = 'gzip-json');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_checksum_hex'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_checksum_hex
            CHECK (checksum_sha256 ~ '^[0-9a-f]{64}$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_byte_size_check'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_byte_size_check
            CHECK (byte_size >= 0);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_trade_count_check'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_trade_count_check
            CHECK (trade_count >= 0);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'run_trade_artifacts_source_check'
          AND conrelid = 'run_trade_artifacts'::regclass
    ) THEN
        ALTER TABLE run_trade_artifacts
            ADD CONSTRAINT run_trade_artifacts_source_check
            CHECK (source IN ('save_run', 'backfill-json', 'backfill-parquet', 'rebacktest'));
    END IF;
END $$;

COMMENT ON TABLE run_trade_artifacts IS
    'Issue #1704 durable gzip-json trade series; checksum is sha256 of payload bytes';
COMMENT ON COLUMN run_trade_artifacts.payload IS
    'gzip-compressed JSON array of per-trade records; never a discovery-host path';
COMMENT ON COLUMN run_trade_artifacts.source IS
    'Writer identity: save_run | backfill-json | backfill-parquet | rebacktest';

COMMIT;
