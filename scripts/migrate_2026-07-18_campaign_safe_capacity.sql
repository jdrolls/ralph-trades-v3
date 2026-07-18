-- #1100 slice C: immutable, measured safe-capacity ceilings.
-- Apply as postgres.  This migration never changes a live strategy, account,
-- or execution record; the scheduled producer may append measurement receipts.
SELECT current_database(), inet_server_port();

BEGIN;

CREATE TABLE IF NOT EXISTS campaign_safe_capacity_measurements (
  id bigserial PRIMARY KEY,
  measured_at timestamptz NOT NULL DEFAULT now(),
  window_start timestamptz,
  window_end timestamptz,
  enabled_bench_seats int NOT NULL CHECK (enabled_bench_seats >= 0),
  peak_concurrent_fillers int NOT NULL CHECK (peak_concurrent_fillers >= 0),
  fill_coverage_ratio numeric CHECK (fill_coverage_ratio IS NULL OR fill_coverage_ratio >= 0),
  verdict text NOT NULL CHECK (verdict IN ('proven','unproven')),
  safe_capacity_ceiling int,
  evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence)='object'),
  producer_version text NOT NULL DEFAULT 'capacity-measure/v1',
  CHECK (window_start IS NULL OR window_end IS NULL OR window_end >= window_start),
  CHECK ((verdict='proven' AND safe_capacity_ceiling IS NOT NULL)
      OR (verdict='unproven' AND safe_capacity_ceiling IS NULL)),
  CHECK (verdict='unproven' OR safe_capacity_ceiling=peak_concurrent_fillers),
  CHECK (safe_capacity_ceiling IS NULL OR safe_capacity_ceiling >= 0)
);

CREATE INDEX IF NOT EXISTS idx_campaign_safe_capacity_latest_proven
  ON campaign_safe_capacity_measurements (measured_at DESC,id DESC)
  WHERE verdict='proven';

CREATE OR REPLACE FUNCTION campaign_safe_capacity_measurements_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'campaign safe-capacity measurements are append-only';
END
$fn$;

DROP TRIGGER IF EXISTS trg_campaign_safe_capacity_measurements_immutable
  ON campaign_safe_capacity_measurements;
CREATE TRIGGER trg_campaign_safe_capacity_measurements_immutable
  BEFORE UPDATE OR DELETE ON campaign_safe_capacity_measurements
  FOR EACH ROW EXECUTE FUNCTION campaign_safe_capacity_measurements_immutable();

REVOKE ALL ON TABLE campaign_safe_capacity_measurements FROM PUBLIC;
REVOKE ALL ON SEQUENCE campaign_safe_capacity_measurements_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION campaign_safe_capacity_measurements_immutable() FROM PUBLIC;

-- The API and producer run as ralph: they can read and append evidence, but
-- cannot rewrite history or mutate any money-path table.
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.campaign_safe_capacity_measurements FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.campaign_safe_capacity_measurements_id_seq FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.campaign_safe_capacity_measurements_immutable() FROM ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.campaign_safe_capacity_measurements TO ralph';
    EXECUTE 'GRANT USAGE ON SEQUENCE public.campaign_safe_capacity_measurements_id_seq TO ralph';
  END IF;
END
$grants$;

COMMIT;
