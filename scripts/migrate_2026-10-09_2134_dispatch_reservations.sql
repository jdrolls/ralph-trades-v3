-- Issue #2134 — durable pre-dispatch reservations for CrossTrade entries.
--
-- execution_intents rows are persisted asynchronously AFTER the post-dispatch
-- live_orders row exists, and the shadow writer may drop them (saturation,
-- timeout, crash). The #2113 native-rejection linker therefore could not prove
-- that a co-tenant on a SHARED seat had no in-flight dispatch, and refused every
-- shared seat (2026-10-08: 8 of 21 stuck entries needed a manual clear).
--
-- The live executor now INSERTs one row here synchronously, bounded by the
-- PRE_SEND statement/lock timeouts, immediately before every CrossTrade ENTRY
-- webhook (each dispatch attempt), and BLOCKS the dispatch if the write fails —
-- the same contract as the pre-send unconfirmed-entry quarantine gate. A row
-- here is therefore proof that a dispatch MAY have happened; the absence of a
-- row in a window served by a reservation-enforcing dispatcher is proof that no
-- executor entry dispatch happened on that account in that window.
--
-- `resolved_contract` is the dated NT contract computed at write time by the
-- production resolver (ct_trader._instrument_for_nt + canonical_nt_contract).
-- execution_intents.canonical_contract keeps the continuous id unchanged.
--
-- Dispatcher lease (Sol round 1, F1): every reservation-enforcing executor
-- process registers one execution_dispatchers row at startup (before any
-- dispatch) and appends an execution_dispatcher_heartbeats row about every
-- 30s. The executor refuses to reserve (so blocks entries) while unregistered
-- or when its last successful heartbeat is older than 90s. The linker only
-- links a shared seat when the reservation's dispatcher has continuous
-- heartbeats across the whole co-tenant span and NO other registered
-- dispatcher was alive in that span.
--
-- Append-only by contract: the ralph service role gets SELECT + INSERT on the
-- reservation and heartbeat tables, and SELECT + INSERT + UPDATE(heartbeat_at)
-- on execution_dispatchers. No FK to execution_intents (that row may never be
-- persisted) nor to live_strategies / execution_dispatchers (a FK row lock
-- could stall the pre-send write); the linker verifies the dispatcher row.
--
-- Additive and idempotent: re-running leaves the existing table and rows intact.
-- Apply as postgres BEFORE deploying the executor (the executor blocks entries
-- when this table is missing).

\set ON_ERROR_STOP on

BEGIN;

DO $$
BEGIN
    IF to_regclass('execution_intents') IS NULL THEN
        RAISE EXCEPTION '#2134 refused — execution_intents is missing';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS execution_dispatchers (
    id                    UUID        NOT NULL,
    host                  TEXT        NOT NULL,
    pid                   INTEGER     NOT NULL,
    started_at            TIMESTAMPTZ NOT NULL,
    registered_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    enforces_reservations BOOLEAN     NOT NULL DEFAULT TRUE,
    CONSTRAINT execution_dispatchers_pkey PRIMARY KEY (id),
    CONSTRAINT execution_dispatchers_host_present CHECK (btrim(host) <> ''),
    CONSTRAINT execution_dispatchers_start_order CHECK (started_at <= registered_at)
);

COMMENT ON TABLE execution_dispatchers IS
  '#2134: one row per reservation-enforcing executor process (dispatcher lease).';

CREATE INDEX IF NOT EXISTS execution_dispatchers_heartbeat_idx
    ON execution_dispatchers (heartbeat_at);

CREATE TABLE IF NOT EXISTS execution_dispatcher_heartbeats (
    dispatcher_id UUID        NOT NULL,
    beat_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT execution_dispatcher_heartbeats_pkey PRIMARY KEY (dispatcher_id, beat_at)
);

COMMENT ON TABLE execution_dispatcher_heartbeats IS
  '#2134: append-only ~30s heartbeats; continuity proves one live dispatcher.';

CREATE INDEX IF NOT EXISTS execution_dispatcher_heartbeats_time_idx
    ON execution_dispatcher_heartbeats (beat_at);

CREATE TABLE IF NOT EXISTS execution_dispatch_reservations (
    id                    UUID        NOT NULL,
    execution_intent_id   UUID,
    live_strategy_id      INTEGER     NOT NULL,
    source_account        TEXT        NOT NULL,
    canonical_contract    TEXT        NOT NULL,
    resolved_contract     TEXT,
    requested_action      TEXT        NOT NULL,
    requested_quantity    INTEGER     NOT NULL,
    dispatch_attempt      INTEGER     NOT NULL,
    dispatcher_started_at TIMESTAMPTZ NOT NULL,
    dispatcher_pid        INTEGER,
    dispatcher_id         UUID        NOT NULL,
    reserved_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT execution_dispatch_reservations_pkey PRIMARY KEY (id),
    CONSTRAINT execution_dispatch_reservations_account_present
        CHECK (btrim(source_account) <> ''),
    CONSTRAINT execution_dispatch_reservations_contract_present
        CHECK (btrim(canonical_contract) <> ''),
    CONSTRAINT execution_dispatch_reservations_action_known
        CHECK (requested_action IN ('Buy', 'Sell')),
    CONSTRAINT execution_dispatch_reservations_quantity_positive
        CHECK (requested_quantity > 0),
    CONSTRAINT execution_dispatch_reservations_attempt_positive
        CHECK (dispatch_attempt > 0),
    CONSTRAINT execution_dispatch_reservations_epoch_order
        CHECK (dispatcher_started_at <= reserved_at)
);

COMMENT ON TABLE execution_dispatch_reservations IS
  '#2134: append-only, written synchronously BEFORE each CrossTrade entry webhook; '
  'a failed write blocks the dispatch. Lets the #2113 linker prove shared-seat '
  'co-tenants had no in-flight entry dispatch.';
COMMENT ON COLUMN execution_dispatch_reservations.resolved_contract IS
  'Dated NT contract (ROOT MM-YY) resolved at write time; NULL when resolution failed.';
COMMENT ON COLUMN execution_dispatch_reservations.dispatcher_started_at IS
  'Executor process start: the reservation-enforcement epoch for this dispatcher.';

-- Co-tenant activity scans: account + time.
CREATE INDEX IF NOT EXISTS execution_dispatch_reservations_account_time_idx
    ON execution_dispatch_reservations (lower(btrim(source_account)), reserved_at);
-- Per-intent lookups (linker + finality contract preference).
CREATE INDEX IF NOT EXISTS execution_dispatch_reservations_intent_idx
    ON execution_dispatch_reservations (execution_intent_id)
    WHERE execution_intent_id IS NOT NULL;
-- Unreserved-sender and quarantined-co-tenant attribution (by strategy).
CREATE INDEX IF NOT EXISTS execution_dispatch_reservations_strategy_time_idx
    ON execution_dispatch_reservations (live_strategy_id, reserved_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT, INSERT ON execution_dispatch_reservations TO ralph;
        GRANT SELECT, INSERT ON execution_dispatcher_heartbeats TO ralph;
        GRANT SELECT, INSERT ON execution_dispatchers TO ralph;
        GRANT UPDATE (heartbeat_at) ON execution_dispatchers TO ralph;
    END IF;
END $$;

COMMIT;
