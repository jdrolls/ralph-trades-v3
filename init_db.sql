-- ═══════════════════════════════════════════════════════════════════════════
-- RALPH TRADES V3 - Database Schema
-- ═══════════════════════════════════════════════════════════════════════════
-- Version: 1.0.0
-- Created: 2026-01-21
-- ═══════════════════════════════════════════════════════════════════════════

-- Enable UUID extension
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- ═══════════════════════════════════════════════════════════════════════════
-- INSTRUMENTS: Every tradeable asset
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE instruments (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    databento_symbol TEXT,
    tick_size REAL NOT NULL,
    tick_value REAL NOT NULL,
    point_value REAL NOT NULL,
    fee REAL NOT NULL,
    slippage_ticks INTEGER NOT NULL,
    slippage_pessimistic_ticks INTEGER NOT NULL,
    default_regime TEXT,
    description TEXT,
    metadata JSONB DEFAULT '{}',
    active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_instruments_symbol ON instruments(symbol);
CREATE INDEX idx_instruments_active ON instruments(active) WHERE active = TRUE;

-- ═══════════════════════════════════════════════════════════════════════════
-- STRATEGY_TYPES: Classes of trading logic
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE strategy_types (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    category TEXT,
    parameter_schema JSONB NOT NULL,
    active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_strategy_types_category ON strategy_types(category);
CREATE INDEX idx_strategy_types_active ON strategy_types(active) WHERE active = TRUE;

-- ═══════════════════════════════════════════════════════════════════════════
-- REGIMES: Market state classifications
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE regimes (
    id SERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT,
    volatility_range TEXT,
    trend_direction TEXT,
    detection_rules JSONB,
    color TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

-- Initial 4 regimes
INSERT INTO regimes (name, description, volatility_range, trend_direction, color) VALUES
('LowVol_Ranging', 'Low volatility, sideways price action', 'low', 'neutral', '#6B7280'),
('LowVol_Trending', 'Low volatility, directional move', 'low', 'directional', '#10B981'),
('HighVol_Ranging', 'High volatility, choppy action', 'high', 'neutral', '#F59E0B'),
('HighVol_Trending', 'High volatility, strong trend', 'high', 'directional', '#EF4444');

-- ═══════════════════════════════════════════════════════════════════════════
-- RUNS: Every backtest execution
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    
    -- What was tested
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    parameters JSONB NOT NULL,
    parameter_hash TEXT NOT NULL,
    
    -- Context
    regime_id INTEGER REFERENCES regimes(id),
    backtest_start DATE NOT NULL,
    backtest_end DATE NOT NULL,
    run_timestamp TIMESTAMP DEFAULT NOW(),
    
    -- Results
    net_profit REAL,
    sharpe_ratio REAL,
    sortino_ratio REAL,
    max_drawdown REAL,
    max_drawdown_pct REAL,
    total_trades INTEGER,
    win_rate REAL,
    avg_trade_value REAL,
    profit_factor REAL,
    
    -- Outcome
    passed_filter BOOLEAN DEFAULT FALSE,
    failure_reason TEXT,
    
    -- Metadata
    execution_time_ms INTEGER,
    engine_version TEXT DEFAULT '3.0.0',
    raw_results JSONB
);

CREATE INDEX idx_runs_parameter_hash_regime ON runs(parameter_hash, regime_id);
CREATE INDEX idx_runs_strategy_instrument ON runs(strategy_type_id, instrument_id);
CREATE INDEX idx_runs_passed ON runs(passed_filter) WHERE passed_filter = TRUE;
CREATE INDEX idx_runs_timestamp ON runs(run_timestamp DESC);
CREATE INDEX idx_runs_instrument ON runs(instrument_id);
CREATE INDEX idx_runs_strategy ON runs(strategy_type_id);

-- ═══════════════════════════════════════════════════════════════════════════
-- BANDIT_WEIGHTS: Thompson Sampling state
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE bandit_weights (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    alpha REAL DEFAULT 1.0,
    beta REAL DEFAULT 1.0,
    
    total_trials INTEGER DEFAULT 0,
    total_wins INTEGER DEFAULT 0,
    
    last_updated TIMESTAMP DEFAULT NOW(),
    
    UNIQUE(strategy_type_id, instrument_id, regime_id)
);

CREATE INDEX idx_bandit_weights_lookup ON bandit_weights(instrument_id, regime_id);

-- ═══════════════════════════════════════════════════════════════════════════
-- OPTIMIZER_STATE: Bayesian optimizer checkpoints
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE optimizer_state (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    model_pickle BYTEA,
    observation_count INTEGER DEFAULT 0,
    best_score REAL,
    best_params JSONB,
    exhausted BOOLEAN DEFAULT FALSE,
    
    last_updated TIMESTAMP DEFAULT NOW(),
    
    UNIQUE(strategy_type_id, instrument_id, regime_id)
);

-- ═══════════════════════════════════════════════════════════════════════════
-- REGIME_HISTORY: Daily regime assignments per instrument
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE regime_history (
    id SERIAL PRIMARY KEY,
    date DATE NOT NULL,
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    atr_20d REAL,
    atr_pct REAL,
    adx_14d REAL,
    price_vs_sma200 REAL,
    
    raw_features JSONB,
    
    UNIQUE(date, instrument_id)
);

CREATE INDEX idx_regime_history_date ON regime_history(date DESC);
CREATE INDEX idx_regime_history_instrument ON regime_history(instrument_id);

-- ═══════════════════════════════════════════════════════════════════════════
-- WINNERS: Strategies that passed all filters
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE winners (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID REFERENCES runs(id),
    
    strategy_type_id TEXT,
    instrument_id TEXT,
    parameters JSONB,
    
    net_profit REAL,
    sharpe_ratio REAL,
    deflated_sharpe REAL,
    trials_at_discovery INTEGER,
    
    status TEXT DEFAULT 'discovered',
    
    ninja_script TEXT,
    
    notified_telegram BOOLEAN DEFAULT FALSE,
    notified_sheets BOOLEAN DEFAULT FALSE,
    sheets_row_id TEXT,
    
    created_at TIMESTAMP DEFAULT NOW(),
    validated_at TIMESTAMP,
    deployed_at TIMESTAMP
);

CREATE INDEX idx_winners_status ON winners(status);
CREATE INDEX idx_winners_created ON winners(created_at DESC);

-- ═══════════════════════════════════════════════════════════════════════════
-- RESEARCH: Strategy knowledge base
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE research_papers (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    authors TEXT,
    source TEXT,
    url TEXT,
    abstract TEXT,
    full_text TEXT,
    
    summary TEXT,
    extracted_strategies JSONB,
    relevance_score REAL,
    
    fetched_at TIMESTAMP DEFAULT NOW(),
    analyzed_at TIMESTAMP,
    reviewed BOOLEAN DEFAULT FALSE
);

CREATE INDEX idx_research_papers_source ON research_papers(source);
CREATE INDEX idx_research_papers_reviewed ON research_papers(reviewed);

CREATE TABLE strategy_ideas (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    source_paper_id INTEGER REFERENCES research_papers(id),
    
    logic_pseudocode TEXT,
    entry_rules TEXT,
    exit_rules TEXT,
    suitable_instruments TEXT[],
    
    estimated_complexity TEXT,
    parameter_suggestions JSONB,
    
    implemented BOOLEAN DEFAULT FALSE,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    implementation_notes TEXT,
    
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_strategy_ideas_implemented ON strategy_ideas(implemented);

-- ═══════════════════════════════════════════════════════════════════════════
-- SPACE_EXHAUSTION: Track exploration progress
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE space_exhaustion (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    total_possible INTEGER,
    total_tested INTEGER DEFAULT 0,
    coverage_pct REAL DEFAULT 0,
    exhausted_at TIMESTAMP,
    
    UNIQUE(strategy_type_id, instrument_id, regime_id)
);

-- ═══════════════════════════════════════════════════════════════════════════
-- VIEWS: Convenient aggregations
-- ═══════════════════════════════════════════════════════════════════════════

-- Research trigger view
CREATE VIEW research_trigger AS
SELECT 
    COUNT(*) FILTER (WHERE exhausted_at IS NOT NULL) as exhausted_spaces,
    COUNT(*) as total_spaces,
    ROUND(100.0 * COUNT(*) FILTER (WHERE exhausted_at IS NOT NULL) / NULLIF(COUNT(*), 0), 1) as exhaustion_pct
FROM space_exhaustion;

-- Heatmap view: Strategy x Instrument success rates
CREATE VIEW heatmap_data AS
SELECT 
    r.strategy_type_id,
    r.instrument_id,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE r.passed_filter = TRUE) as wins,
    ROUND(100.0 * COUNT(*) FILTER (WHERE r.passed_filter = TRUE) / NULLIF(COUNT(*), 0), 1) as win_rate,
    AVG(r.sharpe_ratio) as avg_sharpe,
    MAX(r.sharpe_ratio) as best_sharpe
FROM runs r
GROUP BY r.strategy_type_id, r.instrument_id;

-- Daily stats view
CREATE VIEW daily_stats AS
SELECT 
    DATE(run_timestamp) as date,
    COUNT(*) as runs,
    COUNT(*) FILTER (WHERE passed_filter = TRUE) as winners,
    AVG(execution_time_ms) as avg_execution_ms
FROM runs
GROUP BY DATE(run_timestamp)
ORDER BY date DESC;

-- ═══════════════════════════════════════════════════════════════════════════
-- FUNCTIONS: Utility functions
-- ═══════════════════════════════════════════════════════════════════════════

-- Function to update bandit weights after a trial
CREATE OR REPLACE FUNCTION update_bandit_weight(
    p_strategy_type_id TEXT,
    p_instrument_id TEXT,
    p_regime_id INTEGER,
    p_success BOOLEAN
) RETURNS VOID AS $$
BEGIN
    INSERT INTO bandit_weights (strategy_type_id, instrument_id, regime_id, alpha, beta, total_trials, total_wins)
    VALUES (
        p_strategy_type_id,
        p_instrument_id,
        p_regime_id,
        CASE WHEN p_success THEN 2.0 ELSE 1.0 END,
        CASE WHEN p_success THEN 1.0 ELSE 2.0 END,
        1,
        CASE WHEN p_success THEN 1 ELSE 0 END
    )
    ON CONFLICT (strategy_type_id, instrument_id, regime_id) DO UPDATE SET
        alpha = bandit_weights.alpha + CASE WHEN p_success THEN 1.0 ELSE 0.0 END,
        beta = bandit_weights.beta + CASE WHEN p_success THEN 0.0 ELSE 1.0 END,
        total_trials = bandit_weights.total_trials + 1,
        total_wins = bandit_weights.total_wins + CASE WHEN p_success THEN 1 ELSE 0 END,
        last_updated = NOW();
END;
$$ LANGUAGE plpgsql;

-- Function to check if a run already exists
CREATE OR REPLACE FUNCTION run_exists(
    p_parameter_hash TEXT,
    p_regime_id INTEGER
) RETURNS BOOLEAN AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 FROM runs 
        WHERE parameter_hash = p_parameter_hash 
        AND regime_id = p_regime_id
    );
END;
$$ LANGUAGE plpgsql;

-- ═══════════════════════════════════════════════════════════════════════════
-- GRANTS: API user permissions
-- ═══════════════════════════════════════════════════════════════════════════

-- Create API user (password set via environment variable)
-- DO $$
-- BEGIN
--     IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ralph_api') THEN
--         CREATE ROLE ralph_api WITH LOGIN PASSWORD 'changeme';
--     END IF;
-- END
-- $$;

-- GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO ralph_api;
-- GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ralph_api;
