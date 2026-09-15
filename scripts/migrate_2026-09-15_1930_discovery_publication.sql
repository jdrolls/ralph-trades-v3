-- #1930: append-only, fee-independent discovery evidence publications.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = public;

CREATE TABLE IF NOT EXISTS public.discovery_evidence_publications (
    publication_id UUID PRIMARY KEY,
    contract_version TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    as_of TIMESTAMPTZ NOT NULL,
    source_revision TEXT NOT NULL,
    source_snapshot_id TEXT NOT NULL,
    source_snapshot_hash TEXT NOT NULL CHECK (source_snapshot_hash ~ '^[a-f0-9]{64}$'),
    candidate_count INTEGER NOT NULL CHECK (candidate_count >= 0),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (as_of <= published_at),
    CHECK (payload->>'contract_version' = contract_version),
    CHECK (payload->>'publication_id' = publication_id::text)
);
CREATE INDEX IF NOT EXISTS discovery_evidence_publications_latest_idx
    ON public.discovery_evidence_publications (published_at DESC, publication_id DESC);

CREATE OR REPLACE FUNCTION public.reject_discovery_publication_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'discovery_evidence_publications is append-only';
END $$;
DROP TRIGGER IF EXISTS discovery_evidence_publications_immutable ON public.discovery_evidence_publications;
CREATE TRIGGER discovery_evidence_publications_immutable
    BEFORE UPDATE OR DELETE ON public.discovery_evidence_publications
    FOR EACH ROW EXECUTE FUNCTION public.reject_discovery_publication_mutation();

DROP TRIGGER IF EXISTS discovery_evidence_publications_no_truncate ON public.discovery_evidence_publications;
CREATE TRIGGER discovery_evidence_publications_no_truncate
    BEFORE TRUNCATE ON public.discovery_evidence_publications
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_discovery_publication_mutation();

DO $$ DECLARE role_name TEXT;
BEGIN
  FOREACH role_name IN ARRAY ARRAY['ralph', 'dora_ro'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
      EXECUTE format('GRANT SELECT ON public.discovery_evidence_publications TO %I', role_name);
    END IF;
  END LOOP;
END $$;
COMMIT;
