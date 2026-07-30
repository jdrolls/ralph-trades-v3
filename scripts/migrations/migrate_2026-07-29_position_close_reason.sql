-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-29_position_close_reason.sql  (#1337)
-- ═══════════════════════════════════════════════════════════════════════════
-- Add durable exit attribution to live_positions so post-market review can
-- distinguish a naked-position remediation from generic bracket/flatten exits.
--
-- Additive and idempotent: re-running safely leaves the existing column intact.
-- No backfill: existing rows remain NULL, meaning "pre-#1337, attribution
-- unknown." This is deliberately an open TEXT column with NO CHECK constraint:
-- attribution values may need to evolve, and a closed set would turn a new
-- production attribution literal into an APPLY-time failure.
-- ═══════════════════════════════════════════════════════════════════════════

ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS close_reason TEXT;

COMMENT ON COLUMN live_positions.close_reason IS
  'Exit-attribution literal (#1337). NULL means pre-#1337 attribution unknown; '
  'naked_bracket_remediation identifies the confirmed-naked auto-flatten path.';
