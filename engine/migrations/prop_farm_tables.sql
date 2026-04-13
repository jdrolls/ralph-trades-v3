-- Prop Farm Tracking System
-- Tracks accounts across multiple prop firms (Apex, Tradeify, MFFU, Bulenox),
-- payout history, and weekly purchase decisions.

BEGIN;

-- ═══════════════════════════════════════════════════════════════════════════
-- TABLE: prop_farm_accounts
-- ═══════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS prop_farm_accounts (
    id SERIAL PRIMARY KEY,
    firm VARCHAR(50) NOT NULL CHECK (firm IN ('apex', 'tradeify', 'mffu', 'bulenox')),
    account_name VARCHAR(100),
    account_size INTEGER NOT NULL CHECK (account_size IN (25000, 50000, 100000)),
    drawdown_type VARCHAR(20) CHECK (drawdown_type IN ('trailing', 'eod')),
    winner_id UUID REFERENCES winners(id),
    sim_account_id INTEGER REFERENCES sim_accounts(id),
    strategy_type VARCHAR(50),
    instrument VARCHAR(20),
    status VARCHAR(20) NOT NULL DEFAULT 'eval' CHECK (status IN (
        'eval', 'eval_passed', 'pa_pending', 'pa_active',
        'funded', 'blown', 'payout_received', 'closed'
    )),
    eval_cost DECIMAL(10,2),
    activation_cost DECIMAL(10,2),
    eval_start_date DATE,
    eval_pass_date DATE,
    pa_activation_date DATE,
    first_payout_date DATE,
    blown_date DATE,
    current_balance DECIMAL(12,2),
    total_payouts DECIMAL(12,2) DEFAULT 0,
    notes TEXT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_prop_farm_accounts_status ON prop_farm_accounts(status);
CREATE INDEX IF NOT EXISTS idx_prop_farm_accounts_firm ON prop_farm_accounts(firm);

-- ═══════════════════════════════════════════════════════════════════════════
-- TABLE: prop_farm_payouts
-- ═══════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS prop_farm_payouts (
    id SERIAL PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES prop_farm_accounts(id),
    amount DECIMAL(12,2) NOT NULL,
    payout_date DATE NOT NULL,
    processing_days INTEGER,
    notes TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

-- ═══════════════════════════════════════════════════════════════════════════
-- TABLE: prop_farm_decisions
-- ═══════════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS prop_farm_decisions (
    id SERIAL PRIMARY KEY,
    decision_date DATE NOT NULL,
    accounts_purchased INTEGER DEFAULT 0,
    total_spent DECIMAL(10,2) DEFAULT 0,
    strategies_selected JSONB,
    rationale TEXT,
    portfolio_status JSONB,
    created_at TIMESTAMP DEFAULT NOW()
);

COMMIT;
