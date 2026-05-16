-- v5.2.0h — drop redundant unique index on live_strategies(winner_id, sim_account_id)
--
-- Issue: #265 (FU-2026-05-26-DEDUPE-LIVE-STRATEGIES-UNIQ-INDEX, filed by PR #269 LEARN).
--
-- WHY: live_strategies has TWO unique indexes covering (winner_id, sim_account_id):
--
--   1. live_strategies_winner_id_sim_account_id_key  -- pre-existing (kept)
--   2. uniq_live_strategies_winner_seat              -- added by v5.2.0d in PR #260 (drop)
--
-- Both are identical UNIQUE btree indexes on the same column pair. PostgreSQL's
-- ON CONFLICT (winner_id, sim_account_id) DO NOTHING/UPDATE resolves to whichever
-- unique index covers those columns, so dropping the newer of the two is
-- transparent to refresh_bench.tryEnrollOne (the only consumer).
--
-- Tech debt costs of keeping both: slightly slower INSERT (two index maintenance
-- ops per row instead of one), redundant storage. Zero functional impact.
--
-- NOTE on filename slot: the issue body suggested v5.2.0f, but slots f and g
-- were claimed by PR #266 (instrument_roll_calendar) between issue #265 being
-- filed and this fix. Bumped to v5.2.0h (next available).
--
-- Naming choice: keep `live_strategies_winner_id_sim_account_id_key` (the
-- PostgreSQL-auto-named index from the original UNIQUE constraint). The
-- redundant index was the explicitly-named one. ON CONFLICT works against
-- either; dropping the explicitly-named duplicate preserves the original
-- table definition without further migrations.

BEGIN;

DROP INDEX IF EXISTS uniq_live_strategies_winner_seat;

COMMIT;
