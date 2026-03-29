# Ralph V4.0 - Product Requirements Document

> **Status:** IMPLEMENTED (V4.0.1 deployed 2026-02-15)
> **Author:** Jonathan Rhoades
> **Created:** 2026-02-12
> **Implemented:** V4.0 (2026-02-14), V4.0.1 bugfixes (2026-02-15)

---

## Executive Summary

Ralph V4.0 extends the strategy discovery engine with two major capabilities:

1. **Live Data Integration** - Replace manual NinjaTrader exports with automated Tradovate API data pulls, enabling daily strategy performance updates and expanded instrument coverage.

2. **Live Trading System** - Execute discovered strategies on Tradovate SIM accounts via API, with manual copy trading to Apex Trader Funding accounts.

---

## Problem Statement

### Current Limitations (V3.x)

| Issue | Impact |
|-------|--------|
| Manual data export from NinjaTrader | Data becomes stale (weeks old), requires manual intervention |
| Limited instrument coverage | Only instruments manually downloaded are available |
| No live performance tracking | Winners may degrade over time without detection |
| No live trading capability | Strategies exist only as backtested artifacts |
| Manual NinjaScript export | Gap between discovery and deployment |

### V4.0 Solves

- **Automated daily data refresh** via Tradovate API
- **All Apex-supported instruments** available for discovery
- **Ongoing performance monitoring** of winning strategies
- **Direct execution** on Tradovate SIM accounts
- **Seamless path** from discovery → validation → live trading

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                            RALPH V4.0 ARCHITECTURE                          │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌──────────────┐     ┌──────────────┐     ┌──────────────────────────┐    │
│  │  TRADOVATE   │     │   RALPH      │     │      DASHBOARD           │    │
│  │  API         │◄───►│   ENGINE     │◄───►│  (Live Trading UI)       │    │
│  │              │     │              │     │                          │    │
│  │ • Auth       │     │ • Discovery  │     │ • Strategy Selection     │    │
│  │ • Hist Data  │     │ • Backtest   │     │ • Position Monitor       │    │
│  │ • Orders     │     │ • Live Exec  │     │ • P&L Tracking           │    │
│  │ • Positions  │     │ • Risk Mgmt  │     │ • Enable/Disable         │    │
│  └──────────────┘     └──────┬───────┘     └──────────────────────────┘    │
│                              │                                              │
│                              ▼                                              │
│                       ┌──────────────┐                                      │
│                       │  POSTGRESQL  │                                      │
│                       │              │                                      │
│                       │ + live_      │                                      │
│                       │   strategies │                                      │
│                       │ + positions  │                                      │
│                       │ + orders     │                                      │
│                       │ + sim_accts  │                                      │
│                       └──────────────┘                                      │
│                                                                             │
│  ════════════════════════════════════════════════════════════════════════  │
│                         EXTERNAL (User-Controlled)                          │
│                                                                             │
│  ┌──────────────┐     ┌──────────────┐     ┌──────────────────────────┐    │
│  │  TRADOVATE   │     │    APEX      │     │      APEX FUNDED         │    │
│  │  SIM ACCT(s) │────►│  COPY TRADER │────►│      ACCOUNTS            │    │
│  │              │     │  (Manual)    │     │                          │    │
│  └──────────────┘     └──────────────┘     └──────────────────────────┘    │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Key Design Decision:** All API automation occurs on Tradovate SIM accounts only. Copy trading to Apex funded accounts is handled externally by the user via Apex's copy trader tool, avoiding TOS restrictions on automated trading.

---

## Core Principle: Faithful Execution

> **The #1 goal of live trading is to execute strategies exactly as they were backtested.**

This means:
- **No special handling** for news events, weekends, or market conditions
- **No interference** with strategy logic - if the strategy signals, we trade
- **No "improvements"** at execution time - the backtest is the truth
- **Clean path** from leaderboard → live trading with zero modifications

If a strategy is good, it will trade well. If it's bad, it won't. The system's job is faithful execution, not second-guessing the strategy.

**Implications:**
- Session hours come from the strategy's backtest configuration
- Entry/exit logic runs exactly as in backtesting
- Risk parameters (TP/SL) are the strategy's parameters, not overrides
- The only "safety" features are account-level limits (position limits, daily loss caps)

