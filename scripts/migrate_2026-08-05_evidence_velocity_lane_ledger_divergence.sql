-- #1099: `lane_ledger_divergence` freezes only the affected exact target instead of
-- aborting the allocator.
--
-- DEPLOY ORDER — apply this migration BEFORE (or with) the code in this PR that can emit
-- the new literal. The new allowlists are a strict superset, so applying early is always
-- safe; applying late means a plan carrying `lane_ledger_divergence` RAISEs inside
-- assert_evidence_velocity_plan_body_valid on the persist trigger and aborts the nightly
-- allocator transaction — the exact failure class #1099 exists to remove.
--
-- Both tables are owned by `postgres`, not `ralph`, so apply as the owner:
--   ssh ralph-live "sudo -n -u postgres psql -d ralph -v ON_ERROR_STOP=1 -f -" \
--     < scripts/migrate_2026-08-05_evidence_velocity_lane_ledger_divergence.sql
-- Pre-flight identity + closed-set probe (read-only), per the 2026-07-15 convention:
--   SELECT current_database(), inet_server_port();
--   SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
--     WHERE conrelid IN ('evidence_velocity_target_allocations'::regclass,
--                        'evidence_velocity_target_blockers'::regclass) AND contype='c';
-- Re-runnable: every statement is DROP IF EXISTS + ADD, or CREATE OR REPLACE.
BEGIN;

ALTER TABLE evidence_velocity_target_allocations
  DROP CONSTRAINT IF EXISTS evidence_velocity_target_allocations_blocker_known_check;
ALTER TABLE evidence_velocity_target_allocations
  ADD CONSTRAINT evidence_velocity_target_allocations_blocker_known_check
  CHECK (blocker IS NULL OR blocker IN ('candidate_supply','capacity','research_cap','lane_over_capacity','lane_ledger_divergence','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'));

ALTER TABLE evidence_velocity_target_blockers
  DROP CONSTRAINT IF EXISTS evidence_velocity_target_blockers_blocker_known_check;
ALTER TABLE evidence_velocity_target_blockers
  ADD CONSTRAINT evidence_velocity_target_blockers_blocker_known_check
  CHECK (blocker IN ('candidate_supply','capacity','research_cap','lane_over_capacity','lane_ledger_divergence','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'));

