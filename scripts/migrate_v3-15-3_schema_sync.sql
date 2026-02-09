-- V3.15.3: Sync DB parameter_schema with Python code
-- 9 of 15 strategies had stale schemas causing silent failures
-- ROOT CAUSE: DB schemas were never updated when Python code changed in V3.15+
--
-- Impact:
--   BROKEN (0 runs): keltner, bb_squeeze, stoch_pop, session_mom
--   DEGRADED (wrong param space): va, mr, orb, donchian
--   MISSING: trend_mtf (never inserted)
--   OK (correct): trend, rsi_bounce, vwap_bands, micro_scalp, bb_fade, grid_scalp

BEGIN;

-- ============================================================
-- 1. keltner: was {atr_mult, atr_period} (2 params)
--    now: {ema_period, atr_period, band_mult, slope_lookback, atr_ratio_threshold, tp_ticks, sl_ticks} (7 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "ema_period":          {"type": "int",   "min": 10,  "max": 30,  "default": 20},
  "atr_period":          {"type": "int",   "min": 7,   "max": 21,  "default": 14},
  "band_mult":           {"type": "float", "min": 1.0, "max": 3.0, "default": 2.0},
  "slope_lookback":      {"type": "int",   "min": 3,   "max": 10,  "default": 5},
  "atr_ratio_threshold": {"type": "float", "min": 0.8, "max": 1.5, "default": 1.0},
  "tp_ticks":            {"type": "int",   "min": 4,   "max": 200, "default": 40},
  "sl_ticks":            {"type": "int",   "min": 4,   "max": 100, "default": 20}
}'::jsonb WHERE id = 'keltner';

-- ============================================================
-- 2. bb_squeeze: was {kc_mult, bb_period} (2 params)
--    now: {bb_period, bb_std, squeeze_threshold, squeeze_bars, atr_ratio_threshold, tp_ticks, sl_ticks} (7 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "bb_period":           {"type": "int",   "min": 10,   "max": 30,   "default": 20},
  "bb_std":              {"type": "float", "min": 1.5,  "max": 2.5,  "default": 2.0},
  "squeeze_threshold":   {"type": "float", "min": 0.01, "max": 0.05, "default": 0.02},
  "squeeze_bars":        {"type": "int",   "min": 3,    "max": 10,   "default": 6},
  "atr_ratio_threshold": {"type": "float", "min": 0.8,  "max": 1.5,  "default": 1.0},
  "tp_ticks":            {"type": "int",   "min": 4,    "max": 200,  "default": 40},
  "sl_ticks":            {"type": "int",   "min": 4,    "max": 100,  "default": 20}
}'::jsonb WHERE id = 'bb_squeeze';

-- ============================================================
-- 3. stoch_pop: was {stoch_k, pop_threshold} (2 params)
--    now: {k_period, d_smooth, overbought, oversold, trend_ema, tp_ticks, sl_ticks} (7 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "k_period":   {"type": "int", "min": 5,  "max": 21,  "default": 14},
  "d_smooth":   {"type": "int", "min": 2,  "max": 5,   "default": 3},
  "overbought": {"type": "int", "min": 75, "max": 90,  "default": 80},
  "oversold":   {"type": "int", "min": 10, "max": 25,  "default": 20},
  "trend_ema":  {"type": "int", "min": 20, "max": 50,  "default": 20},
  "tp_ticks":   {"type": "int", "min": 4,  "max": 200, "default": 40},
  "sl_ticks":   {"type": "int", "min": 4,  "max": 100, "default": 20}
}'::jsonb WHERE id = 'stoch_pop';

-- ============================================================
-- 4. session_mom: was {min_move, asian_end} (2 params)
--    now: {asian_start, london_start, entry_window_min, filter_ticks, tp_ticks, sl_ticks} (6 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "asian_start":      {"type": "int", "min": 21, "max": 23,  "default": 22},
  "london_start":     {"type": "int", "min": 2,  "max": 4,   "default": 3},
  "entry_window_min": {"type": "int", "min": 30, "max": 90,  "default": 60},
  "filter_ticks":     {"type": "int", "min": 2,  "max": 10,  "default": 4},
  "tp_ticks":         {"type": "int", "min": 4,  "max": 200, "default": 40},
  "sl_ticks":         {"type": "int", "min": 4,  "max": 100, "default": 20}
}'::jsonb WHERE id = 'session_mom';

-- ============================================================
-- 5. va: was {lookback, std_mult, tp_ticks, sl_ticks} (4 params, SMA-based)
--    now: VWAP-based rewrite with 8 params
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "atr_period":     {"type": "int",   "min": 10,  "max": 30,  "default": 14},
  "band_mult":      {"type": "float", "min": 1.0, "max": 3.0, "default": 1.5},
  "min_session_bars": {"type": "int", "min": 20,  "max": 120, "default": 60},
  "rsi_period":     {"type": "int",   "min": 5,   "max": 21,  "default": 14},
  "rsi_oversold":   {"type": "float", "min": 20,  "max": 40,  "default": 30},
  "rsi_overbought": {"type": "float", "min": 60,  "max": 80,  "default": 70},
  "tp_ticks":       {"type": "int",   "min": 10,  "max": 200, "default": 40},
  "sl_ticks":       {"type": "int",   "min": 8,   "max": 100, "default": 25}
}'::jsonb WHERE id = 'va';

