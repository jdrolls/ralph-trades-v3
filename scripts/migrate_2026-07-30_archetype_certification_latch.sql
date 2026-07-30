-- migrate_2026-07-30_archetype_certification_latch.sql
--
-- Issue #1326 — retain lifetime per-seat regime evidence and record when an
-- archetype remains certified by its durable certification latch.
--
-- WHY: archetype_shadow_verdicts is the immutable per-run/per-seat ledger. A
-- currently disabled or reset seat must not erase evidence already earned under
-- the certificate's execution fingerprint; only new divergence may reopen it.
--
-- MEASURED IMPACT: production history restores MNQ|standard|stop_breakout|wide
-- and NQ|standard|stop_breakout|wide to certified under lifetime pooling. No
-- historical per-seat regimes can be backfilled; the producer uses historical
-- pooled_regimes until future rows populate seat_regimes.
--
-- DEPLOY: apply before deploying scripts/archetype_verify.py so its new shadow
-- row column and latch timestamp are accepted.
--
-- ADDITIVE + IDEMPOTENT: both nullable columns are added only when absent; no
-- historical rows are changed. Self-verify is structural/read-only.

\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS seat_regimes integer;

COMMENT ON COLUMN archetype_shadow_verdicts.seat_regimes IS
    'Issue #1326: per-seat regime coverage captured in the immutable archetype shadow ledger; historical NULL is intentionally unrecoverable.';

-- seat_t2 was NEVER created despite seat_t0/seat_t1 existing and the producer holding the
-- value: _insert_shadow_rows simply never wrote it. #1326's lifetime pooling reads per-seat
-- t2 as a diagnostic, and an absent column would make the whole lifetime query throw — which
-- _load_lifetime_evidence catches into a WARN + empty result, silently reverting the archetype
-- verifier to current-run-only pooling. The column is added here so the query is real.
ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS seat_t2 integer;

COMMENT ON COLUMN archetype_shadow_verdicts.seat_t2 IS
    'Issue #1326: per-seat tier-2 fill count in the immutable archetype shadow ledger; diagnostic only (no gate reads it). Historical rows are NULL because the producer never wrote this column before 2026-07-30.';

ALTER TABLE archetype_verdicts ADD COLUMN IF NOT EXISTS latched_at timestamp without time zone;

COMMENT ON COLUMN archetype_verdicts.latched_at IS
    'Issue #1326: producer run time at which durable certification retained this key despite a failing current pooled gate; NULL means current evidence certified it or it is not certified.';

-- Do not add a CHECK for archetype_certificate_events.event_type: the event stream
-- intentionally accepts future lifecycle literals, including #1326's latched.

-- ── Structural self-verify (RAISE on failure; never a row-write probe) ──
DO $$
DECLARE
    v_shadow_column boolean;
    v_seat_t2_column boolean;
    v_latch_column boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'archetype_shadow_verdicts' AND column_name = 'seat_regimes'
    ) INTO v_shadow_column;
    IF NOT v_shadow_column THEN
        RAISE EXCEPTION 'archetype_shadow_verdicts.seat_regimes column was not created';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'archetype_shadow_verdicts' AND column_name = 'seat_t2'
    ) INTO v_seat_t2_column;
    IF NOT v_seat_t2_column THEN
        RAISE EXCEPTION 'archetype_shadow_verdicts.seat_t2 column was not created';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'archetype_verdicts' AND column_name = 'latched_at'
    ) INTO v_latch_column;
    IF NOT v_latch_column THEN
        RAISE EXCEPTION 'archetype_verdicts.latched_at column was not created';
    END IF;

    RAISE NOTICE 'issue #1326 archetype certification latch columns verified';
END $$;

COMMIT;
