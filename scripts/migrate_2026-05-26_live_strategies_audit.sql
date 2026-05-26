-- Issue #375 — Sunday 2026-05-25 mass-disable forensic trail
--
-- On Sunday 2026-05-25 at 13:34:05.388754 UTC, 43 `live_strategies` rows
-- simultaneously flipped to is_enabled=false in a single SQL UPDATE (all 43
-- share the exact microsecond `updated_at` timestamp). The rows spanned
-- BOTH roles (6 role='live' + 37 role='bench'), proving the update was
-- WHOLESALE (no role filter, no sim_account_id filter).
--
-- Investigation evidence:
--   1. None of refresh_bench.ts / bulk_refresh_winners.py / weekend_winner_refresh.sh
--      / live-trading-check.sh issues an unscoped UPDATE live_strategies — they all
--      filter by id or use ON CONFLICT DO UPDATE per-row.
--   2. eval_threshold_monitor.handle_eval_pass() issues per-strategy disables in a
--      loop but Sunday's runs (13:30:15, 13:35:36) logged passed=0 / refused_open=0.
--   3. journalctl for the executor at 13:34:05 shows ONLY the executor's normal
--      hot-reload loop — no `strategy_disabled` event from src.live.risk (the only
--      automated mass-disable path) for the 43 rows. The lone risk.py disable was
--      at 13:31:15 for strategy_id=138 (PL ORB cliff, expected, isolated).
--   4. Three operator SSH sessions disconnected at 13:33:49, 13:34:05, 13:34:17
--      from 4.17.161.102 — characteristic of `ssh dora '<one-shot-cmd>'` invocations.
--      The 13:34:05 disconnect is the SAME EXACT SECOND as the mass-update.
--
-- Conclusion: this was a manual operator psql UPDATE without a role/sim_account_id
-- filter (an unscoped wipe). There is currently NO server-side audit trail for
-- UPDATE statements on live_strategies, so the actual SQL text is lost.
--
-- This migration installs a row-level audit trigger so any future mass-mutation
-- of live_strategies leaves a permanent forensic record (who, when, how many
-- rows, before/after state). The canary alert script in
-- scripts/canary_live_strategies_mass_change.sh queries this table for the
-- runtime detection layer.
--
-- Apply on dora as:
--   ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -' < scripts/migrate_2026-05-26_live_strategies_audit.sql
--
-- Idempotent — safe to re-run. CREATE TABLE IF NOT EXISTS / CREATE OR REPLACE
-- FUNCTION / DROP TRIGGER IF EXISTS pattern.

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Audit table
-- ─────────────────────────────────────────────────────────────────────────
-- One row per UPDATE/INSERT/DELETE on live_strategies. Captures:
--   - operation: 'UPDATE' | 'INSERT' | 'DELETE'
--   - txid: postgres transaction id (so all rows from the SAME UPDATE share it —
--     this is the primary forensic key — "show me all rows changed in tx X")
--   - session_user: postgres role (e.g. 'ralph')
--   - application_name: connection's application_name (psql sets this from
--     `\set APPLICATION_NAME ...` or PGAPPNAME env; node-postgres sets the
--     library name; refresh_bench.ts sets explicit name via the postgres-js
--     `connection.application_name` field)
--   - client_addr: source IP of the connection (NULL for unix-socket / local)
--   - row_id, winner_id, sim_account_id: snapshot of the affected row's PK + FK
--   - changed_columns: array of column names whose value changed (UPDATE only)
--   - before/after: jsonb dumps of the row pre- and post-mutation
--   - changed_at: NOW() at trigger fire time (sub-microsecond resolution)
CREATE TABLE IF NOT EXISTS live_strategies_audit (
    id              BIGSERIAL PRIMARY KEY,
    operation       TEXT NOT NULL CHECK (operation IN ('UPDATE', 'INSERT', 'DELETE')),
    txid            BIGINT NOT NULL,
    session_user_name TEXT NOT NULL,
    application_name  TEXT,
    client_addr     INET,
    row_id          INTEGER NOT NULL,
    winner_id       UUID,
    sim_account_id  INTEGER,
    changed_columns TEXT[],
    before_state    JSONB,
    after_state     JSONB,
    changed_at      TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
);

