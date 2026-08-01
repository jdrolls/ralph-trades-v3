-- ════════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-01_1381_pfa_strategy_attribution.sql
-- Issue #1381 (second half) — `prop_farm_accounts` is not a reliable
-- description of what any seat is running.
--
-- `strategy_type`, `instrument` and `winner_id` on prop_farm_accounts
-- duplicate state whose authority is `live_strategies`, and nothing keeps
-- them in step: the 2026-07-29 deploy wave updated live_strategies and never
-- touched prop_farm_accounts. Observed drift on 2026-07-31:
--
--   pfa 33  stores orb / MNQ.v.0        seat SimCT-Tradeify-2 runs trend_crossover / GC
--   pfa 40  stores a strategy L3-demoted 2026-07-28
--   pfa 41  stores NULL / NULL / NULL   (the funded PA this issue deploys to)
--   pfa 24  stores NULL / NULL / NULL   (the sibling funded PA from #1226)
--
-- ── What this migration does ───────────────────────────────────────────────
-- 1. Reconciles the three columns on LIVE accounts against the seat's enabled
--    live_strategies row, so the raw table stops lying.
-- 2. Records, in the catalog itself, that the columns are a derived cache
--    whose authority is live_strategies.
--
-- ── What it deliberately does NOT do ───────────────────────────────────────
-- It does not touch `blown` / `closed` rows. On a dead account those columns
-- are the historical record of what it was running when it died (pfa 34
-- stoch_pop/SI, pfa 29 orb/CL, …); the seat's live_strategies row has long
-- since moved on, so "reconciling" them would erase post-mortem history to
-- make a consistency check green. Their staleness is intentional.
--
-- It does not DROP the columns. They are read by
-- api/src/routes/prop-farm.ts and scripts/evidence_velocity_allocator.ts, and
-- destructive DDL on a money-path prod table is not something a migration
-- like this gets to do unilaterally. The durable fix for reader correctness
-- is in the API (same PR): GET /api/prop-farm/accounts now DERIVES the three
-- fields from live_strategies and falls back to these columns only for
-- accounts with no enabled strategy. That makes the cache unable to mislead a
-- consumer even if it drifts again; this migration additionally makes it
-- correct as of today.
-- ════════════════════════════════════════════════════════════════════════════

\set ON_ERROR_STOP on

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- 1. Structural preflight.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_ambiguous INTEGER;
BEGIN
    IF to_regclass('prop_farm_accounts') IS NULL
       OR to_regclass('live_strategies') IS NULL
       OR to_regclass('winners') IS NULL THEN
        RAISE EXCEPTION '#1381 attribution migration refused — a required table is missing';
    END IF;

    -- The derivation "the live account on this seat" is only well-defined when
    -- a seat carries at most ONE live account. Seats are reused across account
    -- generations (sim 32 has carried pfa 16/32/39/41), and today exactly one
    -- of each generation is alive. If that ever stops being true the mapping is
    -- ambiguous and this migration must not guess.
    SELECT COUNT(*) INTO v_ambiguous FROM (
        SELECT sim_account_id
          FROM prop_farm_accounts
         WHERE sim_account_id IS NOT NULL
           AND status NOT IN ('blown', 'closed')
         GROUP BY sim_account_id
        HAVING COUNT(*) > 1
    ) AS dupes;
    IF v_ambiguous > 0 THEN
        RAISE EXCEPTION '#1381 attribution migration refused — % sim_account_id(s) map to more than one live prop_farm_accounts row; the seat->account derivation is ambiguous', v_ambiguous;
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────────────────────
-- 2. Reconcile live accounts against live_strategies.
--    A seat with no enabled strategy correctly reads NULL/NULL/NULL — that is
--    the #1381 symptom made visible rather than hidden behind a stale value.
-- ─────────────────────────────────────────────────────────────────────────
WITH derived AS (
    SELECT pfa.id AS pfa_id,
           d.winner_id,
           d.strategy_type,
           d.instrument
      FROM prop_farm_accounts pfa
      LEFT JOIN LATERAL (
          SELECT ls.winner_id,
                 w.strategy_type_id AS strategy_type,
                 w.instrument_id    AS instrument
            FROM live_strategies ls
            JOIN winners w ON w.id = ls.winner_id
           WHERE ls.sim_account_id = pfa.sim_account_id
             AND ls.is_enabled = TRUE
           ORDER BY ls.id
           LIMIT 1
      ) AS d ON TRUE
     WHERE pfa.status NOT IN ('blown', 'closed')
)
UPDATE prop_farm_accounts pfa
   SET winner_id     = derived.winner_id,
       strategy_type = derived.strategy_type,
       instrument    = derived.instrument
  FROM derived
 WHERE pfa.id = derived.pfa_id
   AND (pfa.winner_id     IS DISTINCT FROM derived.winner_id
     OR pfa.strategy_type IS DISTINCT FROM derived.strategy_type
     OR pfa.instrument    IS DISTINCT FROM derived.instrument);

-- ─────────────────────────────────────────────────────────────────────────
-- 3. Say so in the catalog, so the next reader does not have to rediscover it.
-- ─────────────────────────────────────────────────────────────────────────
COMMENT ON COLUMN prop_farm_accounts.winner_id IS
    'DERIVED CACHE (#1381) — authority is live_strategies.winner_id for the enabled row on this account''s sim_account_id. Reconciled for live accounts; on blown/closed accounts this is the HISTORICAL record of what the account was running when it died. Read GET /api/prop-farm/accounts (which derives) rather than this column.';
COMMENT ON COLUMN prop_farm_accounts.strategy_type IS
    'DERIVED CACHE (#1381) — authority is winners.strategy_type_id via the enabled live_strategies row on this account''s sim_account_id. See prop_farm_accounts.winner_id.';
COMMENT ON COLUMN prop_farm_accounts.instrument IS
    'DERIVED CACHE (#1381) — authority is winners.instrument_id via the enabled live_strategies row on this account''s sim_account_id. See prop_farm_accounts.winner_id.';

-- ─────────────────────────────────────────────────────────────────────────
-- 4. Self-verify — zero residual drift on live accounts.
--    Built from the SAME derivation the UPDATE used, so a bug in the
--    derivation cannot pass by agreeing with itself on a narrowed set: the
--    check re-scans EVERY live account, including the ones the UPDATE skipped
--    because they already matched.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    v_drift    INTEGER;
    v_scanned  INTEGER;
    v_pfa41    RECORD;
BEGIN
    SELECT COUNT(*) FILTER (WHERE is_drifted), COUNT(*)
      INTO v_drift, v_scanned
      FROM (
        SELECT (pfa.winner_id     IS DISTINCT FROM d.winner_id
             OR pfa.strategy_type IS DISTINCT FROM d.strategy_type
             OR pfa.instrument    IS DISTINCT FROM d.instrument) AS is_drifted
          FROM prop_farm_accounts pfa
          LEFT JOIN LATERAL (
              SELECT ls.winner_id, w.strategy_type_id AS strategy_type, w.instrument_id AS instrument
                FROM live_strategies ls
                JOIN winners w ON w.id = ls.winner_id
               WHERE ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE
               ORDER BY ls.id LIMIT 1
          ) AS d ON TRUE
         WHERE pfa.status NOT IN ('blown', 'closed')
      ) AS chk;

    IF v_scanned = 0 THEN
        -- An empty input set is not a pass. #1100 burned three separate checks
        -- this way; refuse to report green on nothing.
        RAISE EXCEPTION '#1381 attribution migration FAILED — zero live prop_farm_accounts rows scanned; the check cannot be vacuously green';
    END IF;
    IF v_drift <> 0 THEN
        RAISE EXCEPTION '#1381 attribution migration FAILED — % of % live accounts still drift from live_strategies after reconciliation',
            v_drift, v_scanned;
    END IF;

    -- Name the issue's own row explicitly: pfa 41 is the funded PA whose NULL
    -- triple motivated this half of #1381.
    SELECT strategy_type, instrument, winner_id INTO v_pfa41
      FROM prop_farm_accounts WHERE id = 41;
    RAISE NOTICE '#1381 attribution OK — % live accounts reconciled, 0 drift. pfa 41 now reads %/%/%',
        v_scanned, COALESCE(v_pfa41.strategy_type, 'NULL'), COALESCE(v_pfa41.instrument, 'NULL'),
        COALESCE(v_pfa41.winner_id::TEXT, 'NULL');
END $$;

COMMIT;
