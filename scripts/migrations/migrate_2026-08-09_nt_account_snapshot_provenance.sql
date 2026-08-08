-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-09_nt_account_snapshot_provenance.sql  (#1500)
-- ═══════════════════════════════════════════════════════════════════════════
-- Preserve the provenance of each broker account snapshot. Additive and
-- idempotent: legacy add-ons continue to be represented as event snapshots.
-- ═══════════════════════════════════════════════════════════════════════════

ALTER TABLE nt_account_snapshots
  ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'event',
  ADD COLUMN IF NOT EXISTS event_observed_at timestamptz,
  ADD COLUMN IF NOT EXISTS connection_state text;
