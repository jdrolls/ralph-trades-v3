-- Issue #2114 — verdict provenance follows the physical bench seat after row-role promotion;
-- adds the only sanctioned contract scaling path: flat-only, firm-limited, and audited.
-- Re-runnable: definitions replace/upsert; no production data is mutated during install.

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Structural preflight — refuse to install a partial fix.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('verification_grant_events') IS NULL THEN
        RAISE EXCEPTION '#2114 refused — verification_grant_events is missing; apply the #1238 migration first';
    END IF;
    IF to_regprocedure('grant_bench_execution_verdict(uuid,integer,numeric,numeric,numeric,text,text,integer)') IS NULL THEN
        RAISE EXCEPTION '#2114 refused — grant_bench_execution_verdict is missing; apply the #1238 migration first';
    END IF;
    IF to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL
       OR to_regclass('sim_accounts') IS NULL
       OR to_regclass('prop_farm_accounts') IS NULL
       OR to_regclass('forward_test_bench') IS NULL
       OR to_regclass('instrument_sl_floor') IS NULL THEN
        RAISE EXCEPTION '#2114 refused — a required table/view is missing';
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Audit columns accept the NULL window they are now allowed to record.
--    Idempotent: DROP NOT NULL on an already-nullable column is a no-op.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE verification_grant_events ALTER COLUMN session_start DROP NOT NULL;
ALTER TABLE verification_grant_events ALTER COLUMN session_end   DROP NOT NULL;

-- ─────────────────────────────────────────────────────────────────────────
-- 3. grant_bench_execution_verdict() — #1238 body, session check corrected.
-- ─────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION grant_bench_execution_verdict(
    p_winner_id              UUID,
    p_target_sim_account_id  INTEGER,
    p_contract_size          NUMERIC,
    p_daily_loss_limit       NUMERIC,
    p_max_drawdown           NUMERIC,
    p_actor                  TEXT,
    p_reason                 TEXT,
    p_max_verdict_age_days   INTEGER DEFAULT 30
) RETURNS TABLE(live_strategy_id INTEGER, granted BOOLEAN, detail TEXT) AS $$
DECLARE
    v_instrument_id       TEXT;
    v_parameters          JSONB;
    v_sl_ticks            NUMERIC;
    v_min_sl_ticks        NUMERIC;
    v_source              RECORD;
    v_target_id           INTEGER;
    v_window_detail       TEXT;
