-- Issue #196 — Pull silver from prop deployment
--
-- Cross-broker entry-slippage on SI between CrossTrade sim and Rithmic PA is
-- structural (median 35.5 ticks, P95 130.5 ticks). No SL width fits inside
-- Bulenox 50K DLL while absorbing slippage. See:
-- - docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md
-- - GitHub issue #196
--
-- Idempotent — safe to re-run. Each UPDATE has both:
--   (a) An idempotency guard (`AND <field> != <new_value>`) so re-runs are no-ops
--   (b) A first-run row-count assertion that distinguishes "already done" from
--       "row doesn't exist" — a typo'd id would otherwise silently no-op.
-- Executes inside a transaction.
--
-- Apply on dora as:
--   ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -' < scripts/migrate_2026-05-07_pull-silver-deployment.sql
--
-- PRECONDITION: live_positions for live_strategy_id=92 must all be CLOSED
-- (closed_at IS NOT NULL). If a position is open, flatten via the executor's
-- normal session-end flatten before applying — never disable a strategy with
-- an open position, the executor will stop monitoring it and the position
-- becomes orphaned.

BEGIN;

-- Safety check: refuse to disable s92 if a position is still open.
DO $$
DECLARE
    open_count INT;
BEGIN
    SELECT COUNT(*) INTO open_count
    FROM live_positions
    WHERE live_strategy_id = 92 AND closed_at IS NULL;

    IF open_count > 0 THEN
        RAISE EXCEPTION 'REFUSING: live_strategy_id=92 has % open position(s). Flatten before applying this migration.', open_count;
    END IF;
END $$;

-- 1. Stop discovery from generating new SI strategies.
DO $$
DECLARE
    rows INT;
BEGIN
    UPDATE instruments
       SET active = false,
           updated_at = NOW()
     WHERE id = 'SI.v.0'
       AND active = true;
    GET DIAGNOSTICS rows = ROW_COUNT;

    IF rows = 0 THEN
        IF NOT EXISTS (SELECT 1 FROM instruments WHERE id = 'SI.v.0') THEN
            RAISE EXCEPTION 'instruments.id=SI.v.0 does not exist — typo or wrong env';
        END IF;
        RAISE NOTICE 'instruments.id=SI.v.0 already inactive (idempotent re-run)';
    END IF;
END $$;

-- 2. Stop live signal flow on the only deployed SI strategy (Crimson Defender).
DO $$
DECLARE
    rows INT;
BEGIN
    UPDATE live_strategies
       SET is_enabled = false,
           updated_at = NOW()
     WHERE id = 92
       AND is_enabled = true;
    GET DIAGNOSTICS rows = ROW_COUNT;

    IF rows = 0 THEN
        IF NOT EXISTS (SELECT 1 FROM live_strategies WHERE id = 92) THEN
            RAISE EXCEPTION 'live_strategies.id=92 does not exist — typo or wrong env';
        END IF;
        RAISE NOTICE 'live_strategies.id=92 already disabled (idempotent re-run)';
    END IF;
END $$;

-- 3. Detach Bulenox PA follower from copy-trade replication.
DO $$
DECLARE
    rows INT;
BEGIN
    UPDATE prop_farm_accounts
       SET status = 'closed',
           notes = COALESCE(notes, '') || E'\n[2026-05-07 issue #196] Detached from s92 (Crimson Defender SI). Cross-broker slippage on Bulenox/Rithmic structurally incompatible with any tight-SL silver strategy. See docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md.',
           updated_at = NOW()
     WHERE id = 12
       AND account_name = 'BX-M103090052061'
       AND status != 'closed';
    GET DIAGNOSTICS rows = ROW_COUNT;

    IF rows = 0 THEN
        IF NOT EXISTS (
            SELECT 1 FROM prop_farm_accounts
             WHERE id = 12 AND account_name = 'BX-M103090052061'
        ) THEN
            RAISE EXCEPTION 'prop_farm_accounts.id=12 with account_name=BX-M103090052061 does not exist — typo or wrong env';
        END IF;
        RAISE NOTICE 'prop_farm_accounts.id=12 already closed (idempotent re-run)';
    END IF;
END $$;

-- Verification block (read-only, prints affected rows).
SELECT 'instruments after' AS check_label, id, active
  FROM instruments
 WHERE id IN ('SI.v.0','SIL.v.0');

SELECT 'live_strategies after' AS check_label, id, winner_id, is_enabled
  FROM live_strategies
 WHERE id = 92;

SELECT 'prop_farm_accounts after' AS check_label, id, account_name, firm, status
  FROM prop_farm_accounts
 WHERE id = 12;

COMMIT;
