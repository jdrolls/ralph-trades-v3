-- Ralph V4.0 Database Migration
-- Creates all new tables for live trading, performance monitoring, and Tradovate integration
-- Run: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v4-0_all.sql

BEGIN;

-- ============================================================================
-- 1. Modify existing tables
-- ============================================================================

-- Add live_enabled flag to winners
ALTER TABLE winners ADD COLUMN IF NOT EXISTS live_enabled BOOLEAN DEFAULT FALSE;

-- Add tradovate_symbol to instruments (may differ from databento/NT symbol)
ALTER TABLE instruments ADD COLUMN IF NOT EXISTS tradovate_symbol VARCHAR(20);

-- ============================================================================
-- 2. Performance Monitoring (Phase 2)
-- ============================================================================

CREATE TABLE IF NOT EXISTS winner_performance (
    id SERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    eval_date DATE NOT NULL,

    -- Current metrics (re-evaluated)
    current_net_profit DECIMAL,
    current_sharpe DECIMAL,
    current_profit_factor DECIMAL,
    current_max_drawdown DECIMAL,
    current_win_rate DECIMAL,
    current_total_trades INTEGER,

    -- Apex scores (re-evaluated)
    current_p1_pass_rate DECIMAL,
    current_p2_pass_rate DECIMAL,
    current_p3_pass_rate DECIMAL,
    current_apex_score DECIMAL,

    -- Comparison to original
    profit_delta DECIMAL,
    sharpe_delta DECIMAL,
    apex_score_delta DECIMAL,

    -- Status
    degradation_flag BOOLEAN DEFAULT FALSE,
    degradation_reason TEXT,

    created_at TIMESTAMP DEFAULT NOW(),

    UNIQUE(winner_id, eval_date)
);

CREATE INDEX IF NOT EXISTS idx_winner_performance_winner_id ON winner_performance(winner_id);
CREATE INDEX IF NOT EXISTS idx_winner_performance_eval_date ON winner_performance(eval_date);
CREATE INDEX IF NOT EXISTS idx_winner_performance_degradation ON winner_performance(degradation_flag) WHERE degradation_flag = TRUE;

-- ============================================================================
-- 3. Live Trading Tables (Phase 3)
-- ============================================================================

-- Tradovate SIM accounts
CREATE TABLE IF NOT EXISTS sim_accounts (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    tradovate_account_id VARCHAR(30) NOT NULL,
    environment VARCHAR(10) DEFAULT 'demo',
    is_active BOOLEAN DEFAULT TRUE,
    balance DECIMAL DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

-- Live-enabled strategies with their configuration
CREATE TABLE IF NOT EXISTS live_strategies (
    id SERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id),
    sim_account_id INTEGER NOT NULL REFERENCES sim_accounts(id),

    -- Configuration
    is_enabled BOOLEAN DEFAULT FALSE,
    contract_size DECIMAL DEFAULT 1.0,
    max_positions INTEGER DEFAULT 1,

    -- Session config (NULL = use strategy default from backtest)
    session_start TIME,
    session_end TIME,
    trading_days VARCHAR(20) DEFAULT 'Mon,Tue,Wed,Thu,Fri',

    -- Risk limits
    daily_loss_limit DECIMAL DEFAULT 500,
    max_drawdown DECIMAL DEFAULT 2000,

    -- State
    current_position INTEGER DEFAULT 0,
    daily_pnl DECIMAL DEFAULT 0,
    total_pnl DECIMAL DEFAULT 0,
    last_signal_time TIMESTAMP,
    last_trade_date DATE,

    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),

    UNIQUE(winner_id, sim_account_id)
);

CREATE INDEX IF NOT EXISTS idx_live_strategies_enabled ON live_strategies(is_enabled) WHERE is_enabled = TRUE;

-- Order history
CREATE TABLE IF NOT EXISTS live_orders (
    id SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),
    tradovate_order_id INTEGER,

    -- Order details
    contract_symbol VARCHAR(20) NOT NULL,
    action VARCHAR(10) NOT NULL,
    order_type VARCHAR(20) NOT NULL,
    quantity INTEGER NOT NULL,
    price DECIMAL,
    stop_price DECIMAL,

    -- Status
    status VARCHAR(20) NOT NULL DEFAULT 'Pending',
    filled_quantity INTEGER DEFAULT 0,
    avg_fill_price DECIMAL,

    -- Timestamps
    created_at TIMESTAMP DEFAULT NOW(),
    filled_at TIMESTAMP,
    cancelled_at TIMESTAMP,

    -- Metadata
    signal_reason TEXT,
    error_message TEXT,
    effective_account TEXT
);

CREATE INDEX IF NOT EXISTS idx_live_orders_strategy ON live_orders(live_strategy_id);
CREATE INDEX IF NOT EXISTS idx_live_orders_status ON live_orders(status);
CREATE INDEX IF NOT EXISTS idx_live_orders_created ON live_orders(created_at);