---

## Phase 1: Tradovate Data Integration

### 1.1 Tradovate API Client

**Location:** `engine/src/tradovate/`

**Authentication Module** (`auth.py`)
- Bearer token authentication via `/v1/auth/accesstokenrequest`
- Automatic token refresh (tokens expire in 1 hour)
- Credential storage via environment variables
- Demo vs Live environment switching

```python
# Environment variables
TRADOVATE_USERNAME=xxx            # Your Tradovate username
TRADOVATE_PASSWORD=xxx            # Your Tradovate password
TRADOVATE_APP_ID=xxx              # App ID from Tradovate
TRADOVATE_APP_VERSION=xxx         # App version
TRADOVATE_CID=xxx                 # Client ID from Tradovate
TRADOVATE_SECRET=xxx              # API secret from Tradovate
TRADOVATE_ENVIRONMENT=demo        # demo or live
```

**API Client** (`client.py`)
- REST client with automatic auth header injection
- Rate limiting (stay under 5,000 req/hour, ~80/min)
- Retry logic with exponential backoff
- Request/response logging

### 1.2 Historical Data Fetcher

**Data Module** (`data.py`)

| Endpoint | Purpose |
|----------|---------|
| `md/getchart` | Historical OHLCV bars |
| `contract/find` | Instrument lookup |
| `contract/item` | Contract details |

**Capabilities:**
- Fetch 1-minute bars for any date range
- Support for all CME Globex instruments
- Automatic contract rollover handling (front-month detection)
- Data validation and gap detection

**Storage:**
- Write to existing parquet cache format (`engine/data/nt_exports/cache/`)
- Maintain backward compatibility with existing data loader
- Add `data_source` column to track origin (ninjatrader vs tradovate)

### 1.3 Daily Data Refresh Pipeline

**Scheduler** (`engine/src/jobs/data_refresh.py`)

```
Daily Schedule (after market close):
┌─────────────────────────────────────────────────────┐
│ 5:30 PM ET - CME Globex daily settlement            │
│ 6:00 PM ET - Data refresh job starts                │
│   1. Fetch today's bars for all active instruments  │
│   2. Append to parquet cache                        │
│   3. Validate data integrity                        │
│   4. Trigger winner re-evaluation (Phase 2)         │
│ ~6:30 PM ET - Ready for next trading day            │
└─────────────────────────────────────────────────────┘
```

**Implementation Options:**
- Cron job on VPS
- Systemd timer
- Celery beat (if we need more sophistication)

### 1.4 Instrument Expansion

**All Apex-Supported Instruments:**

| Family | Instruments | Count |
|--------|-------------|-------|
| Equity Indices | ES, NQ, YM, RTY, MES, MNQ, MYM, M2K | 8 |
| Metals | GC, SI, HG, MGC, SIL | 5 |
| Energy | CL, NG, MCL, MNG | 4 |
| Currencies | 6E, 6J, 6B, 6A, 6C, 6S, M6E | 7 |
| Rates | ZN, ZB, ZF, ZT | 4 |
| Agriculture | ZC, ZS, ZW, ZM, ZL | 5 |
| Crypto | MBT, MET | 2 |

**Total: ~35 instruments** (up from 27 currently)

**Migration:**
- Add new instruments to `instruments` table
- Backfill historical data (6-12 months)
- Reset Thompson Sampling for fair exploration

### 1.5 Deliverables

| Deliverable | Description |
|-------------|-------------|
| `engine/src/tradovate/auth.py` | Token management |
| `engine/src/tradovate/client.py` | REST API client |
| `engine/src/tradovate/data.py` | Historical data fetching |
| `engine/src/tradovate/contracts.py` | Contract/instrument utilities |
| `engine/src/jobs/data_refresh.py` | Daily refresh pipeline |
| `scripts/migrate_v4-0_tradovate.sql` | DB schema updates |
| `scripts/backfill_instruments.py` | Historical data backfill |

---

## Phase 2: Strategy Performance Monitoring

### 2.1 Winner Re-Evaluation

**Problem:** A strategy that won 3 months ago may no longer be profitable with recent data.

**Solution:** Daily re-backtest of all live-enabled winners against the latest data.

