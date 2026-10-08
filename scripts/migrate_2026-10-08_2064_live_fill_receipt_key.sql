-- #2064: idempotent live_fills receipts.
--
-- Adds a nullable receipt identity and a PARTIAL unique index on it. The
-- executor's _record_fill writes the key and inserts with
-- `ON CONFLICT (receipt_key) WHERE receipt_key IS NOT NULL DO NOTHING`, so two
-- bookers recording the same authoritative fill produce one receipt.
--
-- Existing rows keep receipt_key NULL and are outside the index predicate, so
-- the index builds even though ~4.4k historical orders carry duplicate
-- receipts. This migration does NOT repair, sum, or delete any row; see
-- scripts/live_fills_duplicate_receipts_evidence.sql (read-only) for the
-- attended exact-evidence review.
--
-- DEPLOY ORDER: apply this BEFORE deploying the executor change. The new
-- INSERT names receipt_key and its ON CONFLICT arbiter requires this index;
-- running new code against an unmigrated table fails every receipt write.
--
-- Lock impact (live_fills is ~27k rows, append-only from the executor):
--   * ADD COLUMN ... text with no default is catalog-only; it takes a brief
--     ACCESS EXCLUSIVE lock. lock_timeout bounds the wait so the ALTER cannot
--     queue behind a long transaction and stall executor INSERTs behind it.
--   * CREATE UNIQUE INDEX CONCURRENTLY never blocks executor INSERTs. It
--     cannot run inside a transaction block, so this file is autocommit and
--     each statement is individually idempotent. A failed concurrent build
--     leaves an INVALID index that IF NOT EXISTS would silently keep; the
--     final DO block fails loudly in that case (DROP INDEX CONCURRENTLY
--     uq_live_fills_receipt_key, then re-run).
--
-- cat scripts/migrate_2026-10-08_2064_live_fill_receipt_key.sql | \
--   sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 \
--   -v expected_database=ralph -U postgres -d ralph -f -

\set ON_ERROR_STOP on
\if :{?expected_database}
SELECT current_database() = :'expected_database' AS live_fill_receipt_key_database_matches \gset live_fill_receipt_key_probe_
\if :live_fill_receipt_key_probe_live_fill_receipt_key_database_matches
\else
\echo 'wrong database for live_fills receipt_key migration'
DO $$ BEGIN RAISE EXCEPTION 'wrong database for live_fills receipt_key migration'; END $$;
\endif
\else
\echo 'expected_database is mandatory for live_fills receipt_key migration'
DO $$ BEGIN RAISE EXCEPTION 'expected_database is mandatory for live_fills receipt_key migration'; END $$;
\endif

SET lock_timeout = '5s';

ALTER TABLE public.live_fills ADD COLUMN IF NOT EXISTS receipt_key text;

COMMENT ON COLUMN public.live_fills.receipt_key IS
  '#2064 receipt identity. live_order:<id>:complete = one aggregate receipt '
  'for the whole source order; nt_execution:<id> / tradovate_fill:<id> = one '
  'receipt per native execution. NULL = pre-#2064 row or identity-less partial.';

RESET lock_timeout;

CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_live_fills_receipt_key
  ON public.live_fills (receipt_key)
  WHERE receipt_key IS NOT NULL;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public'
       AND c.relname = 'uq_live_fills_receipt_key'
       AND i.indisunique AND i.indisvalid
  ) THEN
    RAISE EXCEPTION 'uq_live_fills_receipt_key is missing or INVALID; drop it concurrently and re-run';
  END IF;
END $$;