BEGIN
    -- Same lock as promotion: a grant cannot race a deploy or another grant.
    PERFORM pg_advisory_xact_lock(1163218053);

    IF NULLIF(trim(p_actor), '') IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: actor must be non-empty';
    END IF;
    IF NULLIF(trim(p_reason), '') IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: reason must be non-empty';
    END IF;
    IF p_contract_size IS DISTINCT FROM 1::NUMERIC THEN
        RAISE EXCEPTION 'verdict-grant refused: p_contract_size must be exactly 1; scaling is a post-clean-week manual step';
    END IF;
    IF p_daily_loss_limit IS NULL OR p_daily_loss_limit <= 0 THEN
        RAISE EXCEPTION 'verdict-grant refused: p_daily_loss_limit must be non-NULL and > 0';
    END IF;
    IF p_max_drawdown IS NULL OR p_max_drawdown <= 0 THEN
        RAISE EXCEPTION 'verdict-grant refused: p_max_drawdown must be non-NULL and > 0';
    END IF;

    SELECT w.instrument_id, w.parameters
      INTO v_instrument_id, v_parameters
      FROM winners w
     WHERE w.id = p_winner_id
       AND w.edge_status = 'edge_validated';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'verdict-grant refused: winner must exist with edge_status=edge_validated';
    END IF;

    IF jsonb_typeof(v_parameters -> 'sl_ticks') IS DISTINCT FROM 'number' THEN
        RAISE EXCEPTION 'verdict-grant refused: winner sl_ticks is missing or non-numeric (stop-loss floor is fail-closed)';
    END IF;
    v_sl_ticks := (v_parameters ->> 'sl_ticks')::NUMERIC;
    SELECT f.min_sl_ticks
      INTO v_min_sl_ticks
      FROM instrument_sl_floor f
     WHERE f.instrument_id = v_instrument_id;
    IF NOT FOUND OR v_min_sl_ticks IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: instrument stop-loss floor is missing (fail-closed)';
    END IF;
    IF v_sl_ticks < v_min_sl_ticks THEN
        RAISE EXCEPTION 'verdict-grant refused: winner sl_ticks is below its instrument stop-loss floor';
    END IF;

    -- The latest verified bench row is the only verdict that may supply provenance.
    SELECT ls.id, ls.sim_account_id, ls.execution_verified_at, ls.entry_timing_mode,
           ls.session_start, ls.session_end
      INTO v_source
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.winner_id = p_winner_id
       AND sa.role = 'bench'
       AND ls.execution_status = 'execution_verified'
     ORDER BY ls.execution_verified_at DESC
     LIMIT 1
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'verdict-grant refused: no bench-seat execution_verified verdict for winner';
    END IF;

    IF p_max_verdict_age_days IS NULL
       OR v_source.execution_verified_at < now() - make_interval(days => p_max_verdict_age_days) THEN
        RAISE EXCEPTION 'verdict-grant refused: stale verdict — re-verify on bench first';
    END IF;

    -- #1304: NULL/NULL is the executor's default window (RTH 09:30-16:00 ET via
    -- get_session_config), not an incomplete one, and is copied forward verbatim so the
    -- granted seat resolves its window exactly as the bench seat that earned the verdict
    -- did (#593 executor-mirror invariant). A HALF-OPEN window is corruption, not a
    -- default: neither the executor nor the verifier can resolve one bound, so refuse.
    IF (v_source.session_start IS NULL) <> (v_source.session_end IS NULL) THEN
        RAISE EXCEPTION 'verdict-grant refused: source verdict has a half-open session window (exactly one of session_start/session_end is NULL)';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM sim_accounts sa
         WHERE sa.id = p_target_sim_account_id AND sa.role = 'copy_master'
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target sim account must be a copy_master firm seat';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM prop_farm_accounts pfa
         WHERE pfa.sim_account_id = p_target_sim_account_id
           AND pfa.status NOT IN ('blown', 'closed')
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target firm seat is missing or blown/closed';
    END IF;
    IF EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.sim_account_id = p_target_sim_account_id AND ls.is_enabled = TRUE
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: target firm seat already has an enabled strategy';
    END IF;
    IF EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.winner_id = p_winner_id
           AND ls.sim_account_id = p_target_sim_account_id
    ) THEN
        RAISE EXCEPTION 'verdict-grant refused: a row already exists for this winner and target seat; existing-row state transitions are out of scope';
    END IF;

    INSERT INTO live_strategies (
        winner_id, sim_account_id, is_enabled, role, execution_status,
        execution_verified_at, inherited_status, max_positions, trading_days,
        entry_timing_mode, contract_size, daily_loss_limit, max_drawdown,
        verification_pin, session_start, session_end, created_at, updated_at
    ) VALUES (
        p_winner_id, p_target_sim_account_id, FALSE, 'live', 'execution_verified',
        v_source.execution_verified_at, 'granted_from_bench', 1, 'Mon,Tue,Wed,Thu,Fri',
        v_source.entry_timing_mode, p_contract_size, p_daily_loss_limit, p_max_drawdown,
        FALSE, v_source.session_start, v_source.session_end, now(), now()
    ) RETURNING id INTO v_target_id;

    -- LATERAL LEFT JOIN preserves one audit row even when no bench telemetry row exists.
    INSERT INTO verification_grant_events (
        target_live_strategy_id, source_live_strategy_id, winner_id,
        source_sim_account_id, target_sim_account_id, source_verified_at,
        source_bench_status, source_sim_trade_count, contract_size,
        daily_loss_limit, max_drawdown, session_start, session_end, actor, reason
    )
    SELECT v_target_id, v_source.id, p_winner_id,
           v_source.sim_account_id, p_target_sim_account_id, v_source.execution_verified_at,
           ftb.status, ftb.sim_trade_count, p_contract_size,
           p_daily_loss_limit, p_max_drawdown, v_source.session_start, v_source.session_end,
           trim(p_actor), trim(p_reason)
      FROM (SELECT 1) AS grant_row
      LEFT JOIN LATERAL (
          SELECT f.status, f.sim_trade_count
            FROM forward_test_bench f
           WHERE f.winner_id = p_winner_id
             AND f.sim_account_id = v_source.sim_account_id
           LIMIT 1
      ) AS ftb ON TRUE;

    -- #1304: an untreated NULL rendered as an empty string ("session -"). Name the default.
    v_window_detail := CASE
        WHEN v_source.session_start IS NULL
            THEN 'NULL/NULL (executor default RTH 09:30-16:00 ET)'
        ELSE format('%s-%s', v_source.session_start, v_source.session_end)
    END;

    live_strategy_id := v_target_id;
    granted := TRUE;
    detail := format('granted from bench row %s on seat %s, verified %s, session %s',
                     v_source.id, v_source.sim_account_id, v_source.execution_verified_at,
                     v_window_detail);
    RETURN NEXT;
END;
$$ LANGUAGE plpgsql;