**Re-Evaluation Pipeline:**
```
For each live-enabled winner:
  1. Load latest data (including today's bars)
  2. Re-run backtest with winner's exact parameters
  3. Re-run Apex simulation
  4. Compare to original metrics
  5. Flag degradation if significant
```

### 2.2 Performance Tracking Table

```sql
CREATE TABLE winner_performance (
    id SERIAL PRIMARY KEY,
    winner_id INTEGER REFERENCES winners(id),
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
    profit_delta DECIMAL,          -- current - original
    sharpe_delta DECIMAL,
    apex_score_delta DECIMAL,

    -- Status
    degradation_flag BOOLEAN DEFAULT FALSE,
    degradation_reason TEXT,

    created_at TIMESTAMP DEFAULT NOW(),

    UNIQUE(winner_id, eval_date)
);
```

### 2.3 Degradation Detection

**Thresholds (configurable):**

| Metric | Degradation Threshold |
|--------|----------------------|
| Net Profit | < 50% of original |
| Sharpe Ratio | < 0.5 or < 50% of original |
| Apex Score | < 70% of original |
| Max Drawdown | > 150% of original |
| Win Rate | < original - 10% |

**Actions on Degradation:**
1. Flag winner in database
2. Send alert (email/webhook)
3. Auto-disable from live trading (configurable)
4. Dashboard warning indicator

### 2.4 Dashboard Enhancements

**New Views:**
- Performance history chart per winner
- Degradation alerts panel
- "Health" indicator on leaderboard (green/yellow/red)
- Rolling 30/60/90 day performance comparison

### 2.5 Deliverables

| Deliverable | Description |
|-------------|-------------|
| `engine/src/jobs/winner_reeval.py` | Daily re-evaluation job |
| `engine/src/monitoring/degradation.py` | Degradation detection |
| `scripts/migrate_v4-0_performance.sql` | Performance tracking table |
| `dashboard/src/app/performance/` | Performance monitoring UI |
| `api/src/routes/performance.ts` | Performance API endpoints |

---

## Phase 3: Live Trading System

### 3.1 Trading Architecture

```
┌────────────────────────────────────────────────────────────────┐
│                    LIVE TRADING SYSTEM                         │
├────────────────────────────────────────────────────────────────┤
│                                                                │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────────┐    │
│  │  STRATEGY   │    │   SIGNAL    │    │    ORDER        │    │
│  │  EXECUTOR   │───►│  GENERATOR  │───►│    MANAGER      │    │
│  │             │    │             │    │                 │    │
│  │ • Load      │    │ • Run strat │    │ • Place orders  │    │
│  │   winners   │    │ • Generate  │    │ • Manage stops  │    │
│  │ • Check     │    │   signals   │    │ • Track fills   │    │
│  │   session   │    │ • Validate  │    │ • Handle errors │    │
│  └─────────────┘    └─────────────┘    └─────────────────┘    │
│         │                                      │               │
│         │                                      ▼               │
│         │           ┌─────────────────────────────────────┐   │
│         │           │         TRADOVATE API               │   │
│         │           │                                     │   │
│         │           │  • /order/placeorder                │   │
│         │           │  • /order/modifyorder               │   │
│         │           │  • /order/cancelorder               │   │
│         │           │  • WebSocket: fills, positions      │   │
│         │           └─────────────────────────────────────┘   │
│         │                          │                          │
│         ▼                          ▼                          │
│  ┌─────────────┐    ┌─────────────────────────────────────┐   │
│  │   RISK      │    │         POSITION TRACKER            │   │
│  │   MANAGER   │    │                                     │   │
│  │             │    │  • Real-time P&L                    │   │
│  │ • Position  │    │  • Open positions                   │   │
│  │   limits    │    │  • Order history                    │   │
│  │ • Daily     │    │  • Account balances                 │   │
│  │   loss cap  │    │                                     │   │
│  │ • Drawdown  │    │                                     │   │
│  │   circuit   │    │                                     │   │
│  └─────────────┘    └─────────────────────────────────────┘   │
│                                                                │
└────────────────────────────────────────────────────────────────┘
```

### 3.2 Tradovate Trading Client

**Location:** `engine/src/tradovate/trading.py`

