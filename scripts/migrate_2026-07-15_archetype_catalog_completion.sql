-- #1098 completion: target catalog + immutable exact-fingerprint lifecycle.
-- Additive/idempotent. Catalog-only: never touches live_strategies, accounts,
-- activation, rotation, or deployment state.
-- Mandatory identity/closed-set preflight. The caller must inspect this output
-- and confirm the target before the transaction is allowed to continue.
SELECT current_database(), inet_server_port();
SELECT table_name,column_name,data_type
FROM information_schema.columns
WHERE table_schema='public' AND table_name IN ('archetype_verdicts','archetype_certificates')
ORDER BY table_name,ordinal_position;
SELECT conname,pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid IN ('archetype_verdicts'::regclass,'archetype_certificates'::regclass)
ORDER BY conrelid::regclass::text,conname;

BEGIN;

CREATE TABLE IF NOT EXISTS archetype_catalog_snapshots (
 id bigserial PRIMARY KEY,
 snapshot_hash text NOT NULL UNIQUE,
 catalog_schema_version text NOT NULL,
 key_schema_version text NOT NULL,
 fingerprint_schema_version text NOT NULL,
 baseline_version text NOT NULL,
 baseline_denominator integer NOT NULL,
 current_denominator integer NOT NULL,
 denominator_delta integer NOT NULL,
 reconciliation jsonb NOT NULL,
 source_versions jsonb NOT NULL,
 drift jsonb NOT NULL DEFAULT '[]'::jsonb,
 is_current boolean NOT NULL DEFAULT false,
 created_at timestamp without time zone NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_archetype_catalog_one_current
 ON archetype_catalog_snapshots(is_current) WHERE is_current;

CREATE TABLE IF NOT EXISTS archetype_catalog_targets (
 snapshot_id bigint NOT NULL REFERENCES archetype_catalog_snapshots(id) ON DELETE CASCADE,
 target_id text NOT NULL,
 archetype_key text NOT NULL,
 key_schema_version text NOT NULL,
 execution_fingerprint text NOT NULL,
 fingerprint_schema_version text NOT NULL,
 strategy_types jsonb NOT NULL DEFAULT '[]'::jsonb,
 instrument_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 lifecycle_status text NOT NULL,
 lane smallint NOT NULL,
 primary_blocker text,
 blockers jsonb NOT NULL DEFAULT '[]'::jsonb,
 candidate_supply integer NOT NULL DEFAULT 0,
 edge_validated_supply integer NOT NULL DEFAULT 0,
 contributing_seat_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 contributing_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 PRIMARY KEY(snapshot_id,target_id)
);
CREATE INDEX IF NOT EXISTS idx_archetype_catalog_targets_key
 ON archetype_catalog_targets(archetype_key,execution_fingerprint);

CREATE TABLE IF NOT EXISTS archetype_certificate_events (
 id bigserial PRIMARY KEY,
 certificate_id bigint REFERENCES archetype_certificates(id),
 source_snapshot_id bigint REFERENCES archetype_catalog_snapshots(id),
 archetype_key text NOT NULL,
 key_schema_version text NOT NULL,
 execution_fingerprint text NOT NULL,
 fingerprint_schema_version text NOT NULL,
 event_type text NOT NULL,
 resulting_lifecycle text NOT NULL,
 status text NOT NULL,
 reason text,
 source_verifier_run_id text,
 source_run_at timestamp without time zone,
 source_config_version text,
 source_threshold_version text,
 pooled_matched integer,
 pooled_t0 integer,
 pooled_regimes integer,
 distinct_seats integer,
 verified_seats integer,
 contributing_seat_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 contributing_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 first_observed_at timestamp without time zone,
 last_observed_at timestamp without time zone,
 last_real_signal_at timestamp without time zone,
 supersedes_fingerprint text,
 reopens_event_id bigint REFERENCES archetype_certificate_events(id),
 idempotency_key text NOT NULL UNIQUE,
 created_at timestamp without time zone NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_archetype_certificate_events_current
 ON archetype_certificate_events(archetype_key,execution_fingerprint,created_at DESC,id DESC);

DO $$
BEGIN
 IF to_regclass('public.archetype_shadow_verdicts') IS NOT NULL THEN
  ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS key_schema_version text;
  ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS execution_fingerprint text;
  ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS fingerprint_schema_version text;
 END IF;
END $$;

UPDATE archetype_verdicts
SET key_schema_version='archetype-key/legacy-v0',
    fingerprint_schema_version='execution-fingerprint/legacy-v0'
WHERE execution_fingerprint LIKE 'legacy:%'
  AND fingerprint_schema_version='execution-fingerprint/v1';

UPDATE archetype_certificates
SET key_schema_version='archetype-key/legacy-v0',
    fingerprint_schema_version='execution-fingerprint/legacy-v0'
WHERE execution_fingerprint LIKE 'legacy:%'
  AND fingerprint_schema_version='execution-fingerprint/v1';

INSERT INTO archetype_certificate_events (
 certificate_id,archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version,
 event_type,resulting_lifecycle,status,reason,source_verifier_run_id,source_run_at,
 source_config_version,source_threshold_version,pooled_matched,pooled_t0,pooled_regimes,
 distinct_seats,verified_seats,contributing_seat_ids,contributing_winner_ids,
 first_observed_at,last_observed_at,last_real_signal_at,idempotency_key
)
SELECT cert.id,cert.archetype_key,cert.key_schema_version,cert.execution_fingerprint,cert.fingerprint_schema_version,
 'backfilled',CASE WHEN cert.superseded_at IS NULL THEN cert.lifecycle_status ELSE 'superseded' END,
 cert.status,cert.reason,cert.source_verifier_run_id,cert.source_run_at,
 cert.source_config_version,cert.source_threshold_version,av.pooled_matched,av.pooled_t0,av.pooled_regimes,
 av.distinct_seats,av.verified_seats,cert.contributing_seat_ids,cert.contributing_winner_ids,
 cert.first_observed_at,cert.last_observed_at,cert.last_real_signal_at,'certificate-backfill:'||cert.id::text
FROM archetype_certificates cert
LEFT JOIN archetype_verdicts av
 ON av.archetype_key=cert.archetype_key
 AND av.execution_fingerprint=cert.execution_fingerprint
ON CONFLICT (idempotency_key) DO NOTHING;

COMMIT;