-- #2114: firm limits are a DB enforcement mirror of engine/src/core/firm_configs.py.
CREATE TABLE IF NOT EXISTS firm_contract_limits (
    firm TEXT NOT NULL,
    account_size INTEGER NOT NULL,
    eval_max_contracts INTEGER NOT NULL CHECK (eval_max_contracts > 0),
    pa_max_contracts INTEGER NOT NULL CHECK (pa_max_contracts > 0),
    source TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (firm, account_size)
);

INSERT INTO firm_contract_limits (firm, account_size, eval_max_contracts, pa_max_contracts, source)
VALUES
 ('apex',25000,4,2,'engine/src/core/firm_configs.py'),
 ('apex',50000,6,4,'engine/src/core/firm_configs.py'),
 ('apex',100000,8,6,'engine/src/core/firm_configs.py'),
 ('apex',150000,12,9,'engine/src/core/firm_configs.py'),
 ('tradeify',50000,4,4,'engine/src/core/firm_configs.py'),
 ('tradeify',100000,8,8,'engine/src/core/firm_configs.py'),
 ('bulenox',50000,6,6,'engine/src/core/firm_configs.py'),
 ('bulenox',100000,10,10,'engine/src/core/firm_configs.py'),
 ('mffu',50000,5,5,'engine/src/core/firm_configs.py'),
 ('lucid',50000,4,4,'engine/src/core/firm_configs.py'),
 ('lucid',100000,6,6,'engine/src/core/firm_configs.py'),
 ('blusky',50000,4,4,'engine/src/core/firm_configs.py'),
 ('blusky',100000,8,8,'engine/src/core/firm_configs.py'),
 ('goat',50000,5,5,'engine/src/core/firm_configs.py'),
 ('goat',100000,10,10,'engine/src/core/firm_configs.py'),
 ('tradeday',50000,5,5,'engine/src/core/firm_configs.py'),
 ('tradeday',100000,10,10,'engine/src/core/firm_configs.py'),
 ('blueguardian',50000,3,3,'engine/src/core/firm_configs.py'),
 ('blueguardian',100000,6,6,'engine/src/core/firm_configs.py')
ON CONFLICT (firm, account_size) DO UPDATE SET
 eval_max_contracts = EXCLUDED.eval_max_contracts,
 pa_max_contracts = EXCLUDED.pa_max_contracts,
 source = EXCLUDED.source,
 updated_at = now()
WHERE firm_contract_limits.eval_max_contracts IS DISTINCT FROM EXCLUDED.eval_max_contracts
   OR firm_contract_limits.pa_max_contracts IS DISTINCT FROM EXCLUDED.pa_max_contracts
   OR firm_contract_limits.source IS DISTINCT FROM EXCLUDED.source;