**Order Placement:**
```python
class TradovateTrader:
    async def place_order(
        self,
        account_id: int,
        contract_id: int,
        action: Literal["Buy", "Sell"],
        order_type: Literal["Market", "Limit", "Stop", "StopLimit"],
        quantity: int,
        price: Optional[float] = None,
        stop_price: Optional[float] = None,
        is_automated: bool = True,  # CME compliance
    ) -> OrderResult

    async def place_bracket(
        self,
        account_id: int,
        contract_id: int,
        action: Literal["Buy", "Sell"],
        quantity: int,
        entry_price: Optional[float],  # None for market
        take_profit_ticks: int,
        stop_loss_ticks: int,
    ) -> BracketOrderResult

    async def cancel_order(self, order_id: int) -> bool
    async def flatten_position(self, account_id: int, contract_id: int) -> bool
```

**WebSocket Subscriptions:**
- Order updates (fills, cancels, rejects)
- Position changes
- Account balance updates

### 3.3 Strategy Executor

**Location:** `engine/src/live/executor.py`

**Execution Loop:**
```python
class StrategyExecutor:
    def __init__(self, live_strategies: List[LiveStrategy]):
        self.strategies = live_strategies
        self.trader = TradovateTrader()
        self.risk_manager = RiskManager()

    async def run(self):
        while self.running:
            for strategy in self.strategies:
                if not strategy.is_session_active():
                    continue

                if not self.risk_manager.can_trade(strategy):
                    continue

                signal = await strategy.generate_signal()

                if signal:
                    await self.execute_signal(strategy, signal)

            await asyncio.sleep(self.tick_interval)
```

**Signal Generation:**
- Load latest bar data from Tradovate
- Run strategy's `generate_signals()` method
- Return entry signal if conditions met

### 3.4 Multi-Account Support

**Database Schema:**
```sql
CREATE TABLE sim_accounts (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    tradovate_account_id INTEGER NOT NULL,
    environment VARCHAR(10) DEFAULT 'demo',  -- demo or live
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE live_strategies (
    id SERIAL PRIMARY KEY,
    winner_id INTEGER REFERENCES winners(id),
    sim_account_id INTEGER REFERENCES sim_accounts(id),

    -- Configuration
    is_enabled BOOLEAN DEFAULT FALSE,
    contract_size DECIMAL DEFAULT 1.0,
    max_positions INTEGER DEFAULT 1,

    -- Session config
    session_start TIME,        -- NULL = use strategy default
    session_end TIME,
    trading_days VARCHAR(20) DEFAULT 'Mon,Tue,Wed,Thu,Fri',

    -- Risk limits
    daily_loss_limit DECIMAL,
    max_drawdown DECIMAL,

    -- State
    current_position INTEGER DEFAULT 0,
    daily_pnl DECIMAL DEFAULT 0,
    total_pnl DECIMAL DEFAULT 0,
    last_signal_time TIMESTAMP,

    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),

    UNIQUE(winner_id, sim_account_id)
);
```

**Account Isolation:**
- Each strategy assigned to specific sim account
- Separate P&L tracking per account
- Independent risk limits per account

### 3.5 Session Management

**Configurable Per Strategy:**
```python
class SessionConfig:
    start_time: time          # e.g., 09:30 ET
    end_time: time            # e.g., 16:00 ET
    trading_days: List[str]   # e.g., ["Mon", "Tue", "Wed", "Thu", "Fri"]
    timezone: str             # e.g., "America/New_York"

    # Pre-built presets
    RTH = SessionConfig(time(9, 30), time(16, 0), ...)
    EXTENDED = SessionConfig(time(6, 0), time(17, 0), ...)
    GLOBEX_24 = SessionConfig(time(18, 0), time(17, 0), ...)  # Sun-Fri
```

**Session Handling:**
- Flatten positions before session end
- No new entries in last N minutes of session
- Handle overnight positions (if 24/5 enabled)

### 3.6 Risk Management

> **Philosophy:** Risk management exists at the ACCOUNT level only, not to second-guess strategies. These are safety rails for the sim account, not strategy modifications.

