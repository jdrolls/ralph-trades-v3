-- 2026-07-04 — issue #571 Ask #2 (stale-fill PREVENTION, NT data-health)
-- Add nt_tick_heartbeats: a per-instrument market-data liveness heartbeat from
-- the NinjaTrader sim-master, so the executor can detect a FROZEN NT feed BEFORE
-- a stale fill is booked.
--
-- Problem (2026-06-10 / 2026-06-11 incidents): the NT master's market-data feed
-- for GC froze (~14:02→15:01) while the broker kept trading, so fills returned a
-- stale frozen price. #564's round-trip detector flags the SYMPTOM after booking,
-- and a corrupted booking can even blind it (#577). Prevention needs a signal the
-- corrupted booking can't mask: the NT tick CLOCK per instrument.
--
-- Wiring (sibling diffs in this PR):
--   - RalphTickHeartbeatExporter.cs (new NT addon, sibling of RalphFillsExporter.cs)
--     subscribes to Level-1 market data for the instruments it sees traded and POSTs
--     {instrument, last_tick_utc, tick_count, source} every ~15s to /tick_heartbeat
--     on ralph-nt-webhook (same Bearer secret as /fills).
--   - server.py /tick_heartbeat inserts here.
--   - engine/src/live/stale_tick_detector.py + executor _check_stale_ticks() read the
--     latest row per instrument and compare the NT tick age against the executor's
--     OWN live IBKR bar freshness — firing an observe-only stale_tick_suspect alarm
--     when NT is frozen while IBKR is live. Entry-gating is a deferred follow-up.
--
-- Shape: a time-series append log (like nt_account_snapshots), NOT deduped — the
-- consumer reads DISTINCT ON (instrument) ... ORDER BY last_tick_utc DESC within a
-- short recent window, so every heartbeat is a fresh liveness sample. Forward-
-- looking: no historical data; the series accumulates going forward.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, CREATE INDEX IF NOT EXISTS. Structural
-- self-verify at the end RAISEs (never silently no-ops) if the table/indexes did
-- not land — a money-path migration must fail LOUD, not COMMIT a bad install.

BEGIN;

CREATE TABLE IF NOT EXISTS nt_tick_heartbeats (
    id             BIGSERIAL PRIMARY KEY,
    -- NT instrument as reported by the addon: FullName ("GC 06-26") or bare root
    -- ("GC"). The consumer normalizes to a root symbol for the join, so either
    -- form is accepted.
    instrument     VARCHAR(100)             NOT NULL,
    -- The instant of the most recent market-data tick the NT master received for
    -- this instrument. This is the liveness clock the detector compares against.
    last_tick_utc  TIMESTAMP WITH TIME ZONE NOT NULL,
    -- Optional: ticks observed since the previous heartbeat (0 => feed quiet this
    -- window; the freeze signal is last_tick_utc age, not this count).
    tick_count     BIGINT,
    -- Provenance of the heartbeat (e.g. "nt_marketdata").
    source         VARCHAR(40),
    raw_json       JSONB,
    received_at    TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Latest-per-instrument read: DISTINCT ON (instrument) ORDER BY instrument,
-- last_tick_utc DESC. Bounded by a recent received_at window in the consumer.
CREATE INDEX IF NOT EXISTS idx_nt_tick_heartbeats_instr_time
    ON nt_tick_heartbeats (instrument, last_tick_utc DESC);

-- Recent-window scan bound + ops troubleshooting ("what arrived in the last N min").
CREATE INDEX IF NOT EXISTS idx_nt_tick_heartbeats_received
    ON nt_tick_heartbeats (received_at DESC);

-- ── Structural self-verify (fail LOUD, not silent). ──────────────────────────
-- A money-path migration's DO-block verify checks STRUCTURE (catalog presence)
-- and RAISEs on a bad install; it does NOT INSERT business rows (a real write
-- could abort the apply on an unrelated constraint). Behavioural assertions live
-- in the pytest harness.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'nt_tick_heartbeats'
    ) THEN
        RAISE EXCEPTION 'migrate_nt_tick_heartbeats: table nt_tick_heartbeats missing after apply';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE tablename = 'nt_tick_heartbeats'
          AND indexname = 'idx_nt_tick_heartbeats_instr_time'
    ) THEN
        RAISE EXCEPTION 'migrate_nt_tick_heartbeats: idx_nt_tick_heartbeats_instr_time missing after apply';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE tablename = 'nt_tick_heartbeats'
          AND indexname = 'idx_nt_tick_heartbeats_received'
    ) THEN
        RAISE EXCEPTION 'migrate_nt_tick_heartbeats: idx_nt_tick_heartbeats_received missing after apply';
    END IF;
END $$;

COMMIT;
