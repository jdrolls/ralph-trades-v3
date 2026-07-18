-- #1100 part A: independently scheduled campaign reverse-check receipts.
-- Additive/idempotent. The producer may INSERT receipts only; it has no grant
-- to mutate campaign, seat, account, or money-path state.
SELECT current_database(), inet_server_port();

BEGIN;

CREATE TABLE IF NOT EXISTS evidence_velocity_campaign_reverse_check_results (
  id bigserial PRIMARY KEY,
  receipt_hash text NOT NULL UNIQUE,
  run_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  status text NOT NULL CHECK (status IN ('healthy','degraded')),
  plan_id bigint REFERENCES evidence_velocity_plans(id),
  checks jsonb NOT NULL CHECK (jsonb_typeof(checks)='array'),
  payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
  producer_version text NOT NULL DEFAULT 'campaign-reverse-check/v1'
);

CREATE INDEX IF NOT EXISTS idx_evidence_velocity_campaign_reverse_check_latest
  ON evidence_velocity_campaign_reverse_check_results(run_at DESC,id DESC);

CREATE OR REPLACE FUNCTION evidence_velocity_campaign_reverse_check_immutable()
RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  RAISE EXCEPTION 'campaign reverse-check receipts are append-only';
END
$f$;

DROP TRIGGER IF EXISTS trg_evidence_velocity_campaign_reverse_check_immutable
  ON evidence_velocity_campaign_reverse_check_results;
CREATE TRIGGER trg_evidence_velocity_campaign_reverse_check_immutable
  BEFORE UPDATE OR DELETE ON evidence_velocity_campaign_reverse_check_results
  FOR EACH ROW EXECUTE FUNCTION evidence_velocity_campaign_reverse_check_immutable();

REVOKE ALL ON TABLE evidence_velocity_campaign_reverse_check_results FROM PUBLIC;
REVOKE ALL ON SEQUENCE evidence_velocity_campaign_reverse_check_results_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION evidence_velocity_campaign_reverse_check_immutable() FROM PUBLIC;

-- The authenticated API and scheduled producer use the existing ralph role.
-- It can read and append a receipt, but cannot rewrite or remove history.
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.evidence_velocity_campaign_reverse_check_results FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq FROM ralph';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.evidence_velocity_campaign_reverse_check_immutable() FROM ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.evidence_velocity_campaign_reverse_check_results TO ralph';
    EXECUTE 'GRANT USAGE ON SEQUENCE public.evidence_velocity_campaign_reverse_check_results_id_seq TO ralph';
  END IF;
END
$grants$;

COMMIT;
