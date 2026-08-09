-- migrate_2026-08-09_1517_regime_label_union.sql
--
-- Issue #1517 (epic #1095) — persist regime-bucket LABEL IDENTITIES so archetype
-- pooling can union regime coverage across seats instead of maxing per-seat counts.
--
-- WHY: archetype_verify.pool_archetype_evidence computed pooled_regimes as
--   max(per-seat regime_buckets_covered)
-- A max can never exceed its largest input, so the archetype gate
-- "pooled_regimes >= 2" was mathematically identical to "some SINGLE contributing
-- seat spans >= 2 regimes" — re-imposing at the archetype layer exactly the
-- seat-level requirement #1174 demoted to a diagnostic. Two seats whose evidence
-- windows sat in a quiet and a volatile stretch respectively genuinely span two
-- regimes; the old computation reported one. It could not be fixed in code alone:
-- execution_verify built `regimes_seen` as a SET of labels and persisted only
-- len(regimes_seen), discarding the identities, so no consumer could reconstruct
-- the union.
--
-- WHAT: two nullable text columns carrying a canonical, sorted, comma-joined
-- subset of {chop, high_vol, low_vol, trend}:
--   live_strategies.regime_buckets_seen          — current per-seat label set
--   archetype_shadow_verdicts.seat_regime_labels — the same set frozen into the
--                                                  append-only lifetime ledger, so
--                                                  a rotated-out seat's regime
--                                                  evidence survives (#1326).
--
-- WHY text AND NOT jsonb: the value is a <=4-member closed set that every consumer
-- unions in Python — no jsonb operator or index is needed. The repo's Postgres
-- write pattern is CAST(:x AS jsonb), but that expression evaluates to the INTEGER
-- 0 under SQLite (`SELECT CAST('["a"]' AS jsonb)` -> 0; `jsonb` carries NUMERIC
-- affinity), and archetype_verify._insert_shadow_rows is exercised by a hermetic
-- in-memory SQLite DB-path test. Dialect-sniffing was explicitly rejected in
-- _load_lifetime_evidence, so one dialect-identical text column beats two code paths.
--
-- MEASURED IMPACT AT APPLY TIME: none. Every existing row is NULL, a NULL label set
-- decodes to the empty set, and the empty set contributes zero union members — so
-- pooled_regimes falls back to its pre-#1517 max() for all historical evidence. The
-- producer keeps max() as a FLOOR under the union, which makes the correction
-- provably monotone: a single seat's label set is a subset of the union, so
-- pooled_regimes can only ever RISE. No already-granted certificate can regress and
-- the gate does not loosen retroactively; it becomes correct as labelled evidence lands.
--
-- NO NEW LITERAL IN A CLOSED SET: both columns are new and unconstrained. Neither
-- table's existing CHECK constraints reference them, so no closed-set constraint
-- has to be widened first.
--
-- DEPLOY: apply BEFORE deploying scripts/execution_verify.py and
-- scripts/archetype_verify.py — both write the new columns, and a missing column
-- would make execution_verify's scoped per-seat UPDATE raise, while
-- archetype_verify's lifetime query would fail into the WARN path that silently
-- reverts pooling to current-run-only evidence.
--
-- ADDITIVE + IDEMPOTENT: both nullable columns are added only when absent; no
-- historical row is read or changed. Self-verify is structural/read-only.

\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE live_strategies ADD COLUMN IF NOT EXISTS regime_buckets_seen text;

COMMENT ON COLUMN live_strategies.regime_buckets_seen IS
    'Issue #1517: canonical sorted comma-joined regime labels (subset of chop,high_vol,low_vol,trend) behind regime_buckets_covered. Written unconditionally by execution_verify from the same recomputed set as the count, so the two can never disagree. NULL = pre-#1517 evidence or no classifiable session; contributes nothing to the archetype-level union.';

ALTER TABLE archetype_shadow_verdicts ADD COLUMN IF NOT EXISTS seat_regime_labels text;

COMMENT ON COLUMN archetype_shadow_verdicts.seat_regime_labels IS
    'Issue #1517: the seat regime label set frozen into the immutable per-run ledger so rotated-out seats keep contributing regime breadth to lifetime archetype pooling (#1326). Historical rows are intentionally NULL and unrecoverable — only the cardinality was ever persisted.';

-- ── Structural self-verify (RAISE on failure; never a row-write probe) ──
DO $$
DECLARE
    v_seat_column boolean;
    v_ledger_column boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'live_strategies' AND column_name = 'regime_buckets_seen'
    ) INTO v_seat_column;
    IF NOT v_seat_column THEN
        RAISE EXCEPTION 'live_strategies.regime_buckets_seen column was not created';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'archetype_shadow_verdicts' AND column_name = 'seat_regime_labels'
    ) INTO v_ledger_column;
    IF NOT v_ledger_column THEN
        RAISE EXCEPTION 'archetype_shadow_verdicts.seat_regime_labels column was not created';
    END IF;

    RAISE NOTICE '#1517 regime-label union columns present on live_strategies and archetype_shadow_verdicts';
END $$;

COMMIT;
