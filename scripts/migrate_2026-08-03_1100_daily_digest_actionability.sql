-- #1100: preserve actionability evidence for each confirmed daily digest delivery.
SELECT current_database(), inet_server_port();

BEGIN;

ALTER TABLE daily_digest_deliveries
  ADD COLUMN IF NOT EXISTS actionable_signals jsonb,
  ADD COLUMN IF NOT EXISTS actionable_new_count integer,
  ADD COLUMN IF NOT EXISTS actionable_carried_count integer;

-- These stay NULLable with no default: a backfilled default would be indistinguishable
-- from a real actionability record and let the reverse check pass on evidence never produced.
DO $constraints$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.daily_digest_deliveries'::regclass
      AND conname = 'daily_digest_deliveries_actionable_new_count_nonnegative'
  ) THEN
    ALTER TABLE daily_digest_deliveries
      ADD CONSTRAINT daily_digest_deliveries_actionable_new_count_nonnegative
      CHECK (actionable_new_count >= 0);
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.daily_digest_deliveries'::regclass
      AND conname = 'daily_digest_deliveries_actionable_carried_count_nonnegative'
  ) THEN
    ALTER TABLE daily_digest_deliveries
      ADD CONSTRAINT daily_digest_deliveries_actionable_carried_count_nonnegative
      CHECK (actionable_carried_count >= 0);
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.daily_digest_deliveries'::regclass
      AND conname = 'daily_digest_deliveries_actionable_signals_array'
  ) THEN
    ALTER TABLE daily_digest_deliveries
      ADD CONSTRAINT daily_digest_deliveries_actionable_signals_array
      CHECK (actionable_signals IS NULL OR jsonb_typeof(actionable_signals) = 'array');
  END IF;
END
$constraints$;

REVOKE ALL ON TABLE daily_digest_deliveries FROM PUBLIC;

DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.daily_digest_deliveries FROM ralph';
    EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.daily_digest_deliveries TO ralph';
  END IF;
END
$grants$;

COMMIT;
