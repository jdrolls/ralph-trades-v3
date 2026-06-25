-- ============================================================================
-- #751 [execution] AC-3 follow-up — persist detect_lag_s / detect_method to DB
-- ============================================================================
-- The AC-3 detection-lag telemetry (#654: detect_method=db|ct_rest, detect_lag_s,
-- db_poll_count) currently lives ONLY in the ralph-live journal. journald
-- retention is finite (~14 days), the data can't be joined to fills/fidelity
-- tables, and every analysis is `ssh dora | journalctl | grep`.
--
-- WHAT THIS MIGRATION ADDS
--   fill_detection_metrics — append-only, one row per fast-poll entry-fill
--   detection (the `fast_poll_entry_fill_detected` log event in
--   engine/src/live/executor.py). Keyed by live_order_id (the entry order),
--   which equals live_fills.live_order_id / live_orders.id — so detection lag
--   joins straight to the fill and the fidelity tables.
--
-- SAFETY POSTURE
--   * Pure instrumentation. No money-path/strategy-param behaviour. The executor
--     writes this row best-effort (wrapped, never raises) AFTER it has already
--     logged the detection — a write failure cannot affect order booking.
--   * Append-only: no UPDATE/DELETE of existing rows; no existing table altered.
--   * No FK constraint by design — the write must stay fully decoupled from the
--     live_orders lifecycle so a constraint race can never make the insert raise
--     inside the executor. live_order_id is a documented (un-enforced) join key,
--     matching the l3_fidelity_events / archetype_shadow append-only-audit style.
--   * Idempotent: CREATE TABLE / INDEX IF NOT EXISTS.
--   * Forward-looking only: no backfill (journal-only history is acceptable).
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS fill_detection_metrics (
    id                BIGSERIAL PRIMARY KEY,
    detected_at       TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
    -- Join key: equals live_orders.id / live_fills.live_order_id (the entry order
    -- whose fill was detected). Un-enforced FK so the instrumentation write stays
    -- decoupled from the live_orders lifecycle.
    live_order_id     INTEGER NOT NULL,
    strategy_id       INTEGER NOT NULL,
    instrument        VARCHAR NOT NULL,
    -- Which detection path won. Closed set (the #654 two paths); CHECK is additive
    -- — extend the IN-list if a new detect path is added (the enum-column gotcha:
    -- a new producer literal must be added here too or the INSERT rejects).
    detect_method     VARCHAR NOT NULL CHECK (detect_method IN ('db', 'ct_rest')),
    -- Seconds from the fast-poll start to detection (the #654 detect_lag_s).
    detect_lag_s      DOUBLE PRECISION,
    -- How many 200 ms DB checks were made before detection (the #654 db_poll_count).
    db_poll_count     INTEGER,
    -- Seconds from the order's placed_at to detection (-1.0 when uncomputable).
    lag_from_placed_s DOUBLE PRECISION,
    -- The fill-price provenance tag (book / ct_suspect / ...) for context.
    fill_source       VARCHAR
);

-- Time-window scans (the AC-3 db-vs-ct_rest distribution over recent fills).
CREATE INDEX IF NOT EXISTS idx_fill_detection_metrics_detected_at
    ON fill_detection_metrics (detected_at DESC);
-- Join to fills / strategy-scoped analysis.
CREATE INDEX IF NOT EXISTS idx_fill_detection_metrics_order
    ON fill_detection_metrics (live_order_id);
CREATE INDEX IF NOT EXISTS idx_fill_detection_metrics_strategy
    ON fill_detection_metrics (strategy_id);

COMMENT ON TABLE fill_detection_metrics IS
    'Issue #751: append-only per-fast-poll-detection record of #654 AC-3
     telemetry (detect_method, detect_lag_s, db_poll_count). One row per
     fast_poll_entry_fill_detected event. live_order_id joins live_orders.id /
     live_fills.live_order_id. Instrumentation only — written best-effort by the
     executor and never affecting order booking.';

-- Structural self-verify (no business-row writes). RAISEs on a bad install.
DO $$
DECLARE
    has_table boolean;
    missing   text;
    has_check boolean;
BEGIN
    SELECT EXISTS(
        SELECT 1 FROM information_schema.tables
         WHERE table_name = 'fill_detection_metrics' AND table_schema = current_schema()
    ) INTO has_table;
    IF NOT has_table THEN
        RAISE EXCEPTION '#751 migration FAILED — fill_detection_metrics table missing';
    END IF;

    SELECT string_agg(col, ', ') INTO missing
    FROM unnest(ARRAY[
        'live_order_id','strategy_id','instrument','detect_method',
        'detect_lag_s','db_poll_count','lag_from_placed_s','fill_source','detected_at'
    ]) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'fill_detection_metrics' AND column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION '#751 migration FAILED — fill_detection_metrics missing columns: %', missing;
    END IF;

    SELECT EXISTS(
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'fill_detection_metrics'::regclass AND contype = 'c'
           AND pg_get_constraintdef(oid) LIKE '%ct_rest%'
    ) INTO has_check;
    IF NOT has_check THEN
        RAISE EXCEPTION '#751 migration FAILED — detect_method CHECK constraint missing/incomplete';
    END IF;

    RAISE NOTICE '#751 migration OK — fill_detection_metrics (9 cols, detect_method CHECK, 3 indexes)';
END $$;

COMMIT;