CREATE TABLE IF NOT EXISTS live_strategy_scale_events (
    id BIGSERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL,
    winner_id UUID NOT NULL,
    sim_account_id INTEGER NOT NULL,
    old_contract_size NUMERIC NOT NULL,
    new_contract_size NUMERIC NOT NULL,
    max_contracts INTEGER NOT NULL,
    prop_account_ids INTEGER[] NOT NULL,
    actor TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION scale_live_strategy(
    p_live_strategy_id INTEGER,
    p_new_contract_size NUMERIC,
    p_actor TEXT,
    p_reason TEXT
) RETURNS TABLE(live_strategy_id INTEGER, old_contract_size NUMERIC,
                new_contract_size NUMERIC, max_contracts INTEGER, scale_event_id BIGINT) AS $$
DECLARE
    v_strategy RECORD;
    v_open_position BOOLEAN;
    v_prop_account_ids INTEGER[];
    v_effective_max INTEGER;
    v_event_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(1163218053);
    IF NULLIF(trim(p_actor), '') IS NULL THEN
        RAISE EXCEPTION 'scale_live_strategy refused — actor must be non-empty';
    END IF;
    IF NULLIF(trim(p_reason), '') IS NULL THEN
        RAISE EXCEPTION 'scale_live_strategy refused — reason must be non-empty';
    END IF;
    SELECT ls.* INTO v_strategy FROM live_strategies ls WHERE ls.id = p_live_strategy_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'scale_live_strategy refused — live strategy % does not exist', p_live_strategy_id;
    END IF;
    IF p_new_contract_size IS NULL OR p_new_contract_size <= 0
       OR p_new_contract_size <> trunc(p_new_contract_size) THEN
        RAISE EXCEPTION 'scale_live_strategy refused — new contract size must be a positive whole number';
    END IF;
    IF p_new_contract_size IS NOT DISTINCT FROM v_strategy.contract_size THEN
        RAISE EXCEPTION 'scale_live_strategy refused — new contract size is unchanged';
    END IF;
    SELECT EXISTS (SELECT 1 FROM live_positions lp
                   WHERE lp.live_strategy_id = v_strategy.id AND lp.closed_at IS NULL)
      INTO v_open_position;
    IF COALESCE(v_strategy.current_position, 0) <> 0 THEN
        RAISE EXCEPTION 'scale_live_strategy refused — seat current_position is not flat';
    END IF;
    -- A NULL current_position is flat only because this authoritative open-position check is false.
    IF v_open_position THEN
        RAISE EXCEPTION 'scale_live_strategy refused — seat has an open live_positions row';
    END IF;
    -- Lock every current account before status filtering so account edits serialize.
    -- An account concurrently re-pointed INTO this seat remains a phantom not covered by
    -- row locks; that residual is acceptable because scaling is a manual operator step.
    PERFORM 1 FROM prop_farm_accounts pfa
     WHERE pfa.sim_account_id = v_strategy.sim_account_id
     ORDER BY pfa.id FOR UPDATE;
    -- firm_contract_limits is not row-locked: it is written only by migrations (as postgres);
    -- the ralph runtime role has SELECT only, so no concurrent runtime writer exists.
    SELECT array_agg(pfa.id ORDER BY pfa.id), MIN(
        CASE WHEN lower(pfa.status) LIKE 'pa%' OR lower(pfa.status) IN ('funded', 'live', 'payout_received')
             THEN fcl.pa_max_contracts ELSE fcl.eval_max_contracts END)
      INTO v_prop_account_ids, v_effective_max
      FROM prop_farm_accounts pfa
      LEFT JOIN firm_contract_limits fcl
        ON fcl.firm = lower(pfa.firm) AND fcl.account_size = pfa.account_size
     WHERE pfa.sim_account_id = v_strategy.sim_account_id
       AND lower(pfa.status) NOT IN ('closed', 'blown', 'archived', 'failed');
    IF v_prop_account_ids IS NULL THEN
        RAISE EXCEPTION 'scale_live_strategy refused — no active prop account mapped to seat — scaling is only for firm seats';
    END IF;
    IF EXISTS (SELECT 1 FROM prop_farm_accounts pfa
               LEFT JOIN firm_contract_limits fcl ON fcl.firm=lower(pfa.firm) AND fcl.account_size=pfa.account_size
               WHERE pfa.sim_account_id=v_strategy.sim_account_id
                 AND lower(pfa.status) NOT IN ('closed','blown','archived','failed') AND fcl.firm IS NULL) THEN
        RAISE EXCEPTION 'scale_live_strategy refused — firm contract limit is missing for an active prop account';
    END IF;
    IF p_new_contract_size > v_effective_max THEN
        RAISE EXCEPTION 'scale_live_strategy refused — new contract size % exceeds effective firm maximum %', p_new_contract_size, v_effective_max;
    END IF;
    UPDATE live_strategies SET contract_size=p_new_contract_size, updated_at=now() WHERE id=v_strategy.id;
    INSERT INTO live_strategy_scale_events (live_strategy_id,winner_id,sim_account_id,old_contract_size,new_contract_size,max_contracts,prop_account_ids,actor,reason)
    VALUES (v_strategy.id,v_strategy.winner_id,v_strategy.sim_account_id,v_strategy.contract_size,p_new_contract_size,v_effective_max,v_prop_account_ids,trim(p_actor),trim(p_reason))
    RETURNING id INTO v_event_id;
    live_strategy_id:=v_strategy.id; old_contract_size:=v_strategy.contract_size;
    new_contract_size:=p_new_contract_size; max_contracts:=v_effective_max; scale_event_id:=v_event_id;
    RETURN NEXT;
END;
$$ LANGUAGE plpgsql;

DO $$
BEGIN
 IF to_regclass('live_strategies') IS NULL OR to_regclass('prop_farm_accounts') IS NULL OR to_regclass('live_positions') IS NULL THEN
  RAISE EXCEPTION '#2114 refused — required scaling table is missing';
 END IF;
END $$;

-- Runtime-role access (house pattern, #1963): migrations apply as postgres on ralph-live,
-- so new objects are postgres-owned; the ralph runtime/operator role must still use them.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
        GRANT SELECT ON firm_contract_limits TO ralph;
        GRANT SELECT, INSERT ON live_strategy_scale_events TO ralph;
        GRANT USAGE ON SEQUENCE live_strategy_scale_events_id_seq TO ralph;
        GRANT EXECUTE ON FUNCTION scale_live_strategy(INTEGER, NUMERIC, TEXT, TEXT) TO ralph;
    END IF;
END $$;

COMMIT;
