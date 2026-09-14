-- Issue #1902: keep the authenticated opportunity contract inside the API's
-- 10-second statement timeout without blocking live writers during rollout.
--
-- CONCURRENTLY intentionally means this file must not be wrapped in BEGIN.
-- All indexes are read-path only; no assignment, account, or execution row is
-- mutated by this migration.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_winners_opportunity_cohort
    ON public.winners
        (strategy_type_id, instrument_id, best_session, winner_mode, created_at, id)
    INCLUDE (run_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_archetype_targets_candidate_winners_gin
    ON public.archetype_catalog_targets USING gin (candidate_winner_ids jsonb_path_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_archetype_targets_contributing_winners_gin
    ON public.archetype_catalog_targets USING gin (contributing_winner_ids jsonb_path_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_economic_evaluations_opportunity_identity
    ON public.winner_economic_evaluations
        (firm, product, plan, stage, account_size, horizon_days, currency,
         source_snapshot_id, source_snapshot_hash, model_version,
         cost_model_version, fill_model_version, rule_version, available_at,
         data_as_of);

COMMENT ON INDEX public.idx_winners_opportunity_cohort IS
    '#1902 support for mode-scoped recent comparable-evidence cohorts.';
COMMENT ON INDEX public.idx_archetype_targets_candidate_winners_gin IS
    '#1902 exact execution-certificate candidate lookup.';
COMMENT ON INDEX public.idx_archetype_targets_contributing_winners_gin IS
    '#1902 exact execution-certificate contributing-winner lookup.';
COMMENT ON INDEX public.idx_economic_evaluations_opportunity_identity IS
    '#1902 exact immutable economic opportunity identity lookup.';

DO $verify_opportunity_indexes$
DECLARE
    invalid_names TEXT[];
    BEGIN
    SELECT array_agg(expected.name ORDER BY expected.name)
      INTO invalid_names
      FROM (VALUES
        ('idx_winners_opportunity_cohort'),
        ('idx_archetype_targets_candidate_winners_gin'),
        ('idx_archetype_targets_contributing_winners_gin'),
        ('idx_economic_evaluations_opportunity_identity')
      ) AS expected(name)
      LEFT JOIN pg_class cls
        ON cls.relname = expected.name AND cls.relnamespace = 'public'::regnamespace
      LEFT JOIN pg_index idx ON idx.indexrelid = cls.oid
     WHERE idx.indexrelid IS NULL OR NOT idx.indisvalid OR NOT idx.indisready;

    IF invalid_names IS NOT NULL THEN
        RAISE EXCEPTION '#1902 invalid or missing opportunity indexes: %', invalid_names;
    END IF;
    END
$verify_opportunity_indexes$;
