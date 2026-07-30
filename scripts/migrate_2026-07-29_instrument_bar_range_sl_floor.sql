-- migrate_2026-07-29_instrument_bar_range_sl_floor.sql
--
-- Issue #1336 — extend the per-instrument minimum stop-loss floor with measured
-- one-minute noise amplitude, after live seat 755's PL.v.0 ORB (sl_ticks=14) had its
-- protective sell stop rejected as "sell stop orders can't be placed above the market".
-- Price traversed the stop between entry fill and stop-leg submission; the position was
-- naked for 50 minutes and lost $330 against its designed $70 cap.
--
-- WHY: the existing #653 slippage-only floor did not see ordinary intraminute movement:
-- PL's floor was 10, so 14 ticks passed despite PL's median one-minute range being 20
-- ticks. A stop inside typical noise can traverse during the seconds-long fill-to-stop
-- acceptance window and land on the wrong side of market, causing NinjaTrader rejection.
--
-- DERIVATION:
--
--   min_sl_ticks = GREATEST(
--       4,                                              -- absolute structural minimum
--       CEIL(2.0 * (slippage_pessimistic_ticks + 1)),  -- #653 pessimistic-slip term
--       COALESCE(median_1m_range_ticks, 0)             -- typical 1m noise amplitude
--   )
--
-- One median one-minute bar range is the bar-range term because the stop must survive a
-- typical minute: the traversal window between fill and stop acceptance is seconds, and
-- 1m range is the noise-amplitude proxy at that horizon. Measurements were produced by
-- scripts/measure_median_bar_range.py over
-- engine/data/nt_exports/<SYM>_<CONTRACT>_1min.txt on ralph-discovery, 2026-07-29,
-- using the two most recent contract files per symbol, bars with volume >= 10, and the
-- median of (high-low)/tick_size. Symbols without recent exports (6A, 6B, 6J, 6S, M6E,
-- SIL, MBT, ZC, ZS) deliberately remain NULL and retain the slippage-only floor.
--
-- MEASURED IMPACT (against prod): newly blocked winners are PL 194/1571, NQ 76/1905,
-- GC 96/1910, and YM 31/1972; zero everywhere else (~1.4% of the pool). Exactly two
-- currently enabled seats become sub-floor: 755 and 391, both PL with sl_ticks=14, the
-- two seats in this incident.
--
-- DEPLOY: gotcha #1 — this changes the effective discovery search space. After apply on
-- ralph-discovery, run TRUNCATE optimizer_state; and restart the engine.
--
-- ADDITIVE + IDEMPOTENT: the column is added only if absent, measured values are updated
-- only when changed, and the view is replaced. Self-verify is structural/read-only so
-- apply never uses a row-write probe.

\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE instruments ADD COLUMN IF NOT EXISTS median_1m_range_ticks integer;

COMMENT ON COLUMN instruments.median_1m_range_ticks IS
    'Measured median 1-minute bar range in ticks ((high-low)/tick_size), the noise-amplitude basis of the instrument_sl_floor bar-range term. NULL means unmeasured, contributes nothing to the floor, and preserves the slippage-only floor. Reproduce with scripts/measure_median_bar_range.py.';

UPDATE instruments i
   SET median_1m_range_ticks = m.med
  FROM (VALUES
    ('6C',1),('CL',3),('ES',5),('GC',14),('HG',6),('M2K',8),('M6A',1),('MCL',3),
    ('MES',5),('MGC',18),('MNG',8),('MNQ',25),('MYM',10),('NG',6),('NQ',24),
    ('PL',20),('QM',2),('RTY',8),('SI',9),('UB',1),('YM',9),('ZB',1),('ZF',1),
    ('ZN',1),('ZT',1)
  ) AS m(sym, med)
 WHERE split_part(i.id, '.', 1) = m.sym
   AND (i.median_1m_range_ticks IS DISTINCT FROM m.med);

CREATE OR REPLACE VIEW instrument_sl_floor AS
SELECT
    i.id AS instrument_id,
    -- COALESCE is load-bearing: a bare NULL makes GREATEST return NULL and consumers'
    -- int(row[0]) fail. Zero preserves precisely the prior slippage-only floor for an
    -- unmeasured instrument; this term can add to a floor but can never relax or break it.
    GREATEST(
        4,
        CEIL(2.0 * (i.slippage_pessimistic_ticks + 1))::int,
        COALESCE(i.median_1m_range_ticks, 0)
    )::int AS min_sl_ticks
FROM instruments i
WHERE i.slippage_pessimistic_ticks IS NOT NULL;   -- pess NULL -> no row -> consumers fail-closed

COMMENT ON VIEW instrument_sl_floor IS
    'Issue #1336/#653: per-instrument minimum stop-loss floor (ticks) = GREATEST(4, ceil(2*(slippage_pessimistic_ticks+1)), COALESCE(median_1m_range_ticks, 0)). The bar-range term is the measured median 1-minute noise amplitude; NULL contributes zero and retains the prior slippage-only floor. Single source of truth for the RTH deploy gate (refresh_bench enroll/promote), the live-trading-check.sh Gate 14 canary, and discovery. A winner with sl_ticks below its instrument floor is un-deployable (stop-through-market reject risk). Absent row => floor unknown => fail-closed.';

-- ── Structural self-verify (RAISE on failure; never a row-write probe) ──
DO $$
DECLARE
    v_column_exists boolean;
    v_view_exists   boolean;
    v_expected      record;
    v_actual        int;
    v_pl_before     int;
    v_pl_after      int;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_name = 'instruments'
          AND column_name = 'median_1m_range_ticks'
    ) INTO v_column_exists;
    IF NOT v_column_exists THEN
        RAISE EXCEPTION 'instruments.median_1m_range_ticks column was not created';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM pg_views WHERE viewname = 'instrument_sl_floor'
    ) INTO v_view_exists;
    IF NOT v_view_exists THEN
        RAISE EXCEPTION 'instrument_sl_floor view was not created';
    END IF;

    -- Spot-check measured bar-range floors and slippage-dominated floors, each silently
    -- skipped when absent so this remains portable to a minimal test DB.
    FOR v_expected IN
        SELECT * FROM (VALUES
            ('PL.v.0', 20), ('NQ.v.0', 24), ('MNQ.v.0', 25), ('MGC.v.0', 18),
            ('GC.v.0', 14), ('MYM.v.0', 10), ('YM.v.0', 9), ('RTY.v.0', 10),
            ('CL.v.0', 12), ('SI.v.0', 10), ('ES.v.0', 6), ('ZN.v.0', 4)
        ) AS expected(instrument_id, min_sl_ticks)
    LOOP
        SELECT min_sl_ticks INTO v_actual
        FROM instrument_sl_floor
        WHERE instrument_id = v_expected.instrument_id;
        IF v_actual IS NOT NULL AND v_actual <> v_expected.min_sl_ticks THEN
            RAISE EXCEPTION 'instrument_sl_floor % expected %, got %',
                v_expected.instrument_id, v_expected.min_sl_ticks, v_actual;
        END IF;
    END LOOP;

    SELECT GREATEST(4, CEIL(2.0 * (slippage_pessimistic_ticks + 1))::int)
    INTO v_pl_before
    FROM instruments
    WHERE id = 'PL.v.0';
    SELECT min_sl_ticks INTO v_pl_after
    FROM instrument_sl_floor
    WHERE instrument_id = 'PL.v.0';

    RAISE NOTICE 'instrument_sl_floor self-verify OK (PL slippage-only=% bar-range=%)',
        v_pl_before, v_pl_after;
END $$;

COMMIT;
