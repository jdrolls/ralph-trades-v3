-- Issue #830 — Arm the FT-pipeline DB invariant on ralph-live.
--
-- Apply deliberately on prod:
--   cat scripts/migrate_2026-07-07_arm_ft_invariant.sql \
--     | ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -v ON_ERROR_STOP=1 -f -"
--
-- The port check is PostgreSQL's *server-internal* listener port, as reported by
-- inet_server_port(), rather than a Docker-published client port.  An ephemeral
-- fixture may connect through a non-5432 host port while still passing 5432 here.
-- Keep the default at 5432: production must continue to preflight its internal
-- database listener before this migration can write.
--
-- Idempotent: this migration validates the current live fleet, flips the existing
-- ft_pipeline_config feature flag to true, and makes future config rows fail closed.

\if :{?expected_port}
\else
\set expected_port 5432
\endif

SET app.expected_server_port = :'expected_port';

SELECT current_database(), inet_server_port(), current_setting('app.expected_server_port')::integer AS expected_server_port;

SET lock_timeout = '3s';
SET statement_timeout = '30s';

BEGIN;

-- Close the cutover race: while the flag is still false, a concurrent writer could
-- otherwise sneak an illegal live enable through the trigger before this transaction
-- commits. SHARE ROW EXCLUSIVE blocks concurrent INSERT/UPDATE/DELETE on these tables
-- while still allowing plain SELECTs; lock_timeout='3s' makes this fail fast rather
-- than queueing behind live traffic.
LOCK TABLE public.live_strategies IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.winners IN SHARE ROW EXCLUSIVE MODE;

DO $$
DECLARE
    v_cfg_count                    INTEGER;
    v_bad_live_status_count        INTEGER;
    v_bad_verified_edge_count      INTEGER;
    v_trigger_count                INTEGER;
    v_guard_function_ok            BOOLEAN;
    v_promote_overload_count       INTEGER;
BEGIN
    IF current_database() <> 'ralph' THEN
        RAISE EXCEPTION '#830 invariant arm refused: expected database ralph, got %', current_database();
    END IF;

    IF inet_server_port() IS DISTINCT FROM current_setting('app.expected_server_port')::integer THEN
        RAISE EXCEPTION '#830 invariant arm refused: expected server port %, got %', current_setting('app.expected_server_port'), inet_server_port();
    END IF;

    SELECT COUNT(*) INTO v_cfg_count
      FROM ft_pipeline_config
     WHERE id = TRUE;
    IF v_cfg_count <> 1 THEN
        RAISE EXCEPTION '#830 invariant arm refused: expected exactly one ft_pipeline_config row with id=true, found %', v_cfg_count;
    END IF;

    SELECT COUNT(*) INTO v_bad_live_status_count
      FROM live_strategies ls
     WHERE ls.role = 'live'
       AND ls.is_enabled = TRUE
       AND (ls.execution_status IS NULL
            OR ls.execution_status NOT IN ('execution_verified', 'grandfathered'));
    IF v_bad_live_status_count > 0 THEN
        RAISE EXCEPTION '#830 invariant arm refused: % enabled live_strategies rows have missing/invalid execution_status', v_bad_live_status_count;
    END IF;

    SELECT COUNT(*) INTO v_bad_verified_edge_count
      FROM live_strategies ls
      LEFT JOIN winners w ON w.id = ls.winner_id
     WHERE ls.role = 'live'
       AND ls.is_enabled = TRUE
       AND ls.execution_status = 'execution_verified'
       AND w.edge_status IS DISTINCT FROM 'edge_validated';
    IF v_bad_verified_edge_count > 0 THEN
        RAISE EXCEPTION '#830 invariant arm refused: % enabled live execution_verified rows have non-edge_validated winners', v_bad_verified_edge_count;
    END IF;

    SELECT COUNT(*) INTO v_trigger_count
      FROM pg_trigger
     WHERE tgrelid = 'public.live_strategies'::regclass
       AND tgname = 'trg_live_strategies_verification_guard'
       AND tgfoid = 'public.live_strategies_verification_guard_fn()'::regprocedure
       AND tgenabled = 'O'
       AND NOT tgisinternal;
    IF v_trigger_count <> 1 THEN
        RAISE EXCEPTION '#830 invariant arm refused: origin-enabled verification guard trigger missing or duplicated (found %)', v_trigger_count;
    END IF;

    SELECT pg_get_functiondef('public.live_strategies_verification_guard_fn()'::regprocedure) LIKE '%invariant_enforced%'
       AND pg_get_functiondef('public.live_strategies_verification_guard_fn()'::regprocedure) LIKE '%FT-pipeline invariant%'
      INTO v_guard_function_ok;
    IF v_guard_function_ok IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION '#830 invariant arm refused: live_strategies_verification_guard_fn does not expose the expected invariant-enforcement body';
    END IF;

    SELECT COUNT(*) INTO v_promote_overload_count
      FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'public'
       AND p.proname = 'promote_live_strategy';
    IF v_promote_overload_count <> 1 THEN
        RAISE EXCEPTION '#830 invariant arm refused: promote_live_strategy overload count must be exactly 1 (found %)', v_promote_overload_count;
    END IF;
