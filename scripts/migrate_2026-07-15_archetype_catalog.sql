-- #1098: additive, idempotent catalog lifecycle/provenance.  This migration
-- never touches live_strategies or prop_farm_accounts.  The backfill is scoped
-- to the existing current verdict read model and is transactional.
BEGIN;

ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS key_schema_version text NOT NULL DEFAULT 'archetype-key/v1';
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS fingerprint_schema_version text NOT NULL DEFAULT 'execution-fingerprint/v1';
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS execution_fingerprint text;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS lifecycle_status text NOT NULL DEFAULT 'certifying';
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS source_verifier_run_id text;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS source_config_version text;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS source_threshold_version text;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS contributing_seat_ids jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS contributing_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS first_observed_at timestamp without time zone;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS last_observed_at timestamp without time zone;
ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS last_real_signal_at timestamp without time zone;

CREATE TABLE IF NOT EXISTS archetype_certificates (
 id bigserial PRIMARY KEY,
 archetype_key text NOT NULL,
 key_schema_version text NOT NULL,
 execution_fingerprint text NOT NULL,
 fingerprint_schema_version text NOT NULL,
 lifecycle_status text NOT NULL,
 status text NOT NULL,
 reason text,
 source_verifier_run_id text,
 source_run_at timestamp without time zone,
 source_config_version text,
 source_threshold_version text,
 contributing_seat_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 contributing_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 first_observed_at timestamp without time zone NOT NULL DEFAULT now(),
 last_observed_at timestamp without time zone NOT NULL DEFAULT now(),
 last_real_signal_at timestamp without time zone,
 superseded_at timestamp without time zone,
 superseded_by_fingerprint text,
 UNIQUE(archetype_key, key_schema_version, execution_fingerprint, fingerprint_schema_version)
);
CREATE INDEX IF NOT EXISTS idx_archetype_certificates_current ON archetype_certificates(archetype_key, superseded_at);

-- Legacy rows have no richer semantic inputs.  This deterministic provenance
-- marker explicitly identifies the backfill rather than pretending it was a
-- current executor fingerprint. The generator will reopen on exact divergence.
UPDATE archetype_verdicts
SET execution_fingerprint = 'legacy:' || md5(archetype_key),
    first_observed_at = COALESCE(first_observed_at, source_run_at, updated_at),
    last_observed_at = COALESCE(last_observed_at, source_run_at, updated_at),
    source_verifier_run_id = COALESCE(source_verifier_run_id, 'legacy-archetype-verdict-backfill'),
    source_config_version = COALESCE(source_config_version, 'legacy'),
    source_threshold_version = COALESCE(source_threshold_version, 'legacy'),
    lifecycle_status = CASE WHEN status = 'archetype_verified' THEN 'certified' ELSE 'certifying' END
WHERE execution_fingerprint IS NULL;

INSERT INTO archetype_certificates (
 archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version,lifecycle_status,status,reason,
 source_verifier_run_id,source_run_at,source_config_version,source_threshold_version,contributing_seat_ids,contributing_winner_ids,
 first_observed_at,last_observed_at,last_real_signal_at
)
SELECT archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version,lifecycle_status,status,reason,
 source_verifier_run_id,source_run_at,source_config_version,source_threshold_version,contributing_seat_ids,contributing_winner_ids,
 first_observed_at,last_observed_at,last_real_signal_at
FROM archetype_verdicts
ON CONFLICT (archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version) DO UPDATE
 SET last_observed_at=EXCLUDED.last_observed_at, reason=EXCLUDED.reason;

ALTER TABLE archetype_verdicts ALTER COLUMN execution_fingerprint SET NOT NULL;
COMMIT;
