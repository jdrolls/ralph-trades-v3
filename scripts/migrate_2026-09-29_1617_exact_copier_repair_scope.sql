-- Narrow forward migration for the already-deployed production capability
-- registry. This reserves the attended, test-only #1617 route until a
-- separately reviewed route authority and executor exist.
--
-- cat scripts/migrate_2026-09-29_1617_exact_copier_repair_scope.sql | \
--   sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 \
--   -v expected_database=ralph -U postgres -d ralph -f -

\set ON_ERROR_STOP on
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS capability_database_matches \gset capability_scope_probe_
\if :capability_scope_probe_capability_database_matches
\else
\echo 'wrong database for exact copier repair scope migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for exact copier repair scope migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for exact copier repair scope migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for exact copier repair scope migration'; END $$;
\endif

DO $$
BEGIN
  IF current_user <> (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database())
     OR session_user <> current_user THEN
    RAISE EXCEPTION 'exact copier repair scope migration requires the database owner session';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.production_capability_scope_matches_operation(p_operation text, p_scope jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
  SELECT COALESCE(public.production_capability_scope_is_canonical(p_scope)
     AND (
       (p_operation IN ('broker_place_order','broker_close_order','broker_flatten')
        AND p_scope->>'host' IS NULL AND p_scope->>'provider' IS NULL
        AND p_scope->>'account_id' IS NOT NULL AND p_scope->>'instrument' IS NOT NULL
        AND p_scope->>'feed' IS NULL AND p_scope->>'copier_id' IS NULL
        AND p_scope->>'quantity' ~ '^[1-9][0-9]*$'
        AND ((p_operation = 'broker_place_order' AND p_scope->>'side' IN ('buy','sell'))
             OR (p_operation <> 'broker_place_order' AND p_scope->>'side' IS NULL))
        AND (p_operation = 'broker_close_order') = (p_scope->>'order_id' IS NOT NULL))
       OR
       (p_operation IN ('provider_stop','provider_start','ninjatrader_close','ninjatrader_launch','ninjatrader_terminate')
        AND p_scope->>'host' IS NOT NULL AND p_scope->>'account_id' IS NULL
        AND p_scope->>'instrument' IS NULL AND p_scope->>'order_id' IS NULL
        AND p_scope->>'copier_id' IS NULL AND p_scope->>'feed' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND ((p_operation IN ('provider_stop','provider_start') AND p_scope->>'provider' = 'ninjatrader')
             OR (p_operation NOT IN ('provider_stop','provider_start') AND p_scope->>'provider' IS NULL)))
       OR
       (p_operation IN ('provider_reconnect','copier_contain','copier_resume')
        AND p_scope->>'host' IS NULL AND p_scope->>'instrument' IS NOT NULL
        AND p_scope->>'feed' IS NOT NULL AND p_scope->>'account_id' IS NULL
        AND p_scope->>'order_id' IS NULL AND p_scope->>'copier_id' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND p_scope->>'provider' IS NULL)
       OR
       (p_operation = 'copier_repair'
        AND p_scope->>'host' = 'nt-windows'
        AND p_scope->>'copier_id' = 'test-only:1617:SimRalph-test:ES:SimRalph-147'
        AND p_scope->>'account_id' = 'SimRalph-147'
        AND p_scope->>'instrument' = 'ES 12-26'
        AND p_scope->>'order_id' IS NULL AND p_scope->>'feed' IS NULL
        AND p_scope->>'quantity' IS NULL AND p_scope->>'side' IS NULL
        AND p_scope->>'provider' IS NULL)
     ), false)
$$;
