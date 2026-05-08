-- Issue #196 — Pull silver from prop deployment
--
-- Cross-broker entry-slippage on SI between CrossTrade sim and Rithmic PA is
-- structural (median 35.5 ticks, P95 130.5 ticks). No SL width fits inside
-- Bulenox 50K DLL while absorbing slippage. See:
-- - docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md
-- - GitHub issue #196
--
-- Idempotent — safe to re-run. Executes inside a transaction.
-- Apply on dora as: ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -' < scripts/migrate_2026-05-07_pull-silver-deployment.sql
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
UPDATE instruments
   SET active = false,
       updated_at = NOW()
 WHERE id = 'SI.v.0'
   AND active = true;

-- 2. Stop live signal flow on the only deployed SI strategy (Crimson Defender).
UPDATE live_strategies
   SET is_enabled = false,
       updated_at = NOW()
 WHERE id = 92
   AND is_enabled = true;

-- 3. Detach Bulenox PA follower from copy-trade replication.
UPDATE prop_farm_accounts
   SET status = 'closed',
       notes = COALESCE(notes, '') || E'\n[2026-05-07 issue #196] Detached from s92 (Crimson Defender SI). Cross-broker slippage on Bulenox/Rithmic structurally incompatible with any tight-SL silver strategy. See docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md.',
       updated_at = NOW()
 WHERE id = 12
   AND account_name = 'BX-M103090052061'
   AND status != 'closed';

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