-- ============================================================
-- 6. mr: was {window, dev, tp_ticks(0-3000), sl_ticks(0-3000), exit_on_close} (5 params)
--    now: {window, dev, rsi_period, rsi_upper, rsi_lower, tp_ticks(4-200), sl_ticks(4-100)} (7 params)
--    Fixes: removes exit_on_close, adds RSI params, sane tp/sl ranges
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "window":     {"type": "int",   "min": 5,   "max": 250, "default": 20},
  "dev":        {"type": "float", "min": 0.5, "max": 5.0, "default": 2.0},
  "rsi_period": {"type": "int",   "min": 7,   "max": 21,  "default": 14},
  "rsi_upper":  {"type": "float", "min": 60,  "max": 85,  "default": 70},
  "rsi_lower":  {"type": "float", "min": 15,  "max": 40,  "default": 30},
  "tp_ticks":   {"type": "int",   "min": 4,   "max": 200, "default": 40},
  "sl_ticks":   {"type": "int",   "min": 4,   "max": 100, "default": 20}
}'::jsonb WHERE id = 'mr';

-- ============================================================
-- 7. orb: was {range_period, tp_ticks, sl_ticks} (3 params)
--    now: adds atr_ratio_threshold (4 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "range_period":        {"type": "int",   "min": 5,   "max": 60,  "default": 30},
  "atr_ratio_threshold": {"type": "float", "min": 0.8, "max": 1.5, "default": 1.0},
  "tp_ticks":            {"type": "int",   "min": 4,   "max": 200, "default": 40},
  "sl_ticks":            {"type": "int",   "min": 4,   "max": 100, "default": 20}
}'::jsonb WHERE id = 'orb';

-- ============================================================
-- 8. donchian: was {period, tp_ticks, sl_ticks} (3 params)
--    now: adds atr_ratio_threshold (4 params)
-- ============================================================
UPDATE strategy_types SET parameter_schema = '{
  "period":              {"type": "int",   "min": 10,  "max": 55,  "default": 20},
  "atr_ratio_threshold": {"type": "float", "min": 0.8, "max": 1.5, "default": 1.0},
  "tp_ticks":            {"type": "int",   "min": 4,   "max": 200, "default": 40},
  "sl_ticks":            {"type": "int",   "min": 4,   "max": 100, "default": 20}
}'::jsonb WHERE id = 'donchian';

-- ============================================================
-- 9. trend_mtf: INSERT (missing entirely from DB)
-- ============================================================
INSERT INTO strategy_types (id, name, description, category, parameter_schema, active)
VALUES (
  'trend_mtf',
  'Trend MTF',
  'EMA crossover with higher-timeframe trend confirmation',
  'trend_following',
  '{
    "fast_period":    {"type": "int", "min": 3,  "max": 20,  "default": 9},
    "slow_period":    {"type": "int", "min": 10, "max": 50,  "default": 21},
    "htf_ema_period": {"type": "int", "min": 10, "max": 50,  "default": 20},
    "tp_ticks":       {"type": "int", "min": 4,  "max": 200, "default": 40},
    "sl_ticks":       {"type": "int", "min": 4,  "max": 100, "default": 20}
  }'::jsonb,
  true
) ON CONFLICT (id) DO UPDATE SET
  parameter_schema = EXCLUDED.parameter_schema,
  name = EXCLUDED.name,
  description = EXCLUDED.description,
  category = EXCLUDED.category;

-- ============================================================
-- 10. Delete stale optimizer states (dimension mismatch guaranteed)
-- ============================================================
DELETE FROM optimizer_state
WHERE strategy_type_id IN (
  'keltner', 'bb_squeeze', 'stoch_pop', 'session_mom',
  'va', 'mr', 'orb', 'donchian'
);

-- ============================================================
-- 11. Delete stale space exhaustion tracking
-- ============================================================
DELETE FROM space_exhaustion
WHERE strategy_type_id IN (
  'keltner', 'bb_squeeze', 'stoch_pop', 'session_mom',
  'va', 'mr', 'orb', 'donchian'
);

COMMIT;

-- Verification query (run after migration):
-- SELECT id, jsonb_object_keys(parameter_schema) AS param, parameter_schema->jsonb_object_keys(parameter_schema) FROM strategy_types ORDER BY id;
-- Or simpler:
-- SELECT id, array_agg(k ORDER BY k) as params FROM strategy_types, jsonb_object_keys(parameter_schema) k GROUP BY id ORDER BY id;