CREATE OR REPLACE FUNCTION assert_evidence_velocity_plan_body_valid(p_body jsonb) RETURNS void AS $$
DECLARE a jsonb; l jsonb; lane_count integer; distinct_lane_count integer;
BEGIN
  -- NULL-safe comparisons make malformed JSONB fail closed. In particular, a
  -- pre-stringified Postgres.js parameter is JSONB type string, not object.
  IF jsonb_typeof(p_body) IS DISTINCT FROM 'object'
     OR p_body->>'schema_version' IS DISTINCT FROM 'evidence-velocity-plan/v2'
     OR jsonb_typeof(p_body->'freshness') IS DISTINCT FROM 'object'
     OR jsonb_typeof(p_body->'target_allocations') IS DISTINCT FROM 'array'
     OR jsonb_typeof(p_body->'actions') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'evidence velocity plan body must be an evidence-velocity-plan/v2 object with freshness, target_allocations, and actions arrays';
  END IF;
  -- Freshness is an apply gate, so its complete producer contract is checked
  -- before persisting any derived child rows. Do not let missing/null values
  -- collapse to an all-fresh blocker list.
  IF jsonb_typeof(p_body->'freshness'->'fresh') IS DISTINCT FROM 'boolean'
     OR jsonb_typeof(p_body->'freshness'->'blockers') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'evidence velocity plan freshness requires boolean fresh and blockers array';
  END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'freshness'->'blockers') blocker(value)
    WHERE jsonb_typeof(blocker.value) IS DISTINCT FROM 'string'
       -- #1099: a refused bench-refresh safety guard makes otherwise-current seat state untrustworthy.
       OR blocker.value #>> '{}' NOT IN ('catalog_stale','archetype_verifier_stale','seat_evidence_stale','bench_refresh_degraded')
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness blockers must name known stale producers';
  END IF;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(p_body->'freshness'->'blockers') blocker(value)
    GROUP BY blocker.value HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness blockers must be unique';
  END IF;
  IF (p_body->'freshness'->>'fresh')::boolean IS DISTINCT FROM
       (jsonb_array_length(p_body->'freshness'->'blockers') = 0) THEN
    RAISE EXCEPTION 'evidence velocity plan freshness fresh must match whether blockers are empty';
  END IF;
  -- Actions are part of the immutable plan, not advisory execution metadata.
  -- Validate the full canonical contract here so duplicate keys and malformed
  -- entries fail before this plan can create any derived child evidence.
  FOR a IN SELECT value FROM jsonb_array_elements(p_body->'actions') LOOP
    PERFORM assert_evidence_velocity_action_object(a);
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'actions') action(value)
    GROUP BY action.value->>'key' HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan actions require unique keys';
  END IF;
  -- Validate every allocation before creating any trigger-expanded child row.
  -- A malformed target must never leave a partial evidence trail, even inside
  -- a caller transaction that later catches the error.
  FOR a IN SELECT value FROM jsonb_array_elements(p_body->'target_allocations') LOOP
    IF jsonb_typeof(a) IS DISTINCT FROM 'object'
       OR jsonb_typeof(a->'target_id') IS DISTINCT FROM 'string' OR NULLIF(a->>'target_id','') IS NULL
       OR jsonb_typeof(a->'archetype_key') IS DISTINCT FROM 'string' OR NULLIF(a->>'archetype_key','') IS NULL
       OR jsonb_typeof(a->'fingerprint') IS DISTINCT FROM 'string' OR NULLIF(a->>'fingerprint','') IS NULL
       OR jsonb_typeof(a->'priority') IS DISTINCT FROM 'number'
       OR jsonb_typeof(a->'blockers') IS DISTINCT FROM 'array'
       OR jsonb_typeof(a->'lanes') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation requires object target_id, archetype_key, fingerprint, numeric priority, blockers array, and lanes array';
    END IF;
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(a->'blockers') blocker(value)
      WHERE jsonb_typeof(blocker.value) IS DISTINCT FROM 'string'
         OR NULLIF(blocker.value #>> '{}','') IS NULL
         OR blocker.value #>> '{}' NOT IN ('candidate_supply','capacity','research_cap','lane_over_capacity','lane_ledger_divergence','firm_legality','instrument_legality',
           'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
           'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data')
    ) THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation blockers must be nonempty known strings';
    END IF;
    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements_text(a->'blockers') blocker(value)
      GROUP BY blocker.value HAVING count(*) > 1
    ) THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation blockers must be unique';
    END IF;
    SELECT count(*), count(DISTINCT lane.value->>'lane')
      INTO lane_count, distinct_lane_count
      FROM jsonb_array_elements(a->'lanes') lane(value);
    IF lane_count <> 4 OR distinct_lane_count <> 4 THEN
      RAISE EXCEPTION 'evidence velocity plan target allocation lanes must contain exactly four distinct lanes';
    END IF;
    FOR l IN SELECT value FROM jsonb_array_elements(a->'lanes') LOOP
      IF jsonb_typeof(l) IS DISTINCT FROM 'object'
         OR jsonb_typeof(l->'lane') IS DISTINCT FROM 'number'
         OR l->>'lane' NOT IN ('1','2','3','4')
         OR jsonb_typeof(l->'reason') IS DISTINCT FROM 'string' OR NULLIF(l->>'reason','') IS NULL
         OR (jsonb_typeof(l->'blocker') IS DISTINCT FROM 'null'
             AND (jsonb_typeof(l->'blocker') IS DISTINCT FROM 'string'
                  OR NULLIF(l->>'blocker','') IS NULL
                  OR l->>'blocker' NOT IN ('candidate_supply','capacity','research_cap','lane_over_capacity','lane_ledger_divergence','firm_legality','instrument_legality',
                    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
                    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'))) THEN
        RAISE EXCEPTION 'evidence velocity plan target allocation lane requires object lane 1..4, string reason, and null-or-string blocker';
      END IF;
      IF jsonb_typeof(l->'winner_id') = 'null' AND jsonb_typeof(l->'sim_account_id') = 'null' THEN
        NULL;
      ELSIF jsonb_typeof(l->'winner_id') = 'string'
         AND jsonb_typeof(l->'sim_account_id') IN ('string','number') THEN
        BEGIN
          PERFORM (l->>'winner_id')::uuid;
          IF (l->>'sim_account_id')::numeric <> trunc((l->>'sim_account_id')::numeric) THEN
            RAISE EXCEPTION 'evidence velocity plan target allocation lane sim_account_id must be an integer value';
          END IF;
          PERFORM (l->>'sim_account_id')::integer;
        EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
          RAISE EXCEPTION 'evidence velocity plan target allocation lane winner_id and sim_account_id must be castable uuid and integer values';
        END;
      ELSE
        RAISE EXCEPTION 'evidence velocity plan target allocation lane winner_id and sim_account_id must both be null or both be present';
      END IF;
    END LOOP;
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_body->'target_allocations') target(value)
    GROUP BY target.value->>'target_id' HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'evidence velocity plan target allocations require unique target_id values';
  END IF;
END $$ LANGUAGE plpgsql;

COMMIT;
