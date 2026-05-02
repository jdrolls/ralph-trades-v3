-- V4.1.25 (issue #141): live_positions.{stop,take_profit}_order_id INTEGER -> TEXT
--
-- CrossTrade returns 32-char hex UUID strings as order IDs (e.g.
-- 'ce2c6234f6bc472fbcae2e1b49af7b3a'). The old INTEGER columns caused
-- _try_save_bracket_order_ids() to crash via int(uuid_str) on every CT
-- bracket fill since V4.1.19; columns were always NULL in practice.
--
-- This migration is idempotent: the USING clause coerces existing INTEGER
-- values (all NULL in prod) to TEXT; pg_typeof check skips a re-run on a
-- column already of type TEXT. Run once before deploying V4.1.25.

DO $$
BEGIN
  IF (SELECT data_type FROM information_schema.columns
      WHERE table_name = 'live_positions' AND column_name = 'stop_order_id') <> 'text' THEN
    ALTER TABLE live_positions
      ALTER COLUMN stop_order_id TYPE TEXT USING stop_order_id::text;
  END IF;

  IF (SELECT data_type FROM information_schema.columns
      WHERE table_name = 'live_positions' AND column_name = 'take_profit_order_id') <> 'text' THEN
    ALTER TABLE live_positions
      ALTER COLUMN take_profit_order_id TYPE TEXT USING take_profit_order_id::text;
  END IF;
END $$;
