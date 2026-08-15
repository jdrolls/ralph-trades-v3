-- 2026-08-13 — issue #1590 ISC-18 (provider attribution)
-- Add provider column to nt_tick_heartbeats so heartbeat evidence identifies
-- the data source (IBKR, Rithmic, Provider31, etc.) rather than only the
-- generic "nt_marketdata" source field.
--
-- The provider field is optional — older NT addon versions that don't send it
-- will store NULL, preserving backward compatibility. The existing source field
-- is unchanged.
--
-- Idempotent: ALTER TABLE ADD COLUMN IF NOT EXISTS. Structural self-verify at
-- the end RAISEs if the column did not land.

BEGIN;

ALTER TABLE nt_tick_heartbeats
    ADD COLUMN IF NOT EXISTS provider VARCHAR(40);

-- ── Structural self-verify (fail LOUD, not silent). ──────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'nt_tick_heartbeats'
          AND column_name = 'provider'
    ) THEN
        RAISE EXCEPTION 'migrate_2026-08-13_nt_tick_heartbeats_provider: column provider missing after apply';
    END IF;
END $$;

COMMIT;
