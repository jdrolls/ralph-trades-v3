-- migrate_2026-06-13_winners_rth_columns.sql
-- Issue #596 [FT-pipeline][P0]: Honest RTH-realizable scoring on new additive columns.
--
-- The backtest/discovery scorer enters ~24/5 (overnight Globex, flatten 16:59 ET) but the
-- live executor only trades its RTH session (SessionConfig.can_enter, default 09:30-16:00 ET).
-- So the 24/5 net P&L the leaderboard / dashboard / promotion forecast use OVERSTATES the
-- live-realizable P&L (~2x; live RTH slice ~= 35-86% of validated net on dora seats 196/204/170/198).
--
-- These columns hold the SAME nightly backtest re-scored on the strategy's live RTH session,
-- surfaced ALONGSIDE the existing 24/5 numbers for honest human/leaderboard reading. They are
-- computed for free from the trades_df refresh_winner_scores.py already produces (no extra backtest).
--
-- SAFETY (adversarial-review finding #7, money-path):
--   * Additive: six new NULLABLE columns. Existing rows get NULL. NO existing column is mutated.
--     Written ONLY by scripts/refresh_winner_scores.py; read ONLY by the dashboard/leaderboard
--     display + API. NO picker / auto_bump / promotion / diversity-cap / refresh_bench path reads
--     them, so recomputing on the smaller RTH slice cannot lower any column those paths consume
--     -> cannot trip MASS_DISABLE / the #381 mass-demote-and-evict hazard. Zero trading change.
--   * Idempotent: ADD COLUMN IF NOT EXISTS -- re-running yields the same state.
--   * Transactional + structural self-verify (no business-row writes, per migration doctrine):
--     RAISEs if any of the six columns is absent after the ALTER.
--
-- APPLY (operator, on dora -- safe any time: additive nullable, no restart, no behavior change):
--   cat scripts/migrate_2026-06-13_winners_rth_columns.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -v ON_ERROR_STOP=1"

BEGIN;

ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_realizable_net REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_fresh_score    REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_forward_score  REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_total_trades   INTEGER;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_net_ratio      REAL;
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rth_scored_at      TIMESTAMP WITHOUT TIME ZONE;

DO $$
DECLARE
  missing text;
BEGIN
  SELECT string_agg(c, ', ') INTO missing
    FROM unnest(ARRAY[
      'rth_realizable_net','rth_fresh_score','rth_forward_score',
      'rth_total_trades','rth_net_ratio','rth_scored_at'
    ]) AS c
   WHERE NOT EXISTS (
     SELECT 1 FROM information_schema.columns
      WHERE table_name = 'winners' AND column_name = c
   );
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'winners RTH columns missing after migration: %', missing;
  END IF;
  RAISE NOTICE 'winners RTH columns added -- self-verify OK';
END $$;

COMMIT;
