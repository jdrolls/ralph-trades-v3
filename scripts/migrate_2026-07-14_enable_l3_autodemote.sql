-- #1074 — arm L3 canary auto-demotion after the #725 observe-only rollout.
--
-- The wrapper intentionally does not pass --enable-autodemote: this durable
-- config remains the emergency kill switch.  The singleton write repairs an
-- already-deployed FALSE row; the column default protects a recreated row.
--
-- Invoke with psql -v expected_database=ralph.  The explicit identity check is
-- intentional: this is a money-path cutover and must not be applied blindly.
\set ON_ERROR_STOP on

\if :{?expected_database}
\else
\echo 'ERROR: pass -v expected_database=<target database>; refusing cutover'
SELECT 1 / 0 AS l3_autodemote_refusal_missing_expected_database;
\endif

\echo 'Preflight before L3 autodemote DEFAULT DDL:'
SELECT current_database(), inet_server_port();
SELECT CASE WHEN current_database() = :'expected_database' THEN 'true' ELSE 'false' END
  AS l3_autodemote_target_db_ok \gset
\if :l3_autodemote_target_db_ok
\else
\echo 'ERROR: current_database() does not match expected_database; refusing cutover'
SELECT 1 / 0 AS l3_autodemote_refusal_wrong_database;
\endif

BEGIN;

ALTER TABLE ONLY ft_pipeline_config
  ALTER COLUMN l3_monitor_autodemote_enabled SET DEFAULT TRUE;

\echo 'Preflight before L3 autodemote singleton write:'
SELECT current_database(), inet_server_port();
SELECT CASE WHEN current_database() = :'expected_database' THEN 'true' ELSE 'false' END
  AS l3_autodemote_target_db_ok \gset
\if :l3_autodemote_target_db_ok
\else
\echo 'ERROR: current_database() does not match expected_database; rolling back cutover'
SELECT 1 / 0 AS l3_autodemote_refusal_wrong_database;
\endif

UPDATE ft_pipeline_config
   SET l3_monitor_autodemote_enabled = TRUE
 WHERE id = TRUE
   AND l3_monitor_autodemote_enabled IS DISTINCT FROM TRUE;

DO $$
DECLARE
  v_default text;
BEGIN
  SELECT pg_get_expr(d.adbin, d.adrelid)
    INTO v_default
    FROM pg_attribute a
    JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
   WHERE a.attrelid = 'ft_pipeline_config'::regclass
     AND a.attname = 'l3_monitor_autodemote_enabled'
     AND NOT a.attisdropped;

  IF v_default IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION '#1074: l3_monitor_autodemote_enabled default must be true (got %)', v_default;
  END IF;

  IF NOT EXISTS (
    SELECT 1
      FROM ft_pipeline_config
     WHERE id = TRUE
       AND l3_monitor_autodemote_enabled = TRUE
  ) THEN
    RAISE EXCEPTION '#1074: singleton ft_pipeline_config row id=TRUE must exist and enable L3 autodemote';
  END IF;
END $$;

COMMIT;