END $$;

UPDATE ft_pipeline_config
   SET invariant_enforced = TRUE,
       grandfather_cutover_at = COALESCE(grandfather_cutover_at, NOW()),
       updated_at = NOW(),
       notes = CASE
           WHEN notes ILIKE '%Issue #830%' THEN notes
           ELSE CONCAT_WS(
               E'\n',
               NULLIF(notes, ''),
               'Issue #830: armed FT-pipeline invariant_enforced=true after live fleet preflight passed.'
           )
       END
 WHERE id = TRUE;

-- The original #485 schema deliberately defaulted this staged flag to FALSE.  Once
-- cut over, retaining that default would let a recreated config row silently reopen
-- the gate.  Keep the fleet preflight above as the authority for *this* first arm,
-- then make all future omitted values fail closed as well.
ALTER TABLE ft_pipeline_config
    ALTER COLUMN invariant_enforced SET DEFAULT TRUE;

DO $$
DECLARE
    v_enforced BOOLEAN;
    v_default_expr TEXT;
    v_probe_id INTEGER;
    v_rejected BOOLEAN := FALSE;
BEGIN
    SELECT invariant_enforced INTO v_enforced
      FROM ft_pipeline_config
     WHERE id = TRUE;

    IF v_enforced IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION '#830 invariant arm FAILED: ft_pipeline_config.invariant_enforced is not true after update';
    END IF;

    SELECT pg_get_expr(ad.adbin, ad.adrelid)
      INTO v_default_expr
      FROM pg_attribute a
      JOIN pg_attrdef ad
        ON ad.adrelid = a.attrelid
       AND ad.adnum = a.attnum
     WHERE a.attrelid = 'public.ft_pipeline_config'::regclass
       AND a.attname = 'invariant_enforced'
       AND NOT a.attisdropped;
    IF v_default_expr IS DISTINCT FROM 'true' THEN
        RAISE EXCEPTION '#830 invariant arm FAILED: ft_pipeline_config.invariant_enforced default is %, expected true', v_default_expr;
    END IF;

    SELECT id INTO v_probe_id
      FROM live_strategies
     WHERE role = 'live'
       AND is_enabled = FALSE
       AND (execution_status IS NULL
            OR execution_status NOT IN ('execution_verified', 'grandfathered'))
     ORDER BY id
     LIMIT 1;

    IF v_probe_id IS NULL THEN
        RAISE EXCEPTION '#830 invariant arm FAILED: no disabled invalid live seat exists for the mandatory negative probe';
    END IF;

    BEGIN
        UPDATE live_strategies
           SET is_enabled = TRUE,
               updated_at = NOW()
         WHERE id = v_probe_id;
    EXCEPTION WHEN OTHERS THEN
        v_rejected := TRUE;
        IF SQLERRM NOT LIKE '%FT-pipeline invariant%' THEN
            RAISE EXCEPTION '#830 invariant arm FAILED: negative probe rejected with unexpected error: %', SQLERRM;
        END IF;
    END;

    IF NOT v_rejected THEN
        RAISE EXCEPTION '#830 invariant arm FAILED: illegal direct live promotion probe id=% was not rejected', v_probe_id;
    END IF;

    RAISE NOTICE '#830 invariant arm OK: ft_pipeline_config.invariant_enforced=true, default=true, and illegal direct live promotion rejects';
END $$;

COMMIT;
