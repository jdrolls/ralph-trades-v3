-- migrate_2026-06-16_instrument_sl_floor.sql
--
-- Issue #653 (Component 1) — per-instrument MINIMUM stop-loss floor as the single
-- source of truth for the fail-closed RTH deploy gate + the live-trading-check.sh
-- canary + the refresh_bench enroll/promote guards.
--
-- WHY: a too-tight stop on a fast index future (e.g. a 5-tick RTY/YM ORB) + the
-- ~3.5s order round-trip latency means the market can move more than the stop
-- distance adverse between the entry fill and the protective-stop acceptance, so
-- the resolved stop lands on the WRONG side of the market and NinjaTrader rejects
-- it ("buy-stop below market" / "sell-stop above market"). The position then sits
-- naked until reconcile. This is the root cause behind #574. The fix is a general,
-- always-on, per-instrument minimum stop floor enforced at every deploy path.
--
-- DERIVATION (mirrors the Gate D non-RTH math in engine/src/core/session_deploy_gate.py
-- so the two share the floor shape, NOT the predicate — #599/#636):
--
--   min_sl_ticks = GREATEST(
--       STRUCTURAL_MIN_SL_TICKS,                       -- = 4 (absolute floor; no stop tighter)
--       CEIL( K * (slippage_pessimistic_ticks + SPREAD) )   -- K=2, SPREAD=1
--   )
--
--   * K = 2 mirrors session_deploy_gate.DEFAULT_TIGHT_STOP_K (a hard safety multiplier;
--     the latency-window adverse move over a 3.5s gap of continuous adverse drift can
--     exceed a single-fill slip, so 2x the pessimistic entry slip is the conservative
--     proxy until the latency-companion issue measures it directly).
--   * SPREAD = 1 tick = session_deploy_gate.DEFAULT_SPREAD_TICKS — the STRUCTURAL MINIMUM
--     spread (no market is tighter than one tick); it can only ADD to the floor.
--   * slippage_pessimistic_ticks is the per-instrument conservative entry slip already
--     stored on `instruments` (NOT NULL in the schema; the conservative-fill basis).
--   * The #83 cross-broker doctrine (sl_ticks >= 2 * median_cross_broker_slip, where
--     `slippage_ticks` is the median proxy) is AUTOMATICALLY SATISFIED: since
--     slippage_pessimistic_ticks >= slippage_ticks always, 2*(pess+1) >= 2*median, so
--     the K-term dominates the #83 term and folds it in. No separate term needed.
--
-- A seat is SUB-FLOOR (un-deployable) iff its winner's sl_ticks < min_sl_ticks for its
-- instrument, OR the floor is UNKNOWN (instrument missing / pess NULL) — consumers
-- treat an absent floor as fail-CLOSED (block), never allow.
--
-- ADDITIVE + IDEMPOTENT: CREATE OR REPLACE VIEW — no table touched, no row mutated, no
-- existing column added/dropped. Computed from existing `instruments` columns so there
-- is no stored value to go stale; if a slippage figure is re-tuned the floor follows.
-- ZERO live-trading behavior change on apply: nothing reads the view until the
-- refresh_bench guards (new-deploy only) and the Gate 14 canary (alert-only) ship.
--
-- Self-verify is STRUCTURAL (catalog probe + RAISE), never a row-write probe, so the
-- apply can never abort on an unrelated NOT NULL / trigger side-effect.

\set ON_ERROR_STOP on

BEGIN;

CREATE OR REPLACE VIEW instrument_sl_floor AS
SELECT
    i.id AS instrument_id,
    -- See header for the K=2, SPREAD=1, STRUCTURAL_MIN=4 derivation. CEIL keeps the
    -- floor an integer tick count; ::int casts the numeric CEIL result back to int.
    GREATEST(
        4,
        CEIL(2.0 * (i.slippage_pessimistic_ticks + 1))::int
    )::int AS min_sl_ticks
FROM instruments i
WHERE i.slippage_pessimistic_ticks IS NOT NULL;   -- pess NULL -> no row -> consumers fail-closed

COMMENT ON VIEW instrument_sl_floor IS
    'Issue #653: per-instrument minimum stop-loss floor (ticks) = GREATEST(4, ceil(2*(slippage_pessimistic_ticks+1))). Single source of truth for the RTH deploy gate (refresh_bench enroll/promote), the live-trading-check.sh Gate 14 canary, and discovery. A winner with sl_ticks below its instrument floor is un-deployable (stop-through-market reject risk). Absent row => floor unknown => fail-closed.';

-- ── Structural self-verify (RAISE on failure; never a row-write probe) ──
DO $$
DECLARE
    v_exists boolean;
    v_rty    int;
    v_ym     int;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_views WHERE viewname = 'instrument_sl_floor'
    ) INTO v_exists;
    IF NOT v_exists THEN
        RAISE EXCEPTION 'instrument_sl_floor view was not created';
    END IF;

    -- Spot-check the derivation against the two named offenders' instruments if present
    -- (read-only SELECT against existing rows; skipped silently if the instrument is absent
    -- so this stays portable to a minimal test DB). RTY.v.0 pess=4 -> floor 10; YM.v.0
    -- pess=3 -> floor 8. A drift here means the GREATEST/CEIL math changed.
    SELECT min_sl_ticks INTO v_rty FROM instrument_sl_floor WHERE instrument_id = 'RTY.v.0';
    IF v_rty IS NOT NULL AND v_rty <> 10 THEN
        RAISE EXCEPTION 'instrument_sl_floor RTY.v.0 expected 10, got %', v_rty;
    END IF;
    SELECT min_sl_ticks INTO v_ym FROM instrument_sl_floor WHERE instrument_id = 'YM.v.0';
    IF v_ym IS NOT NULL AND v_ym <> 8 THEN
        RAISE EXCEPTION 'instrument_sl_floor YM.v.0 expected 8, got %', v_ym;
    END IF;

    RAISE NOTICE 'instrument_sl_floor self-verify OK (RTY=% YM=%)', v_rty, v_ym;
END $$;

COMMIT;