**What Risk Management Does:**
- Prevents account blowup (Apex copying a blown sim account = disaster)
- Enforces position limits (can't trade 100 contracts on a 50K sim)
- Stops trading if something goes catastrophically wrong

**What Risk Management Does NOT Do:**
- Override strategy TP/SL levels
- Add trailing stops the strategy doesn't have
- Pause for news or volatility
- Scale position sizes based on "market conditions"

**Account-Level Limits:**

| Limit | Purpose |
|-------|---------|
| Max positions per strategy | Prevent runaway position building |
| Max positions per account | Match sim account size |
| Daily loss cap | Stop trading if losing big |
| Max drawdown | Emergency shutoff |

**Circuit Breakers (Emergency Only):**
- Max drawdown threshold → auto-flatten + disable strategy
- API error rate threshold → pause trading (system issue, not strategy issue)

```python
class RiskManager:
    """Account-level safety rails only. Does not modify strategy behavior."""

    def can_trade(self, strategy: LiveStrategy) -> bool:
        # Account daily loss limit hit - stop for the day
        if strategy.daily_pnl <= -strategy.daily_loss_limit:
            log.warning(f"Daily loss limit hit for {strategy.name}")
            return False

        # Already at max position for this strategy
        if abs(strategy.current_position) >= strategy.max_positions:
            return False

        # Catastrophic drawdown - emergency disable
        if strategy.total_pnl <= -strategy.max_drawdown:
            log.error(f"Max drawdown hit for {strategy.name}, disabling")
            self.disable_strategy(strategy)
            self.alert_user(strategy, "MAX_DRAWDOWN")
            return False

        return True
```

### 3.7 Order and Position Tracking

**Database Schema:**
```sql
CREATE TABLE live_orders (
    id SERIAL PRIMARY KEY,
    live_strategy_id INTEGER REFERENCES live_strategies(id),
    tradovate_order_id INTEGER,

    -- Order details
    contract_symbol VARCHAR(20),
    action VARCHAR(10),           -- Buy, Sell
    order_type VARCHAR(20),       -- Market, Limit, Stop, etc.
    quantity INTEGER,
    price DECIMAL,
    stop_price DECIMAL,

    -- Status
    status VARCHAR(20),           -- Pending, Working, Filled, Cancelled, Rejected
    filled_quantity INTEGER DEFAULT 0,
    avg_fill_price DECIMAL,

    -- Timestamps
    created_at TIMESTAMP DEFAULT NOW(),
    filled_at TIMESTAMP,
    cancelled_at TIMESTAMP,

    -- Metadata
    signal_reason TEXT,           -- Why was this order placed
    error_message TEXT
);

CREATE TABLE live_positions (
    id SERIAL PRIMARY KEY,
    live_strategy_id INTEGER REFERENCES live_strategies(id),

    contract_symbol VARCHAR(20),
    quantity INTEGER,             -- Positive = long, Negative = short
    avg_entry_price DECIMAL,
    current_price DECIMAL,
    unrealized_pnl DECIMAL,

    -- Protective orders
    stop_order_id INTEGER,
    take_profit_order_id INTEGER,

    opened_at TIMESTAMP DEFAULT NOW(),
    closed_at TIMESTAMP,
    realized_pnl DECIMAL          -- Set when closed
);

CREATE TABLE live_fills (
    id SERIAL PRIMARY KEY,
    live_order_id INTEGER REFERENCES live_orders(id),
    tradovate_fill_id INTEGER,

    quantity INTEGER,
    price DECIMAL,
    fee DECIMAL,

    filled_at TIMESTAMP DEFAULT NOW()
);
```

### 3.8 Dashboard - Live Trading UI

#### The Core Flow: Leaderboard → Live

```
┌─────────────────────────────────────────────────────────────────────────┐
│                    LEADERBOARD → LIVE TRADING FLOW                      │
├─────────────────────────────────────────────────────────────────────────┤
│                                                                         │
│  1. BROWSE LEADERBOARD                                                  │
│     ┌─────────────────────────────────────────────────────────────┐    │
│     │  Rank  Strategy    Instrument  Apex Score  Sharpe  [Action] │    │
│     │  #1    mr_nq_5m    NQ          87.3        2.1     [Trade]  │    │
│     │  #2    trend_es    ES          82.1        1.8     [Trade]  │    │
│     │  #3    orb_ym      YM          79.5        1.6     [Trade]  │    │
│     └─────────────────────────────────────────────────────────────┘    │
│                              │                                          │
│                              ▼                                          │
│  2. CLICK [Trade] → CONFIGURE                                          │
│     ┌─────────────────────────────────────────────────────────────┐    │
│     │  Enable "mr_nq_5m" for Live Trading                         │    │
│     │                                                             │    │
│     │  Sim Account:  [Dropdown: SIM-1, SIM-2, SIM-3]             │    │
│     │  Contract Size: [1.0] (from backtest)                       │    │
│     │  Max Positions: [1]                                         │    │
│     │  Daily Loss Limit: [$500]                                   │    │
│     │                                                             │    │
│     │  Session: Uses strategy's backtest session (RTH)            │    │
│     │  TP/SL: Uses strategy's parameters (no override)            │    │
│     │                                                             │    │
│     │  [Cancel]                              [Enable Trading]     │    │
│     └─────────────────────────────────────────────────────────────┘    │
│                              │                                          │
│                              ▼                                          │
│  3. STRATEGY IS NOW LIVE                                               │
│     - Executor loads strategy parameters                                │
│     - Monitors for signals exactly as backtested                       │
│     - Places orders to Tradovate SIM                                   │
│     - You copy to Apex via your copy trader                            │
│                                                                         │
└─────────────────────────────────────────────────────────────────────────┘
```

**Key UX Principle:** One click from leaderboard to live. No manual parameter entry, no config files, no NinjaScript export. Just select, assign account, enable.

**New Pages:**

**1. Live Trading Overview** (`/live`)
- Active strategies grid with real-time status
- Total P&L (today + all-time)
- Open positions across all accounts
- Today's trades summary
- Quick enable/disable toggles

**2. Strategy Management** (`/live/strategies`)
- List of all winners with "Enable for Live" action
- Shows which sim account each is assigned to
- Conflict warnings (two strategies on same instrument)
- Performance comparison: backtest vs live

**3. Position Monitor** (`/live/positions`)
- Real-time position table
- Manual flatten button (emergency use)
- Order history with fill details
- P&L per position

**4. Account Management** (`/live/accounts`)
- Add/edit Tradovate sim account credentials
- Per-account position and P&L summary
- Account health status

### 3.9 API Endpoints

**New Routes:**

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/live/status` | Overall live trading status |
| GET | `/api/live/strategies` | List live-enabled strategies |
| POST | `/api/live/strategies/:id/enable` | Enable strategy for live |
| POST | `/api/live/strategies/:id/disable` | Disable strategy |
| PATCH | `/api/live/strategies/:id` | Update strategy config |
| GET | `/api/live/positions` | Current open positions |
| POST | `/api/live/positions/:id/flatten` | Flatten a position |
| GET | `/api/live/orders` | Order history |
| GET | `/api/live/accounts` | List sim accounts |
| POST | `/api/live/accounts` | Add sim account |
| GET | `/api/live/pnl` | P&L summary |

### 3.10 Deliverables

| Deliverable | Description |
|-------------|-------------|
| `engine/src/tradovate/trading.py` | Order execution client |
| `engine/src/tradovate/websocket.py` | WebSocket subscriptions |
| `engine/src/live/executor.py` | Strategy execution loop |
| `engine/src/live/risk.py` | Risk management |
| `engine/src/live/session.py` | Session management |
| `engine/src/live/coordinator.py` | Live trading coordinator |
| `scripts/migrate_v4-0_live.sql` | Live trading tables |
| `api/src/routes/live.ts` | Live trading API |
| `dashboard/src/app/live/` | Live trading UI |

---

## Phase 4: Integration & Testing

### 4.1 Integration Points

**Data Flow:**
```
Tradovate API → Data Refresh Job → Parquet Cache → Discovery Engine (existing)
                                              ↓
                                    Winner Re-eval → Performance Tracking
                                              ↓
                                    Live Strategy Selection (manual)
                                              ↓
Tradovate API ← Live Executor ← Signal Generation
       ↓
  SIM Account → Apex Copy Trader (external) → Funded Accounts
```

### 4.2 Testing Strategy

**Unit Tests:**
- Tradovate API client (mock responses)
- Order logic
- Risk management
- Session handling

**Integration Tests:**
- Full data refresh pipeline (demo environment)
- Order placement on demo account
- WebSocket event handling

**Paper Trading Phase:**
- 2+ weeks on Tradovate demo
- Verify signal accuracy
- Test all order types
- Validate risk limits
- Stress test with multiple strategies

### 4.3 Rollout Plan

| Week | Phase | Activities |
|------|-------|------------|
| 1-2 | Data Integration | Build Tradovate client, test data fetching |
| 3 | Data Pipeline | Daily refresh job, backfill historical |
| 4 | Performance Monitoring | Re-eval pipeline, degradation detection |
| 5-6 | Live Trading Core | Executor, order management, risk |
| 7 | Dashboard UI | Live trading pages |
| 8 | Integration Testing | End-to-end on demo |
| 9-10 | Paper Trading | 2-week demo validation |
| 11 | Production | Deploy with real sim accounts |

---

## Configuration

### Environment Variables (New)

```env
# Tradovate API
TRADOVATE_USERNAME=xxx
TRADOVATE_PASSWORD=xxx
TRADOVATE_APP_ID=RalphV4
TRADOVATE_APP_VERSION=1.0.0
TRADOVATE_CID=xxx
TRADOVATE_SECRET=xxx
TRADOVATE_ENVIRONMENT=demo    # demo or live

# Data Refresh
RALPH_DATA_REFRESH_ENABLED=true
RALPH_DATA_REFRESH_TIME=18:00  # 6 PM ET
RALPH_DATA_BACKFILL_DAYS=365

# Performance Monitoring
RALPH_WINNER_REEVAL_ENABLED=true
RALPH_DEGRADATION_PROFIT_THRESHOLD=0.5    # 50% of original
RALPH_DEGRADATION_SHARPE_THRESHOLD=0.5
RALPH_DEGRADATION_AUTO_DISABLE=false

# Live Trading
RALPH_LIVE_TRADING_ENABLED=true
RALPH_LIVE_TICK_INTERVAL_MS=1000
RALPH_LIVE_MAX_GLOBAL_POSITIONS=10
RALPH_LIVE_GLOBAL_DAILY_LOSS_LIMIT=5000
```

---

## Database Migration Summary

**New Tables:**
- `winner_performance` - Daily performance tracking
- `sim_accounts` - Tradovate SIM accounts
- `live_strategies` - Enabled strategies with config
- `live_orders` - Order history
- `live_positions` - Position tracking
- `live_fills` - Fill details

**Modified Tables:**
- `instruments` - Add new Apex instruments
- `winners` - Add `live_enabled` flag

---

## Cost Analysis

| Item | Monthly Cost | Notes |
|------|--------------|-------|
| Tradovate API | ~$25 | Basic API access |
| Market Data | $0 | End-of-day only, no CME license needed |
| VPS (existing) | $0 | Already have capacity |
| **Total New Cost** | **~$25/month** | |

**Note:** Real-time streaming would add $290-427/month for CME Non-Display License. We avoid this by using end-of-day historical pulls only.

---

## Risk Assessment

| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| Tradovate API changes | Low | Medium | Version lock, monitor changelog |
| Rate limiting | Medium | Low | Implement backoff, stay under limits |
| Order execution errors | Medium | High | Robust error handling, alerts |
| Strategy degradation undetected | Medium | High | Daily re-eval, alerts |
| SIM vs Live behavior differences | Low | Medium | Test thoroughly on demo |

---

## Success Metrics

| Metric | Target |
|--------|--------|
| Data freshness | < 24 hours old |
| Instruments covered | 35+ (all Apex) |
| Daily re-eval completion | 100% of live strategies |
| Order execution latency | < 500ms |
| System uptime | > 99.5% |
| False degradation alerts | < 5% |

---

## Design Decisions (Resolved)

| Decision | Resolution | Rationale |
|----------|------------|-----------|
| **Contract Rollover** | Auto-roll to next front month | Seamless operation without manual intervention |
| **Conflicting Signals** | Prevent - only one strategy per instrument per account | Apex rules prohibit hedging; conflicting signals would cancel out |
| **Partial Fills** | Proceed with partial, continue seeking full fill | Don't block on partial fills but attempt to complete the order |
| **News Events** | No pause - execute exactly as backtested | Strategy behavior during news is part of the backtest; no special handling |
| **Weekend Handling** | No special handling | Execute exactly as backtested; Sunday open is just another bar |

### Conflict Prevention Implementation

To prevent conflicting signals (long + short on same instrument):
- Each instrument can only be assigned to ONE active strategy per sim account
- If user attempts to enable two strategies on same instrument → error
- Dashboard shows conflict warnings before enabling

```python
def can_enable_strategy(winner_id: int, sim_account_id: int) -> bool:
    """Check if enabling this strategy would create a conflict."""
    winner = get_winner(winner_id)
    instrument = winner.instrument_id

    # Check for existing live strategies on same instrument in same account
    existing = db.query(LiveStrategy).filter(
        LiveStrategy.sim_account_id == sim_account_id,
        LiveStrategy.is_enabled == True,
        LiveStrategy.instrument_id == instrument,
    ).first()

    if existing:
        raise ConflictError(
            f"Cannot enable: {existing.winner.name} is already trading {instrument}"
        )
    return True
```

### Auto-Roll Implementation

Contract rollover handled automatically:
- Track current front-month contract for each instrument
- 2 days before expiration, close positions and switch to next contract
- Update `contract_id` in Tradovate API calls
- Log rollover events for audit trail

```python
def get_active_contract(symbol: str) -> Contract:
    """Get the current front-month contract, handling rollovers."""
    contracts = tradovate.get_contracts(symbol)
    front_month = contracts[0]  # Sorted by expiration

    days_to_expiry = (front_month.expiration - datetime.now()).days

    if days_to_expiry <= 2:
        # Roll to next contract
        return contracts[1]

    return front_month
```

---

## Appendix A: Tradovate API Reference

**Base URLs:**
- Demo: `https://demo.tradovateapi.com/v1`
- Live: `https://live.tradovateapi.com/v1`
- WebSocket Demo: `wss://demo.tradovateapi.com/v1/websocket`
- WebSocket Live: `wss://live.tradovateapi.com/v1/websocket`

**Key Endpoints:**
| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/auth/accesstokenrequest` | POST | Get bearer token |
| `/auth/renewaccesstoken` | POST | Refresh token |
| `/md/getchart` | GET | Historical bars |
| `/contract/find` | GET | Find contract by name |
| `/order/placeorder` | POST | Place order |
| `/order/cancelorder` | POST | Cancel order |
| `/position/list` | GET | List positions |
| `/account/list` | GET | List accounts |

**Rate Limits:**
- ~5,000 requests/hour
- ~80 requests/minute

**Documentation:** https://api.tradovate.com/

---

## Appendix B: Apex Instruments

Full list of Apex Trader Funding supported instruments for V4.0 integration:

**Equity Indices:**
- ES (E-mini S&P 500)
- MES (Micro E-mini S&P 500)
- NQ (E-mini NASDAQ-100)
- MNQ (Micro E-mini NASDAQ-100)
- YM (E-mini Dow)
- MYM (Micro E-mini Dow)
- RTY (E-mini Russell 2000)
- M2K (Micro E-mini Russell 2000)

**Metals:**
- GC (Gold)
- MGC (Micro Gold)
- SI (Silver)
- SIL (Micro Silver)
- HG (Copper)

**Energy:**
- CL (Crude Oil)
- MCL (Micro Crude Oil)
- NG (Natural Gas)
- MNG (Micro Natural Gas)

**Currencies:**
- 6E (Euro FX)
- M6E (Micro Euro FX)
- 6J (Japanese Yen)
- 6B (British Pound)
- 6A (Australian Dollar)
- 6C (Canadian Dollar)
- 6S (Swiss Franc)

**Interest Rates:**
- ZN (10-Year T-Note)
- ZB (30-Year T-Bond)
- ZF (5-Year T-Note)
- ZT (2-Year T-Note)

**Agriculture:**
- ZC (Corn)
- ZS (Soybeans)
- ZW (Wheat)
- ZM (Soybean Meal)
- ZL (Soybean Oil)

**Crypto (Coinbase Derivatives):**
- MBT (Micro Bitcoin)
- MET (Micro Ether)

---

**End of PRD**
