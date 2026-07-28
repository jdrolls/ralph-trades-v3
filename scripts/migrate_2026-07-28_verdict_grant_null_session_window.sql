-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-28_verdict_grant_null_session_window.sql
-- Issue #1304 — grant_bench_execution_verdict() refuses NULL/NULL session windows.
--
-- SYMPTOM (live 2026-07-28, deploying to APEX2573690000058):
--   grant_bench_execution_verdict('451a9fca-…'::uuid, 26, 1, 1000, 2000, …)
--   → ERROR: verdict-grant refused: source verdict has no complete session window
--   (Vortex Ranger-c05f, bench seat ls 462, execution_verified 2026-07-24).
--   13 of 18 execution_verified bench rows carry NULL/NULL and were un-grantable.
--
-- ROOT CAUSE: #1238 read NULL/NULL as an *incomplete* window. It is not. The live
-- executor resolves a seat's window with
--     get_session_config(session_start, session_end, trading_days)
-- (engine/src/live/executor.py), whose documented NULL default is RTH 09:30-16:00 ET,
-- and execution_verify.py::_resolve_live_session mirrors that resolver EXACTLY (#593).
-- So a NULL/NULL bench seat earned its verdict under the very window the granted live
-- seat will trade: copying NULL forward is fidelity-preserving. The nightly promote
-- path never had this gate, which is why NULL/NULL winners demonstrably reach live
-- through it (enabled today: ls 558/559/560, all NULL/NULL).
--
-- WHY THIS DOES NOT KEY ON winners.best_session (the issue body's suggested fix):
--   1. The executor NEVER reads best_session — #593 reverted exactly that coupling in
--      the verifier because it diverged from the executor and crushed GLOBEX coverage.
--      best_session cannot describe the window a seat actually trades.
--   2. best_session is re-scored nightly and drifts from the enrolled window. Live
--      today: best_session='GLOBEX' seats sitting on 09:30-16:00 (4 rows) and
--      07:00-17:00 (1 row). A gate keyed on it would admit/refuse rows on a value
--      unrelated to their runtime behaviour.
--   Materialising 09:30/16:00 onto the granted row was likewise rejected: it would pin
--   the live seat to RTH if the executor default ever moved, while the bench seat that
--   earned the verdict followed the default — the exact divergence #593 was built to kill.
--
-- WHAT CHANGES:
--   1. verification_grant_events.session_start/session_end become NULLABLE. They were
--      NOT NULL, so accepting a NULL window without this would trade a clear refusal for
--      an opaque not-null violation inside the audit INSERT.
--   2. The window check now refuses only a HALF-OPEN window (exactly one bound NULL) —
--      that is corruption, not a default.
--   3. The success detail renders the NULL case explicitly instead of an empty string.
--
-- No other gate is relaxed: actor/reason, one-lot sizing, risk limits, edge_validated
-- winner, stop-loss floor, verdict age, copy_master target, blown/closed seat, occupied
-- seat, and duplicate-row refusals are byte-identical to #1238.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Structural preflight — refuse to install a partial fix.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('verification_grant_events') IS NULL THEN
        RAISE EXCEPTION '#1304 refused — verification_grant_events is missing; apply the #1238 migration first';
    END IF;
    IF to_regprocedure('grant_bench_execution_verdict(uuid,integer,numeric,numeric,numeric,text,text,integer)') IS NULL THEN
        RAISE EXCEPTION '#1304 refused — grant_bench_execution_verdict is missing; apply the #1238 migration first';
    END IF;
    IF to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL
       OR to_regclass('sim_accounts') IS NULL
       OR to_regclass('prop_farm_accounts') IS NULL
       OR to_regclass('forward_test_bench') IS NULL
       OR to_regclass('instrument_sl_floor') IS NULL THEN
        RAISE EXCEPTION '#1304 refused — a required table/view is missing';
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

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Structural self-check — never writes a production row.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_fn      INTEGER;
    n_notnull INTEGER;
BEGIN
    SELECT COUNT(*) INTO n_fn
      FROM pg_proc
     WHERE proname = 'grant_bench_execution_verdict';
    IF n_fn <> 1 THEN
        RAISE EXCEPTION '#1304 FAILED — expected exactly 1 grant_bench_execution_verdict overload, found %', n_fn;
    END IF;

    SELECT COUNT(*) INTO n_notnull
      FROM information_schema.columns
     WHERE table_name = 'verification_grant_events'
       AND column_name IN ('session_start', 'session_end')
       AND is_nullable = 'NO';
    IF n_notnull <> 0 THEN
        RAISE EXCEPTION '#1304 FAILED — verification_grant_events session columns are still NOT NULL (% of 2)', n_notnull;
    END IF;

    -- The refusal this migration removes must not survive anywhere in the installed body.
    IF EXISTS (
        SELECT 1 FROM pg_proc
         WHERE proname = 'grant_bench_execution_verdict'
           AND prosrc LIKE '%has no complete session window%'
    ) THEN
        RAISE EXCEPTION '#1304 FAILED — the installed function still carries the NULL-window refusal';
    END IF;

    RAISE NOTICE '#1304 OK — NULL/NULL session windows are grantable; half-open windows still refused';
END $$;

COMMIT;