-- Position tracking
CREATE TABLE IF NOT EXISTS live_positions (
    id SERIAL PRIMARY KEY,
    live_strategy_id INTEGER NOT NULL REFERENCES live_strategies(id),

    contract_symbol VARCHAR(20) NOT NULL,
    quantity INTEGER NOT NULL,
    avg_entry_price DECIMAL NOT NULL,
    current_price DECIMAL,
    unrealized_pnl DECIMAL DEFAULT 0,

    -- Protective orders (TEXT — CrossTrade order IDs are UUID hex strings; issue #141)
    stop_order_id TEXT,
    take_profit_order_id TEXT,

    opened_at TIMESTAMP DEFAULT NOW(),
    closed_at TIMESTAMP,
    realized_pnl DECIMAL,
    effective_account TEXT
);

CREATE INDEX IF NOT EXISTS idx_live_positions_strategy ON live_positions(live_strategy_id);
CREATE INDEX IF NOT EXISTS idx_live_positions_open ON live_positions(closed_at) WHERE closed_at IS NULL;

-- Fill details
CREATE TABLE IF NOT EXISTS live_fills (
    id SERIAL PRIMARY KEY,
    live_order_id INTEGER NOT NULL REFERENCES live_orders(id),
    tradovate_fill_id INTEGER,

    quantity INTEGER NOT NULL,
    price DECIMAL NOT NULL,
    fee DECIMAL DEFAULT 0,

    filled_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_live_fills_order ON live_fills(live_order_id);

-- ============================================================================
-- 4. Insert new Apex instruments (if not already present)
-- ============================================================================

-- Only insert instruments that don't already exist
INSERT INTO instruments (id, symbol, tradovate_symbol, tick_size, tick_value, point_value, fee, slippage_ticks, slippage_pessimistic_ticks, family, active)
VALUES
    -- Equity Indices (fill in any missing)
    ('YM', 'YM', 'YMH6', 1.0, 5.0, 5.0, 2.50, 2, 4, 'indices', TRUE),
    ('MYM', 'MYM', 'MYMH6', 1.0, 0.5, 0.5, 0.62, 2, 4, 'indices', TRUE),
    ('RTY', 'RTY', 'RTYH6', 0.1, 5.0, 50.0, 2.50, 2, 4, 'indices', TRUE),
    ('M2K', 'M2K', 'M2KH6', 0.1, 0.5, 5.0, 0.62, 2, 4, 'indices', TRUE),
    -- Metals
    ('HG', 'HG', 'HGH6', 0.0005, 12.50, 25000.0, 2.50, 2, 4, 'metals', TRUE),
    ('SIL', 'SIL', 'SILH6', 0.005, 5.0, 1000.0, 1.25, 2, 4, 'metals', TRUE),
    -- Energy
    ('MNG', 'MNG', 'MNGH6', 0.001, 1.0, 1000.0, 0.62, 2, 4, 'energy', TRUE),
    -- Currencies
    ('6J', '6J', '6JH6', 0.0000005, 6.25, 12500000.0, 2.50, 2, 4, 'currencies', TRUE),
    ('6B', '6B', '6BH6', 0.0001, 6.25, 62500.0, 2.50, 2, 4, 'currencies', TRUE),
    ('6A', '6A', '6AH6', 0.0001, 10.0, 100000.0, 2.50, 2, 4, 'currencies', TRUE),
    ('6C', '6C', '6CH6', 0.00005, 5.0, 100000.0, 2.50, 2, 4, 'currencies', TRUE),
    ('6S', '6S', '6SH6', 0.0001, 12.50, 125000.0, 2.50, 2, 4, 'currencies', TRUE),
    ('M6E', 'M6E', 'M6EH6', 0.0001, 1.25, 12500.0, 0.62, 2, 4, 'currencies', TRUE),
    -- Agriculture
    ('ZC', 'ZC', 'ZCH6', 0.25, 12.50, 50.0, 2.50, 2, 4, 'agriculture', TRUE),
    ('ZS', 'ZS', 'ZSH6', 0.25, 12.50, 50.0, 2.50, 2, 4, 'agriculture', TRUE),
    ('ZW', 'ZW', 'ZWH6', 0.25, 12.50, 50.0, 2.50, 2, 4, 'agriculture', TRUE),
    ('ZM', 'ZM', 'ZMH6', 0.1, 10.0, 100.0, 2.50, 2, 4, 'agriculture', TRUE),
    ('ZL', 'ZL', 'ZLH6', 0.01, 6.0, 600.0, 2.50, 2, 4, 'agriculture', TRUE),
    -- Crypto
    ('MBT', 'MBT', 'MBTH6', 5.0, 0.50, 0.10, 2.50, 2, 4, 'crypto', TRUE),
    ('MET', 'MET', 'METH6', 0.25, 0.25, 1.0, 0.62, 2, 4, 'crypto', TRUE)
ON CONFLICT (id) DO UPDATE SET
    tradovate_symbol = EXCLUDED.tradovate_symbol,
    active = TRUE;

-- Update existing instruments with tradovate_symbol where missing
UPDATE instruments SET tradovate_symbol = 'ESH6' WHERE id = 'ES' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'MESH6' WHERE id = 'MES' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'NQH6' WHERE id = 'NQ' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'MNQH6' WHERE id = 'MNQ' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'GCJ6' WHERE id = 'GC' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'MGCJ6' WHERE id = 'MGC' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'SIH6' WHERE id = 'SI' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'CLH6' WHERE id = 'CL' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'MCLH6' WHERE id = 'MCL' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'NGH6' WHERE id = 'NG' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = '6EH6' WHERE id = '6E' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'ZBH6' WHERE id = 'ZB' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'ZNH6' WHERE id = 'ZN' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'ZFH6' WHERE id = 'ZF' AND tradovate_symbol IS NULL;
UPDATE instruments SET tradovate_symbol = 'ZTH6' WHERE id = 'ZT' AND tradovate_symbol IS NULL;

COMMIT;
