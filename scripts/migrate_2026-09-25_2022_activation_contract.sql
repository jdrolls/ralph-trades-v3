-- #2022 activation contract: remove the legacy table-level internal-breaker veto.
--
-- The #1226 function remains intentionally visible for schema-snapshot
-- compatibility, but its trigger is no longer activation authority. NULL/0
-- daily_loss_limit and max_drawdown represent an absent internal limit; a
-- positive configured daily_loss_limit is still stored unchanged for runtime
-- enforcement. This migration makes no data changes and is safe to re-run.

\set ON_ERROR_STOP on

BEGIN;

DO $$
BEGIN
    IF to_regclass('public.live_strategies') IS NULL THEN
        RAISE EXCEPTION '#2022 requires public.live_strategies; verify the intended database endpoint before deployment';
    END IF;
END $$;

DROP TRIGGER IF EXISTS trg_live_strategies_real_seat_breaker ON public.live_strategies;

DO $$
BEGIN
    IF to_regprocedure('public.live_strategies_real_seat_breaker_guard_fn()') IS NOT NULL THEN
        EXECUTE 'COMMENT ON FUNCTION public.live_strategies_real_seat_breaker_guard_fn() IS ''#1226 legacy function retained for schema compatibility; #2022 removes its trigger because configured absent DLL/MDD is not an activation veto.''';
    END IF;
END $$;

COMMIT;
