-- migrate_2026-07-03_backfill_discovery_data_end.sql — issue #869
-- ─────────────────────────────────────────────────────────────────────────
-- WHY: winners.discovery_data_end (the OOS boundary edge_validate re-scores
-- strictly AFTER) was populated exactly ONCE, by the 2026-06-06 ft-verification
-- migration's backfill. No ongoing producer was ever wired, so every winner
-- created since 2026-06-06 got a NULL boundary and can NEVER edge-validate — it
-- piles up in the 'discovered' backlog as a permanent "NULL discovery_data_end"
-- fail-safe defer. By 2026-07-03 that was 5,378 discovered winners (≈40% of the
-- 13,577 backlog), producing 0 new edge_validated passes since 06-29 and a nightly
-- 🚨 74% error/uncomputable systemic-break alarm in edge_validate.
--
-- This migration is the one-time DATA REPAIR for the winners already stuck with a
-- NULL boundary. The DURABLE producer fix lands in the same PR
-- (engine/src/main.py save_winner now seeds discovery_data_end = created_at at
-- insert), so this backfill does not need to recur.
--
-- SEMANTICS: identical to the 2026-06-06 backfill — prefer the bench's frozen
-- training-end boundary (MAX over the winner's forward_test_bench rows, the most
-- recent discovery boundary = the conservative OOS split), else created_at. This
-- is idempotent (WHERE discovery_data_end IS NULL) and safe to re-run.
--
-- Recent winners will still defer benignly on `sub-N OOS trades` (NOT an
-- error-defer) until forward data accrues past their boundary — that is correct
-- forward-validation behavior, not a bug. Backfilling clears the false systemic-
-- break alarm and lets those winners flow toward validation as OOS data arrives.
--
-- DEPLOY ORDERING (operator-gated — this is a prod DB write): apply this backfill
-- and deploy the engine producer fix (engine/src/main.py) TOGETHER. Any winner the
-- discovery engine creates in the gap between the two still gets a NULL boundary
-- until the migration is re-run — harmless (idempotent + benign sub-N defer), but
-- avoid the gap by pausing the discovery engine while applying:
--   ssh ralph-discovery 'systemctl --user stop ralph-engine'
--   ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph \
--       -f ~/live/ralph-trades-v3/scripts/migrate_2026-07-03_backfill_discovery_data_end.sql'
--   # then deploy the producer fix (git pull on ralph-discovery) and:
--   ssh ralph-discovery 'systemctl --user start ralph-engine'
-- Pausing the engine also removes a benign race: the self-verify COUNT is unscoped,
-- so a winner committed by a concurrent engine run in the sub-second window before
-- its own seed UPDATE commits could momentarily read as NULL and abort the txn — a
-- clean, re-runnable rollback (never corruption), but avoided entirely when paused.
--
-- TZ NOTE: created_at (timestamptz) implicitly casts to discovery_data_end
-- (timestamp without time zone) in the session TZ — IMMATERIAL to the multi-day OOS
-- split (edge_validate splits on the calendar-day / exact-instant boundary), and
-- IDENTICAL to the proven 2026-06-06 backfill path and the producer's
-- `discovery_data_end = created_at` seed. Kept consistent with both rather than
-- UTC-anchoring only this migration (which would diverge from the producer).
-- ─────────────────────────────────────────────────────────────────────────

BEGIN;

-- Backfill only the NULL-boundary winners (idempotent). created_at is NEVER NULL,
-- so COALESCE guarantees every backfilled row gets a non-NULL boundary.
UPDATE winners w
SET discovery_data_end = COALESCE(
        (SELECT MAX(ftb.backtest_training_end_date)::timestamp
           FROM forward_test_bench ftb
          WHERE ftb.winner_id = w.id),
        w.created_at)
WHERE w.discovery_data_end IS NULL;

-- Loud self-verify: after the backfill, ZERO winners may remain with a NULL
-- boundary. RAISE (not a silent print) so a botched apply aborts the transaction
-- instead of shipping a half-repaired backlog.
DO $$
DECLARE
    n_null_dde INTEGER;
BEGIN
    SELECT COUNT(*) INTO n_null_dde FROM winners WHERE discovery_data_end IS NULL;
    IF n_null_dde > 0 THEN
        RAISE EXCEPTION '#869 backfill FAILED — % winners still have NULL discovery_data_end after backfill', n_null_dde;
    END IF;
    RAISE NOTICE '#869 backfill OK — 0 winners left with NULL discovery_data_end';
END $$;

COMMIT;
