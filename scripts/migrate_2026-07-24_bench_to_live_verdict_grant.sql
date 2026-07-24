-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-24_bench_to_live_verdict_grant.sql
-- Issue #1238 — guarded bench execution-verdict provenance grant.
--
-- A bench verdict may create one disabled, verified live-seat candidate only when its
-- winner, stop floor, source session, and target firm seat all pass the checks below.
-- Enabling remains exclusively promote_live_strategy()'s responsibility.
-- ════════════════════════════════════════════════════════════════════════════

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Structural preflight — fail loudly rather than installing a partial gate.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL
       OR to_regclass('sim_accounts') IS NULL
       OR to_regclass('prop_farm_accounts') IS NULL
       OR to_regclass('forward_test_bench') IS NULL
       OR to_regclass('instrument_sl_floor') IS NULL THEN
        RAISE EXCEPTION '#1238 verdict-grant migration refused — required table/view is missing';
    END IF;

    IF to_regprocedure('promote_live_strategy(integer[],uuid,integer,text)') IS NULL
       OR to_regprocedure('live_strategies_verification_guard_fn()') IS NULL THEN
        RAISE EXCEPTION '#1238 verdict-grant migration refused — required promotion or verification-guard function is missing';
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Immutable grant audit — records provenance and operator intent.
-- ─────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS verification_grant_events (
    id                       BIGSERIAL PRIMARY KEY,
    target_live_strategy_id  INTEGER NOT NULL,
    source_live_strategy_id  INTEGER NOT NULL,
    winner_id                UUID NOT NULL,
    source_sim_account_id    INTEGER NOT NULL,
    target_sim_account_id    INTEGER NOT NULL,
    source_verified_at       TIMESTAMPTZ NOT NULL,
    source_bench_status      TEXT,
    source_sim_trade_count   INTEGER,
    contract_size            NUMERIC NOT NULL,
    daily_loss_limit         NUMERIC NOT NULL,
    max_drawdown             NUMERIC NOT NULL,
    session_start            TIME NOT NULL,
    session_end              TIME NOT NULL,
    actor                    TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    reason                   TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ─────────────────────────────────────────────────────────────────────────
-- 3. grant_bench_execution_verdict() — provenance-preserving fresh INSERT.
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
     WHERE ls.winner_id = p_winner_id
       AND ls.role = 'bench'
       AND ls.execution_status = 'execution_verified'
     ORDER BY ls.execution_verified_at DESC
     LIMIT 1
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'verdict-grant refused: no bench execution_verified verdict for winner';
    END IF;

    IF p_max_verdict_age_days IS NULL
       OR v_source.execution_verified_at < now() - make_interval(days => p_max_verdict_age_days) THEN
        RAISE EXCEPTION 'verdict-grant refused: stale verdict — re-verify on bench first';
    END IF;
    IF v_source.session_start IS NULL OR v_source.session_end IS NULL THEN
        RAISE EXCEPTION 'verdict-grant refused: source verdict has no complete session window';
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

    live_strategy_id := v_target_id;
    granted := TRUE;
    detail := format('granted from bench row %s on seat %s, verified %s, session %s-%s',
                     v_source.id, v_source.sim_account_id, v_source.execution_verified_at,
                     v_source.session_start, v_source.session_end);
    RETURN NEXT;
END;
$$ LANGUAGE plpgsql;

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Structural self-check — never writes a production row.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_fn INTEGER;
BEGIN
    IF to_regclass('verification_grant_events') IS NULL THEN
        RAISE EXCEPTION '#1238 verdict-grant migration FAILED — verification_grant_events is missing';
    END IF;

    SELECT COUNT(*) INTO n_fn
      FROM pg_proc
     WHERE proname = 'grant_bench_execution_verdict';
    IF n_fn <> 1 THEN
        RAISE EXCEPTION '#1238 verdict-grant migration FAILED — expected exactly 1 grant_bench_execution_verdict overload, found %', n_fn;
    END IF;

    RAISE NOTICE '#1238 verdict-grant migration OK — grant function and audit table installed';
END $$;

COMMIT;
