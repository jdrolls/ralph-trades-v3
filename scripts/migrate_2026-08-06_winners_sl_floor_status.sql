-- Issue #1460 — persist the current stop-loss floor verdict on every winner.
-- Re-run after instrument_sl_floor changes (for example, refreshed bar-range measurements).
-- Migration order: apply migrate_2026-08-06_winners_sl_floor_status.sql FIRST, then migrate_2026-08-06_candidate_leaderboard_sl_floor.sql.
\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE winners
  ADD COLUMN IF NOT EXISTS sl_floor_status varchar(8),
  ADD COLUMN IF NOT EXISTS sl_floor_checked_at timestamptz;

UPDATE winners w
   SET sl_floor_status = CASE
         WHEN f.instrument_id IS NULL THEN 'unknown'
         WHEN jsonb_typeof(w.parameters->'sl_ticks') IS DISTINCT FROM 'number' THEN 'unknown'
         WHEN (w.parameters->>'sl_ticks')::numeric >= f.min_sl_ticks THEN 'pass'
         ELSE 'fail'
       END,
       sl_floor_checked_at = now()
  FROM instrument_sl_floor f
 WHERE f.instrument_id = w.instrument_id;

-- Winners with no floor row cannot be reached by the joined update above; retain the
-- separate pass so reruns also repair rows after an instrument loses its floor row.
UPDATE winners w
   SET sl_floor_status = 'unknown',
       sl_floor_checked_at = now()
 WHERE NOT EXISTS (
         SELECT 1 FROM instrument_sl_floor f WHERE f.instrument_id = w.instrument_id
       );

CREATE OR REPLACE FUNCTION winners_sl_floor_verdict()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.sl_floor_status IS NULL THEN
    SELECT CASE
             WHEN f.instrument_id IS NULL THEN 'unknown'
             WHEN jsonb_typeof(NEW.parameters->'sl_ticks') IS DISTINCT FROM 'number' THEN 'unknown'
             WHEN (NEW.parameters->>'sl_ticks')::numeric >= f.min_sl_ticks THEN 'pass'
             ELSE 'fail'
           END
      INTO NEW.sl_floor_status
      FROM (VALUES (NEW.instrument_id)) AS input(instrument_id)
      LEFT JOIN instrument_sl_floor f ON f.instrument_id = input.instrument_id;
    NEW.sl_floor_checked_at = now();
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS winners_sl_floor_verdict_trg ON winners;
CREATE TRIGGER winners_sl_floor_verdict_trg
  BEFORE INSERT ON winners
  FOR EACH ROW
  EXECUTE FUNCTION winners_sl_floor_verdict();

CREATE INDEX IF NOT EXISTS winners_sl_floor_non_pass_idx
  ON winners (sl_floor_status)
  WHERE sl_floor_status <> 'pass';

COMMENT ON COLUMN winners.sl_floor_status IS
  'Issue #1460: current instrument_sl_floor verdict: pass, fail, or unknown. Unknown is fail-closed.';
COMMENT ON COLUMN winners.sl_floor_checked_at IS
  'Issue #1460: time the persisted stop-loss floor verdict was last recomputed.';

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM pg_trigger t
      JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE t.tgname = 'winners_sl_floor_verdict_trg'
       AND c.relname = 'winners'
       AND n.nspname = current_schema()
       AND NOT t.tgisinternal
  ) THEN
    RAISE EXCEPTION 'winners_sl_floor_verdict_trg missing after CREATE TRIGGER';
  END IF;
END;
$$;

COMMIT;
