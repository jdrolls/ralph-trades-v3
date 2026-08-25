\set ON_ERROR_STOP on

-- #1401: permanently retire exactly live_strategies.id=321.
--
-- This is deliberately a one-row safety migration, not a seat-management
-- framework. It fails closed if the observed rejected, flat, paper-safe seat
-- identity has changed. Reapplying it performs the same safety checks and
-- proves the exact row remains disabled without writing anything.

BEGIN;

-- Keep an in-transaction value snapshot so this migration can prove it did not
-- touch any collateral live_strategies row and changed only the permitted
-- fields on 321. ON COMMIT DROP keeps this verification aid ephemeral.
CREATE TEMP TABLE _1401_live_strategies_before ON COMMIT DROP AS
SELECT id, to_jsonb(ls) AS row_state
FROM live_strategies AS ls;

DO $$
DECLARE
    expected_winner_id CONSTANT uuid := 'bdb3d773-5a5f-47b3-a5c9-5a48b588b4ea';
    target live_strategies%ROWTYPE;
    winner_edge_status text;
    locked_sim_account_id integer;
    prohibited_prop_status text;
    open_position_id integer;
    before_state jsonb;
    after_state jsonb;
    affected_rows integer;
    unexpected_row_changes integer;
BEGIN
    -- The target lock is intentionally first: no concurrent seat writer may
    -- race the identity checks and the guarded update below.
    SELECT ls.*
      INTO target
      FROM live_strategies AS ls
     WHERE ls.id = 321
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION '#1401 refused: live_strategies.id=321 is missing';
    END IF;

    IF target.winner_id IS DISTINCT FROM expected_winner_id
       OR target.sim_account_id IS DISTINCT FROM 41
       OR target.role IS DISTINCT FROM 'live' THEN
        RAISE EXCEPTION '#1401 refused: target 321 identity drifted (winner_id %, sim_account_id %, role %)',
            target.winner_id, target.sim_account_id, target.role;
    END IF;

    SELECT w.edge_status
      INTO winner_edge_status
      FROM winners AS w
     WHERE w.id = target.winner_id
     FOR SHARE;

    IF NOT FOUND OR winner_edge_status IS DISTINCT FROM 'edge_rejected' THEN
        RAISE EXCEPTION '#1401 refused: target 321 winner % must exist with edge_status=edge_rejected (observed %)',
            expected_winner_id, winner_edge_status;
    END IF;

    SELECT sa.id
      INTO locked_sim_account_id
      FROM sim_accounts AS sa
     WHERE sa.id = target.sim_account_id
     FOR KEY SHARE;

    IF NOT FOUND OR locked_sim_account_id IS DISTINCT FROM 41 THEN
        RAISE EXCEPTION '#1401 refused: target 321 sim_account_id=41 is missing or changed';
    END IF;

    -- These share locks hold the negative preconditions stable through the
    -- guarded write: an open position or real-account binding cannot appear in
    -- the gap between inspection and update.
    LOCK TABLE live_positions IN SHARE MODE;
    LOCK TABLE prop_farm_accounts IN SHARE MODE;

    SELECT lp.id
      INTO open_position_id
      FROM live_positions AS lp
     WHERE lp.live_strategy_id = target.id
       AND lp.closed_at IS NULL
     LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION '#1401 refused: target 321 has open live_positions.id=%', open_position_id;
    END IF;

    -- A prop_farm_accounts row is permitted only when terminal. The explicit
    -- join is important: no row is not assumed; all real/eval lifecycle links
    -- on sim_account_id=41 are disqualifying.
    SELECT pfa.status
      INTO prohibited_prop_status
      FROM sim_accounts AS sa
      JOIN prop_farm_accounts AS pfa
        ON pfa.sim_account_id = sa.id
     WHERE sa.id = target.sim_account_id
       AND pfa.status = ANY (money_account_statuses())
     ORDER BY pfa.id
     LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION '#1401 refused: target 321 sim_account_id=41 has prohibited prop_farm_accounts.status=%',
            prohibited_prop_status;
    END IF;

    SELECT row_state
      INTO before_state
      FROM _1401_live_strategies_before
     WHERE id = target.id;

    IF NOT FOUND THEN
        RAISE EXCEPTION '#1401 refused: before-state snapshot is missing target 321';
    END IF;

    IF target.is_enabled IS TRUE THEN
        -- Repeat every identity and safety precondition in the write itself.
        -- If any state changed after the lock/check sequence, no row is updated.
        UPDATE live_strategies AS ls
           SET is_enabled = FALSE,
               updated_at = now()
         WHERE ls.id = 321
           AND ls.winner_id = expected_winner_id
           AND ls.sim_account_id = 41
           AND ls.role = 'live'
           AND ls.is_enabled IS TRUE
           AND EXISTS (
               SELECT 1
                 FROM winners AS w
                WHERE w.id = ls.winner_id
                  AND w.edge_status = 'edge_rejected'
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM live_positions AS lp
                WHERE lp.live_strategy_id = ls.id
                  AND lp.closed_at IS NULL
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM sim_accounts AS sa
                 JOIN prop_farm_accounts AS pfa
                   ON pfa.sim_account_id = sa.id
                WHERE sa.id = ls.sim_account_id
                  AND pfa.status = ANY (money_account_statuses())
           );

        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows <> 1 THEN
            RAISE EXCEPTION '#1401 refused: guarded update for target 321 affected % rows; expected exactly 1', affected_rows;
        END IF;

        SELECT to_jsonb(ls)
          INTO after_state
          FROM live_strategies AS ls
         WHERE ls.id = 321;

        IF after_state IS NULL
           OR after_state->'is_enabled' IS DISTINCT FROM 'false'::jsonb
           OR after_state->'updated_at' IS NOT DISTINCT FROM before_state->'updated_at'
           OR (after_state - ARRAY['is_enabled', 'updated_at'])
                IS DISTINCT FROM (before_state - ARRAY['is_enabled', 'updated_at']) THEN
            RAISE EXCEPTION '#1401 invariant failure: target 321 changed fields beyond is_enabled/updated_at';
        END IF;

        SELECT count(*)
          INTO unexpected_row_changes
          FROM _1401_live_strategies_before AS before_row
          FULL JOIN live_strategies AS current_row USING (id)
         WHERE COALESCE(before_row.id, current_row.id) <> 321
           AND (before_row.id IS NULL
                OR current_row.id IS NULL
                OR before_row.row_state IS DISTINCT FROM to_jsonb(current_row));

        IF unexpected_row_changes <> 0 THEN
            RAISE EXCEPTION '#1401 invariant failure: % non-target live_strategies rows changed', unexpected_row_changes;
        END IF;

        RAISE NOTICE '#1401 first apply: updated exactly 1 row (live_strategies.id=321); only is_enabled and updated_at changed';
    ELSIF target.is_enabled IS FALSE THEN
        -- A rerun is a verification-only no-op. Identity/safety checks above are
        -- mandatory, so a wrong or newly unsafe disabled row cannot pass silently.
        SELECT count(*)
          INTO unexpected_row_changes
          FROM _1401_live_strategies_before AS before_row
          FULL JOIN live_strategies AS current_row USING (id)
         WHERE before_row.id IS NULL
            OR current_row.id IS NULL
            OR before_row.row_state IS DISTINCT FROM to_jsonb(current_row);

        IF unexpected_row_changes <> 0 THEN
            RAISE EXCEPTION '#1401 invariant failure: reapply observed % unexpected live_strategies changes', unexpected_row_changes;
        END IF;

        RAISE NOTICE '#1401 reapply: exact target remains safely disabled; no rows changed';
    ELSE
        RAISE EXCEPTION '#1401 refused: target 321 is_enabled must be true for first apply or false for verified reapply';
    END IF;
END $$;

COMMIT;
