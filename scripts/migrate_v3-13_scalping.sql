-- Ralph Trades V3.13 Migration: Scalping Suite
-- Adds new scalping strategies designed for Phase 2/3 consistency compliance
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f migrate_v3-13_scalping.sql

BEGIN;

-- ============================================================================
-- PHASE 1: Add new scalping strategy types
-- ============================================================================

-- rsi_bounce: RSI extremes + band touch + rejection confirmation
INSERT INTO strategy_types (id, name, category, parameter_schema, active)
VALUES (
    'rsi_bounce',
    'RSI Bounce',
    'mean_reversion',
    '{
        "rsi_period": {"type": "int", "min": 5, "max": 14, "default": 8},
        "rsi_oversold": {"type": "float", "min": 20, "max": 35, "default": 28},
        "rsi_overbought": {"type": "float", "min": 65, "max": 80, "default": 72},
        "ema_period": {"type": "int", "min": 10, "max": 50, "default": 20},
        "atr_period": {"type": "int", "min": 5, "max": 20, "default": 10},
        "band_mult": {"type": "float", "min": 1.0, "max": 3.0, "default": 1.8},
        "tp_ticks": {"type": "int", "min": 4, "max": 20, "default": 10},
        "sl_ticks": {"type": "int", "min": 4, "max": 15, "default": 8}
    }'::jsonb,
    true
)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    parameter_schema = EXCLUDED.parameter_schema,
    active = EXCLUDED.active;

-- vwap_bands: VWAP deviation mean reversion
INSERT INTO strategy_types (id, name, category, parameter_schema, active)
VALUES (
    'vwap_bands',
    'VWAP Bands',
    'mean_reversion',
    '{
        "band_std": {"type": "float", "min": 1.5, "max": 3.5, "default": 2.0},
        "min_bars": {"type": "int", "min": 30, "max": 120, "default": 60},
        "use_rsi_confirm": {"type": "bool", "default": true},
        "rsi_period": {"type": "int", "min": 5, "max": 14, "default": 8},
        "rsi_oversold": {"type": "float", "min": 25, "max": 40, "default": 35},
        "rsi_overbought": {"type": "float", "min": 60, "max": 75, "default": 65},
        "tp_ticks": {"type": "int", "min": 6, "max": 30, "default": 12},
        "sl_ticks": {"type": "int", "min": 6, "max": 20, "default": 10}
    }'::jsonb,
    true
)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    parameter_schema = EXCLUDED.parameter_schema,
    active = EXCLUDED.active;

-- micro_scalp: Trend micro-pullback scalping
INSERT INTO strategy_types (id, name, category, parameter_schema, active)
VALUES (
    'micro_scalp',
    'Micro Scalp',
    'trend_following',
    '{
        "fast_ema": {"type": "int", "min": 5, "max": 15, "default": 8},
        "slow_ema": {"type": "int", "min": 15, "max": 40, "default": 21},
        "rsi_period": {"type": "int", "min": 5, "max": 14, "default": 7},
        "rsi_pullback_long": {"type": "float", "min": 35, "max": 50, "default": 45},
        "rsi_pullback_short": {"type": "float", "min": 50, "max": 65, "default": 55},
        "tp_ticks": {"type": "int", "min": 4, "max": 15, "default": 8},
        "sl_ticks": {"type": "int", "min": 4, "max": 12, "default": 6}
    }'::jsonb,
    true
)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    parameter_schema = EXCLUDED.parameter_schema,
    active = EXCLUDED.active;

-- bb_fade: Bollinger Band fade scalping
INSERT INTO strategy_types (id, name, category, parameter_schema, active)
VALUES (
    'bb_fade',
    'BB Fade',
    'mean_reversion',
    '{
        "bb_period": {"type": "int", "min": 10, "max": 30, "default": 20},
        "bb_std": {"type": "float", "min": 1.5, "max": 3.0, "default": 2.0},
        "rsi_period": {"type": "int", "min": 5, "max": 14, "default": 8},
        "rsi_oversold": {"type": "float", "min": 20, "max": 40, "default": 30},
        "rsi_overbought": {"type": "float", "min": 60, "max": 80, "default": 70},
        "require_close_inside": {"type": "bool", "default": false},
        "tp_ticks": {"type": "int", "min": 6, "max": 20, "default": 12},
        "sl_ticks": {"type": "int", "min": 6, "max": 15, "default": 10}
    }'::jsonb,
    true
)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    parameter_schema = EXCLUDED.parameter_schema,
    active = EXCLUDED.active;

-- grid_scalp: High-frequency range grid trading
INSERT INTO strategy_types (id, name, category, parameter_schema, active)
VALUES (
    'grid_scalp',
    'Grid Scalp',
    'mean_reversion',
    '{
        "range_period": {"type": "int", "min": 20, "max": 100, "default": 50},
        "atr_period": {"type": "int", "min": 10, "max": 30, "default": 14},
        "atr_range_mult": {"type": "float", "min": 0.5, "max": 1.5, "default": 0.8},
        "grid_atr_mult": {"type": "float", "min": 0.3, "max": 1.0, "default": 0.5},
        "num_levels": {"type": "int", "min": 2, "max": 5, "default": 3},
        "tp_ticks": {"type": "int", "min": 3, "max": 10, "default": 6},
        "sl_ticks": {"type": "int", "min": 4, "max": 12, "default": 8}
    }'::jsonb,
    true
)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    parameter_schema = EXCLUDED.parameter_schema,
    active = EXCLUDED.active;

-- ============================================================================
-- PHASE 2: Verify insertion
-- ============================================================================

-- Count strategy types after migration
DO $$
DECLARE
    strat_count INTEGER;
    strat_id TEXT;
BEGIN
    SELECT COUNT(*) INTO strat_count FROM strategy_types WHERE active = true;
    RAISE NOTICE 'Total active strategy types after migration: %', strat_count;
    
    -- List new strategies
    RAISE NOTICE 'V3.13 Scalping strategies:';
    FOR strat_id IN 
        SELECT id FROM strategy_types WHERE id IN ('rsi_bounce', 'vwap_bands', 'micro_scalp', 'bb_fade', 'grid_scalp')
    LOOP
        RAISE NOTICE '  - %', strat_id;
    END LOOP;
END $$;

COMMIT;

-- ============================================================================
-- Verification queries (run manually after migration)
-- ============================================================================

-- Check new strategies exist
-- SELECT id, name, category FROM strategy_types WHERE id IN ('rsi_bounce', 'vwap_bands');

-- List all active strategies
-- SELECT id, name, category FROM strategy_types WHERE active = true ORDER BY id;
