-- #1110: persist the exact target identity and its scoped candidate maps.
-- Additive/idempotent. Existing aggregate-only rows are explicitly marked for
-- republish; this migration never tries to reverse a one-way target hash.
SELECT current_database(), inet_server_port();
SELECT column_name,data_type,is_nullable,column_default
FROM information_schema.columns
WHERE table_schema='public' AND table_name='archetype_catalog_targets'
ORDER BY ordinal_position;
SELECT conname,pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid='public.archetype_catalog_targets'::regclass
ORDER BY conname;

BEGIN;

ALTER TABLE archetype_catalog_targets
 ADD COLUMN IF NOT EXISTS target_identity jsonb,
 ADD COLUMN IF NOT EXISTS strategy_type_id text,
 ADD COLUMN IF NOT EXISTS instrument_id text,
 ADD COLUMN IF NOT EXISTS contract_scale text,
 ADD COLUMN IF NOT EXISTS bracket_band text,
 ADD COLUMN IF NOT EXISTS candidate_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 ADD COLUMN IF NOT EXISTS edge_candidate_winner_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
 ADD COLUMN IF NOT EXISTS identity_unavailable boolean NOT NULL DEFAULT false;

-- The older schema retained only key-level aggregate arrays. Exact target
-- identity and per-target candidate maps cannot be reconstructed losslessly.
UPDATE archetype_catalog_targets
SET identity_unavailable=true
WHERE target_identity IS NULL;

DO $target_identity_constraints$
BEGIN
 IF NOT EXISTS (
   SELECT 1 FROM pg_constraint
   WHERE conrelid='public.archetype_catalog_targets'::regclass
     AND conname='archetype_catalog_targets_identity_shape'
 ) THEN
  ALTER TABLE archetype_catalog_targets ADD CONSTRAINT archetype_catalog_targets_identity_shape CHECK (
    identity_unavailable OR (
      jsonb_typeof(target_identity)='object'
      AND target_identity ?& ARRAY['strategy_type_id','instrument_id','contract_scale','bracket_band']
      AND target_identity - ARRAY['strategy_type_id','instrument_id','contract_scale','bracket_band'] = '{}'::jsonb
      AND strategy_type_id IS NOT NULL AND instrument_id IS NOT NULL
      AND contract_scale IS NOT NULL AND bracket_band IS NOT NULL
      AND strategy_type_id=target_identity->>'strategy_type_id'
      AND instrument_id=target_identity->>'instrument_id'
      AND contract_scale=target_identity->>'contract_scale'
      AND bracket_band=target_identity->>'bracket_band'
    )
  );
 END IF;
 IF NOT EXISTS (
   SELECT 1 FROM pg_constraint
   WHERE conrelid='public.archetype_catalog_targets'::regclass
     AND conname='archetype_catalog_targets_candidate_map_shape'
 ) THEN
  ALTER TABLE archetype_catalog_targets ADD CONSTRAINT archetype_catalog_targets_candidate_map_shape CHECK (
    jsonb_typeof(candidate_winner_ids)='array'
    AND jsonb_typeof(edge_candidate_winner_ids)='array'
  );
 END IF;
END
$target_identity_constraints$;

COMMIT;
