# Prop Farm Dashboard Specification

## Overview

New `/prop-farm` section in the Ralph Trades Next.js dashboard. Tracks all prop firm accounts, P&L by firm, strategy-to-account mapping, and weekly decisions.

## Sim Account Naming Convention

Ralph's existing `sim_accounts` table gets new entries for copy-trade accounts:

| Name Pattern | Purpose | Example |
|-------------|---------|---------|
| `SimRalph-N` | Forward-testing only (existing) | SimRalph-1 through SimRalph-5 |
| `CT-Apex-N` | Copy-traded to Apex prop firm account | CT-Apex-1, CT-Apex-2 |
| `CT-Tradeify-N` | Copy-traded to Tradeify account | CT-Tradeify-1 |
| `CT-MFFU-N` | Copy-traded to MFFU account | CT-MFFU-1 |
| `CT-Bulenox-N` | Copy-traded to Bulenox account | CT-Bulenox-1 |

The `CT-` prefix makes it immediately visible in NinjaTrader and the dashboard which accounts are live against real prop firm money vs. forward-testing only. Each `CT-` sim account maps 1:1 to a `prop_farm_accounts` row via `sim_account_id`.

## Data Model

### New Table: `prop_farm_accounts`

```sql
CREATE TABLE prop_farm_accounts (
    id SERIAL PRIMARY KEY,
    firm VARCHAR(50) NOT NULL,           -- 'apex', 'tradeify', 'mffu', 'bulenox'
    account_name VARCHAR(100),           -- e.g., 'Apex-50K-001'
    account_size INTEGER NOT NULL,       -- 25000, 50000, 100000
    drawdown_type VARCHAR(20),           -- 'trailing', 'eod'
    
    -- Strategy mapping
    winner_id UUID REFERENCES winners(id),
    sim_account_id INTEGER REFERENCES sim_accounts(id),  -- CT-Apex-1 etc.
    strategy_type VARCHAR(50),
    instrument VARCHAR(20),
    
    -- Status tracking
    status VARCHAR(20) NOT NULL DEFAULT 'eval',  
        -- 'eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'blown', 'payout_received', 'closed'
    
    -- Financials
    eval_cost DECIMAL(10,2),
    activation_cost DECIMAL(10,2),
    total_cost DECIMAL(10,2) GENERATED ALWAYS AS (COALESCE(eval_cost, 0) + COALESCE(activation_cost, 0)) STORED,
    
    -- Dates
    eval_start_date DATE,
    eval_pass_date DATE,
    pa_activation_date DATE,
    first_payout_date DATE,
    blown_date DATE,
    
    -- P&L
    current_balance DECIMAL(12,2),
    total_payouts DECIMAL(12,2) DEFAULT 0,
    net_pnl DECIMAL(12,2) GENERATED ALWAYS AS (COALESCE(total_payouts, 0) - COALESCE(eval_cost, 0) - COALESCE(activation_cost, 0)) STORED,
    
    -- Metadata
    notes TEXT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX idx_prop_farm_status ON prop_farm_accounts(status);
CREATE INDEX idx_prop_farm_firm ON prop_farm_accounts(firm);
```

### New Table: `prop_farm_payouts`

```sql
CREATE TABLE prop_farm_payouts (
    id SERIAL PRIMARY KEY,
    account_id INTEGER REFERENCES prop_farm_accounts(id),
    amount DECIMAL(12,2) NOT NULL,
    payout_date DATE NOT NULL,
    processing_days INTEGER,
    notes TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);
```

### New Table: `prop_farm_decisions`

```sql
CREATE TABLE prop_farm_decisions (
    id SERIAL PRIMARY KEY,
    decision_date DATE NOT NULL,
    accounts_purchased INTEGER DEFAULT 0,
    total_spent DECIMAL(10,2) DEFAULT 0,
    strategies_selected JSONB,  -- [{winner_id, strategy_type, instrument, firm}]
    rationale TEXT,
    portfolio_status JSONB,     -- snapshot of portfolio metrics at decision time
    created_at TIMESTAMP DEFAULT NOW()
);
```

## API Endpoints

Add to `api/src/index.ts`:

```
GET  /api/prop-farm/accounts          -- List all accounts (filter by status, firm)
POST /api/prop-farm/accounts          -- Create new account
PUT  /api/prop-farm/accounts/:id      -- Update account (status, balance, notes)

GET  /api/prop-farm/summary           -- Portfolio summary (total invested, payouts, net P&L, by firm)
GET  /api/prop-farm/payouts           -- List all payouts
POST /api/prop-farm/payouts           -- Record new payout

GET  /api/prop-farm/decisions         -- List weekly decisions
POST /api/prop-farm/decisions         -- Log new decision

GET  /api/prop-farm/candidates        -- Top Ralph winners for next purchase
                                      -- (PA mode, pass_rate >= 0.70, fresh within 14d)
```

## Dashboard Pages

### `/prop-farm` — Overview

**Top row: Summary cards**
- Total Invested: $XXX
- Total Payouts: $XXX  
- Net P&L: +$XXX (green/red)
- ROI: XX%
- Active Accounts: XX

**Per-firm cards:**
- Apex: invested / payouts / net / accounts
- Tradeify: invested / payouts / net / accounts
- MFFU: invested / payouts / net / accounts

**Time series chart:** Cumulative P&L over time (investment line vs payout line)

### `/prop-farm/accounts` — Account Tracker

**Table columns:**
- Account name
- Firm (badge: colored by firm)
- Size
- Strategy → links to Ralph strategy detail
- Instrument
- Status (badge: green=funded, blue=PA, yellow=eval, red=blown)
- Cost (eval + activation)
- Payouts
- Net P&L
- Start date
- Days active

**Filters:** By firm, by status, by strategy type
**Actions:** Update status, record payout, add notes

### `/prop-farm/decisions` — Weekly Log

**Append-only timeline:**
- Date
- What was purchased (accounts, firms, strategies)
- Budget spent
- Rationale
- Portfolio snapshot at time of decision

### `/prop-farm/candidates` — Strategy Picker

**Table from Ralph winners:**
- Strategy type
- Instrument  
- PA survival rate
- Score
- Last updated
- Already deployed? (yes/no with account link)

**Filters:** By instrument, by strategy type, by minimum survival rate
**Highlight:** Winners not yet deployed to any prop farm account

## Implementation Priority

1. **Database tables** — Create migration script
2. **API endpoints** — Add to `api/src/index.ts`
3. **Overview page** — Summary cards + P&L chart
4. **Account tracker** — The core daily-use page
5. **Candidates page** — For weekly decision making
6. **Decision log** — For weekly review sessions