-- Forensic queries always start "what happened at time X" or "what changed in tx Y".
CREATE INDEX IF NOT EXISTS idx_live_strategies_audit_changed_at
    ON live_strategies_audit (changed_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_strategies_audit_txid
    ON live_strategies_audit (txid);
CREATE INDEX IF NOT EXISTS idx_live_strategies_audit_row_id
    ON live_strategies_audit (row_id, changed_at DESC);

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Trigger function
-- ─────────────────────────────────────────────────────────────────────────
-- AFTER trigger so we capture the post-mutation state. txid_current() returns
-- the current transaction's xid — every row mutated in the same UPDATE shares
-- it, which is the key insight for forensic clustering.
CREATE OR REPLACE FUNCTION live_strategies_audit_fn() RETURNS TRIGGER AS $$
DECLARE
    changed_cols TEXT[];
    col_name TEXT;
BEGIN
    -- Compute changed columns for UPDATE (NULL for INSERT/DELETE).
    IF TG_OP = 'UPDATE' THEN
        changed_cols := ARRAY[]::TEXT[];
        FOR col_name IN
            SELECT column_name
              FROM information_schema.columns
             WHERE table_name = 'live_strategies' AND table_schema = 'public'
        LOOP
            -- Compare row JSON values; cheap and handles nulls correctly.
            IF (to_jsonb(NEW) -> col_name) IS DISTINCT FROM (to_jsonb(OLD) -> col_name) THEN
                changed_cols := changed_cols || col_name;
            END IF;
        END LOOP;

        -- Skip audit if literally nothing changed (defensive — should not happen
        -- since most callers explicitly set updated_at = NOW()).
        IF cardinality(changed_cols) = 0 THEN
            RETURN NEW;
        END IF;

        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, changed_columns,
            before_state, after_state
        ) VALUES (
            'UPDATE',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            NEW.id,
            NEW.winner_id,
            NEW.sim_account_id,
            changed_cols,
            to_jsonb(OLD),
            to_jsonb(NEW)
        );
        RETURN NEW;

    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, after_state
        ) VALUES (
            'INSERT',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            NEW.id,
            NEW.winner_id,
            NEW.sim_account_id,
            to_jsonb(NEW)
        );
        RETURN NEW;

    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO live_strategies_audit (
            operation, txid, session_user_name, application_name, client_addr,
            row_id, winner_id, sim_account_id, before_state
        ) VALUES (
            'DELETE',
            txid_current(),
            session_user,
            current_setting('application_name', true),
            inet_client_addr(),
            OLD.id,
            OLD.winner_id,
            OLD.sim_account_id,
            to_jsonb(OLD)
        );
        RETURN OLD;
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Triggers (AFTER, FOR EACH ROW)
-- ─────────────────────────────────────────────────────────────────────────
DROP TRIGGER IF EXISTS trg_live_strategies_audit_upd ON live_strategies;
DROP TRIGGER IF EXISTS trg_live_strategies_audit_ins ON live_strategies;
DROP TRIGGER IF EXISTS trg_live_strategies_audit_del ON live_strategies;

CREATE TRIGGER trg_live_strategies_audit_upd
    AFTER UPDATE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_audit_fn();

CREATE TRIGGER trg_live_strategies_audit_ins
    AFTER INSERT ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_audit_fn();

CREATE TRIGGER trg_live_strategies_audit_del
    AFTER DELETE ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION live_strategies_audit_fn();

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Verify
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    trig_count INT;
BEGIN
    SELECT COUNT(*) INTO trig_count
      FROM pg_trigger
     WHERE tgrelid = 'live_strategies'::regclass
       AND tgname IN (
        'trg_live_strategies_audit_upd',
        'trg_live_strategies_audit_ins',
        'trg_live_strategies_audit_del'
       );
    IF trig_count <> 3 THEN
        RAISE EXCEPTION
            'live_strategies_audit migration FAILED — expected 3 triggers, found %',
            trig_count;
    END IF;
    RAISE NOTICE 'live_strategies_audit installed (3 triggers, table + indexes created)';
END $$;

COMMIT;

-- ─────────────────────────────────────────────────────────────────────────
-- Forensic query templates (post-incident)
-- ─────────────────────────────────────────────────────────────────────────
--
-- "Show me every UPDATE in the last 7 days that touched > 10 rows in one tx":
--   SELECT txid, MIN(changed_at), COUNT(*), session_user_name,
--          application_name, client_addr, array_agg(DISTINCT changed_columns)
--     FROM live_strategies_audit
--    WHERE changed_at >= NOW() - INTERVAL '7 days' AND operation = 'UPDATE'
--    GROUP BY txid, session_user_name, application_name, client_addr
--   HAVING COUNT(*) > 10
--    ORDER BY MIN(changed_at) DESC;
--
-- "Reconstruct the 13:34:05 mass-disable (would have shown txid + caller IP)":
--   SELECT * FROM live_strategies_audit
--    WHERE changed_at BETWEEN '2026-05-25 13:34:00' AND '2026-05-25 13:34:10'
--    ORDER BY id;
--
-- "Show every disable on strategy_id=138 (audit one row's history)":
--   SELECT changed_at, operation, session_user_name, application_name,
--          client_addr, changed_columns, before_state->>'is_enabled' AS was,
--          after_state->>'is_enabled' AS now
--     FROM live_strategies_audit
--    WHERE row_id = 138
--    ORDER BY changed_at DESC;
