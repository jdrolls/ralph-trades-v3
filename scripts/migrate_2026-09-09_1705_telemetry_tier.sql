-- 2026-09-09 — issue #1705
-- Tier high-volume NT telemetry (nt_tick_heartbeats, nt_account_snapshots)
-- while preserving linked incident evidence.
--
-- Live (probed 2026-09-09, db=ralph port=5432): ~4.3 GB / 17M rows across the
-- two append logs. Latest-state consumers re-scan history (idx_nt_snap_account_observed
-- 2.23e9 tuples). This migration adds:
--   1. Constant-time latest-state tables maintained by AFTER INSERT triggers
--   2. telemetry_archive schema + identical-id archive tables (cold copy)
--   3. Reconstruct views (hot UNION ALL cold)
--   4. Restore functions (reversible)
--   5. telemetry_archive_runs audit log
--
-- Retention policy (enforced by scripts/archive_telemetry.py, not this DDL):
--   nt_account_snapshots  hot 45 days (observed_at); older rows COPY-VERIFY-DELETE
--   nt_tick_heartbeats    hot 14 days (received_at); older rows COPY-VERIFY-DELETE
--   Exact sequence is MOVEd, never downsampled.
--   winner_score_history KEEP ALL (RUNBOOK AC9) — this migration does not
--   CREATE/ALTER/DROP that table. The archive job hard-denies its name.
--
-- NOT done here: converting the live 17M-row tables to PARTITION BY RANGE
-- (ACCESS EXCLUSIVE rewrite during live trading — gotcha #95).
--
-- Idempotent. Structural self-verify RAISEs on a bad install.

BEGIN;

-- ── Latest-state read model ─────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS nt_latest_account_snapshots (
    account_name    VARCHAR(100)              PRIMARY KEY,
    id              BIGINT                    NOT NULL,
    cash_value      NUMERIC(12, 2)            NOT NULL,
    net_liquidation NUMERIC(12, 2)            NOT NULL,
    realized_pnl    NUMERIC(12, 2),
    unrealized_pnl  NUMERIC(12, 2),
    buying_power    NUMERIC(12, 2),
    observed_at     TIMESTAMP WITH TIME ZONE  NOT NULL,
    received_at     TIMESTAMP WITH TIME ZONE  NOT NULL
);

CREATE TABLE IF NOT EXISTS nt_latest_tick_heartbeats (
    instrument     VARCHAR(100)             PRIMARY KEY,
    id             BIGINT                   NOT NULL,
    last_tick_utc  TIMESTAMP WITH TIME ZONE NOT NULL,
    tick_count     BIGINT,
    source         VARCHAR(40),
    raw_json       JSONB,
    received_at    TIMESTAMP WITH TIME ZONE NOT NULL,
    provider       VARCHAR(40)
);

CREATE OR REPLACE FUNCTION nt_latest_account_snapshots_upsert()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO nt_latest_account_snapshots (
        account_name, id, cash_value, net_liquidation, realized_pnl,
        unrealized_pnl, buying_power, observed_at, received_at
    ) VALUES (
        NEW.account_name, NEW.id, NEW.cash_value, NEW.net_liquidation,
        NEW.realized_pnl, NEW.unrealized_pnl, NEW.buying_power,
        NEW.observed_at, NEW.received_at
    )
    ON CONFLICT (account_name) DO UPDATE SET
        id              = EXCLUDED.id,
        cash_value      = EXCLUDED.cash_value,
        net_liquidation = EXCLUDED.net_liquidation,
        realized_pnl    = EXCLUDED.realized_pnl,
        unrealized_pnl  = EXCLUDED.unrealized_pnl,
        buying_power    = EXCLUDED.buying_power,
        observed_at     = EXCLUDED.observed_at,
        received_at     = EXCLUDED.received_at
    WHERE nt_latest_account_snapshots.observed_at < EXCLUDED.observed_at
       OR (nt_latest_account_snapshots.observed_at = EXCLUDED.observed_at
           AND nt_latest_account_snapshots.id < EXCLUDED.id);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION nt_latest_tick_heartbeats_upsert()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO nt_latest_tick_heartbeats (
        instrument, id, last_tick_utc, tick_count, source, raw_json,
        received_at, provider
    ) VALUES (
        NEW.instrument, NEW.id, NEW.last_tick_utc, NEW.tick_count,
        NEW.source, NEW.raw_json, NEW.received_at, NEW.provider
    )
    ON CONFLICT (instrument) DO UPDATE SET
        id            = EXCLUDED.id,
        last_tick_utc = EXCLUDED.last_tick_utc,
        tick_count    = EXCLUDED.tick_count,
        source        = EXCLUDED.source,
        raw_json      = EXCLUDED.raw_json,
        received_at   = EXCLUDED.received_at,
        provider      = EXCLUDED.provider
    WHERE nt_latest_tick_heartbeats.received_at < EXCLUDED.received_at
       OR (nt_latest_tick_heartbeats.received_at = EXCLUDED.received_at
           AND nt_latest_tick_heartbeats.id < EXCLUDED.id);
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_nt_latest_account_snapshots ON nt_account_snapshots;
CREATE TRIGGER trg_nt_latest_account_snapshots
    AFTER INSERT ON nt_account_snapshots
    FOR EACH ROW
    EXECUTE FUNCTION nt_latest_account_snapshots_upsert();

DROP TRIGGER IF EXISTS trg_nt_latest_tick_heartbeats ON nt_tick_heartbeats;
CREATE TRIGGER trg_nt_latest_tick_heartbeats
    AFTER INSERT ON nt_tick_heartbeats
    FOR EACH ROW
    EXECUTE FUNCTION nt_latest_tick_heartbeats_upsert();

INSERT INTO nt_latest_account_snapshots (
    account_name, id, cash_value, net_liquidation, realized_pnl,
    unrealized_pnl, buying_power, observed_at, received_at
)
SELECT DISTINCT ON (account_name)
    account_name, id, cash_value, net_liquidation, realized_pnl,
    unrealized_pnl, buying_power, observed_at, received_at
FROM nt_account_snapshots
ORDER BY account_name, observed_at DESC, id DESC
ON CONFLICT (account_name) DO NOTHING;

INSERT INTO nt_latest_tick_heartbeats (
    instrument, id, last_tick_utc, tick_count, source, raw_json,
    received_at, provider
)
SELECT DISTINCT ON (instrument)
    instrument, id, last_tick_utc, tick_count, source, raw_json,
    received_at, provider
FROM nt_tick_heartbeats
ORDER BY instrument, received_at DESC, id DESC
ON CONFLICT (instrument) DO NOTHING;

-- ── Cold archive ────────────────────────────────────────────────────────────

CREATE SCHEMA IF NOT EXISTS telemetry_archive;

CREATE TABLE IF NOT EXISTS telemetry_archive.nt_account_snapshots (
    id              BIGINT                    PRIMARY KEY,
    account_name    VARCHAR(100)              NOT NULL,
    cash_value      NUMERIC(12, 2)            NOT NULL,
    net_liquidation NUMERIC(12, 2)            NOT NULL,
    realized_pnl    NUMERIC(12, 2),
    unrealized_pnl  NUMERIC(12, 2),
    buying_power    NUMERIC(12, 2),
    observed_at     TIMESTAMP WITH TIME ZONE  NOT NULL,
    received_at     TIMESTAMP WITH TIME ZONE  NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_archive_nt_snap_account_observed
    ON telemetry_archive.nt_account_snapshots (account_name, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_archive_nt_snap_received_at
    ON telemetry_archive.nt_account_snapshots (received_at DESC);

CREATE TABLE IF NOT EXISTS telemetry_archive.nt_tick_heartbeats (
    id             BIGINT                   PRIMARY KEY,
    instrument     VARCHAR(100)             NOT NULL,
    last_tick_utc  TIMESTAMP WITH TIME ZONE NOT NULL,
    tick_count     BIGINT,
    source         VARCHAR(40),
    raw_json       JSONB,
    received_at    TIMESTAMP WITH TIME ZONE NOT NULL,
    provider       VARCHAR(40)
);

CREATE INDEX IF NOT EXISTS idx_archive_nt_hb_instr_time
    ON telemetry_archive.nt_tick_heartbeats (instrument, last_tick_utc DESC);
CREATE INDEX IF NOT EXISTS idx_archive_nt_hb_received
    ON telemetry_archive.nt_tick_heartbeats (received_at DESC);

CREATE TABLE IF NOT EXISTS telemetry_archive_runs (
    id               BIGSERIAL PRIMARY KEY,
    started_at       TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    finished_at      TIMESTAMP WITH TIME ZONE,
    table_name       TEXT NOT NULL,
    mode             TEXT NOT NULL,
    hot_days         INTEGER,
    batch_size       INTEGER,
    candidate_count  INTEGER NOT NULL DEFAULT 0,
    copied_count     INTEGER NOT NULL DEFAULT 0,
    deleted_count    INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL,
    error            TEXT,
    CONSTRAINT telemetry_archive_runs_mode_chk
        CHECK (mode IN ('dry-run', 'apply')),
    CONSTRAINT telemetry_archive_runs_status_chk
        CHECK (status IN ('ok', 'aborted_verify', 'dry-run', 'error', 'skipped_rth', 'skipped_lock'))
);

CREATE INDEX IF NOT EXISTS idx_telemetry_archive_runs_started
    ON telemetry_archive_runs (started_at DESC);

-- ── Reconstruct views (hot + cold) ──────────────────────────────────────────

CREATE OR REPLACE VIEW nt_account_snapshots_all AS
SELECT id, account_name, cash_value, net_liquidation, realized_pnl,
       unrealized_pnl, buying_power, observed_at, received_at,
       'hot'::text AS storage_tier
  FROM nt_account_snapshots
UNION ALL
SELECT id, account_name, cash_value, net_liquidation, realized_pnl,
       unrealized_pnl, buying_power, observed_at, received_at,
       'cold'::text AS storage_tier
  FROM telemetry_archive.nt_account_snapshots;

CREATE OR REPLACE VIEW nt_tick_heartbeats_all AS
SELECT id, instrument, last_tick_utc, tick_count, source, raw_json,
       received_at, provider, 'hot'::text AS storage_tier
  FROM nt_tick_heartbeats
UNION ALL
SELECT id, instrument, last_tick_utc, tick_count, source, raw_json,
       received_at, provider, 'cold'::text AS storage_tier
  FROM telemetry_archive.nt_tick_heartbeats;

-- ── Restore (reversible archival) ───────────────────────────────────────────
-- Public schema so check_migrations_applied.sh (nspname='public') sees them.

CREATE OR REPLACE FUNCTION telemetry_restore_account_snapshots(p_ids bigint[])
RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    n integer;
BEGIN
    INSERT INTO nt_account_snapshots (
        id, account_name, cash_value, net_liquidation, realized_pnl,
        unrealized_pnl, buying_power, observed_at, received_at
    )
    SELECT id, account_name, cash_value, net_liquidation, realized_pnl,
           unrealized_pnl, buying_power, observed_at, received_at
      FROM telemetry_archive.nt_account_snapshots
     WHERE id = ANY (p_ids)
    ON CONFLICT (id) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

CREATE OR REPLACE FUNCTION telemetry_restore_tick_heartbeats(p_ids bigint[])
RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    n integer;
BEGIN
    INSERT INTO nt_tick_heartbeats (
        id, instrument, last_tick_utc, tick_count, source, raw_json,
        received_at, provider
    )
    SELECT id, instrument, last_tick_utc, tick_count, source, raw_json,
           received_at, provider
      FROM telemetry_archive.nt_tick_heartbeats
     WHERE id = ANY (p_ids)
    ON CONFLICT (id) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

COMMENT ON TABLE nt_latest_account_snapshots IS
    'Current-account read model for nt_account_snapshots (#1705). One row per account_name, maintained by AFTER INSERT trigger. Latest-state queries must read this table, not the append log.';
COMMENT ON TABLE nt_latest_tick_heartbeats IS
    'Current-instrument read model for nt_tick_heartbeats (#1705). One row per instrument, maintained by AFTER INSERT trigger. Executor 5-10 minute window scans stay on the hot append log.';
COMMENT ON TABLE telemetry_archive.nt_account_snapshots IS
    'Cold copy of aged nt_account_snapshots rows. Original ids preserved. Archive job copies here, verifies, then deletes from hot. Never delete from this table in the job.';
COMMENT ON TABLE telemetry_archive.nt_tick_heartbeats IS
    'Cold copy of aged nt_tick_heartbeats rows. Original ids preserved. Archive job copies here, verifies, then deletes from hot. Never delete from this table in the job.';
COMMENT ON TABLE telemetry_archive_runs IS
    'Audit log for scripts/archive_telemetry.py (#1705). Every dry-run and apply batch writes one row. Failures that abort before delete use status=aborted_verify.';
COMMENT ON VIEW nt_account_snapshots_all IS
    'Hot UNION ALL cold nt_account_snapshots. Incident reconstruction and payout EOD history read this view.';
COMMENT ON VIEW nt_tick_heartbeats_all IS
    'Hot UNION ALL cold nt_tick_heartbeats. Session/incident reconstruction reads this view. Live stale-tick gates stay on the hot 5-10 minute window.';
COMMENT ON TABLE nt_account_snapshots IS
    'NT-truth account balance append log. Hot retention 45 days (observed_at); older rows are copy-verify-deleted into telemetry_archive.nt_account_snapshots by archive_telemetry.py (#1705). Latest-state reads use nt_latest_account_snapshots. Reconstruct via nt_account_snapshots_all.';
COMMENT ON TABLE nt_tick_heartbeats IS
    'NT tick-clock append log. Hot retention 14 days (received_at); older rows are copy-verify-deleted into telemetry_archive.nt_tick_heartbeats by archive_telemetry.py (#1705). Live executor window scans stay here. Reconstruct via nt_tick_heartbeats_all.';
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'winner_score_history'
    ) THEN
        EXECUTE $c$COMMENT ON TABLE winner_score_history IS
            'KEEP ALL (RUNBOOK AC9). Issue #1705 does not archive, downsample, or delete this table. Revisit only if the table passes 25 GB.'$c$;
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON nt_latest_account_snapshots TO ralph;
        GRANT SELECT, INSERT, UPDATE, DELETE ON nt_latest_tick_heartbeats TO ralph;
        -- Archive job copy-verify-deletes aged hot rows; it never DELETEs archive.
        GRANT DELETE ON nt_account_snapshots TO ralph;
        GRANT DELETE ON nt_tick_heartbeats TO ralph;
        GRANT SELECT, INSERT ON telemetry_archive.nt_account_snapshots TO ralph;
        GRANT SELECT, INSERT ON telemetry_archive.nt_tick_heartbeats TO ralph;
        GRANT SELECT, INSERT ON telemetry_archive_runs TO ralph;
        GRANT USAGE, SELECT ON SEQUENCE telemetry_archive_runs_id_seq TO ralph;
        GRANT SELECT ON nt_account_snapshots_all TO ralph;
        GRANT SELECT ON nt_tick_heartbeats_all TO ralph;
        GRANT EXECUTE ON FUNCTION telemetry_restore_account_snapshots(bigint[]) TO ralph;
        GRANT EXECUTE ON FUNCTION telemetry_restore_tick_heartbeats(bigint[]) TO ralph;
        GRANT USAGE ON SCHEMA telemetry_archive TO ralph;
    END IF;
END $$;

-- ── Structural self-verify (fail LOUD) ──────────────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='nt_latest_account_snapshots') THEN
        RAISE EXCEPTION 'migrate_1705: nt_latest_account_snapshots missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='nt_latest_tick_heartbeats') THEN
        RAISE EXCEPTION 'migrate_1705: nt_latest_tick_heartbeats missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='telemetry_archive' AND table_name='nt_account_snapshots') THEN
        RAISE EXCEPTION 'migrate_1705: telemetry_archive.nt_account_snapshots missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='telemetry_archive' AND table_name='nt_tick_heartbeats') THEN
        RAISE EXCEPTION 'migrate_1705: telemetry_archive.nt_tick_heartbeats missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='telemetry_archive_runs') THEN
        RAISE EXCEPTION 'migrate_1705: telemetry_archive_runs missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_views WHERE schemaname='public' AND viewname='nt_account_snapshots_all') THEN
        RAISE EXCEPTION 'migrate_1705: nt_account_snapshots_all missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_views WHERE schemaname='public' AND viewname='nt_tick_heartbeats_all') THEN
        RAISE EXCEPTION 'migrate_1705: nt_tick_heartbeats_all missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='nt_latest_account_snapshots_upsert') THEN
        RAISE EXCEPTION 'migrate_1705: nt_latest_account_snapshots_upsert missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='telemetry_restore_account_snapshots') THEN
        RAISE EXCEPTION 'migrate_1705: telemetry_restore_account_snapshots missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='telemetry_restore_tick_heartbeats') THEN
        RAISE EXCEPTION 'migrate_1705: telemetry_restore_tick_heartbeats missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='trg_nt_latest_account_snapshots') THEN
        RAISE EXCEPTION 'migrate_1705: trg_nt_latest_account_snapshots missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='trg_nt_latest_tick_heartbeats') THEN
        RAISE EXCEPTION 'migrate_1705: trg_nt_latest_tick_heartbeats missing';
    END IF;
    -- Confirm we did not create/replace winner_score_history as part of this file
    -- beyond COMMENT ON TABLE (table must already exist in prod; in hermetic
    -- tests the fixture creates it first).
END $$;

COMMIT;
