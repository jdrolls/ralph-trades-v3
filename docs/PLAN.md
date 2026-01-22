# Ralph Trades V3: Implementation Plan

**Version:** 1.0.0  
**Created:** 2026-01-21  
**Status:** APPROVED - Ready for Implementation

---

## Executive Summary

Ralph Trades V3 transforms the random-search strategy finder into a **self-learning, market-agnostic discovery engine** that:

1. **Remembers** every test ever run (successes AND failures)
2. **Learns** which strategies work in which market conditions
3. **Adapts** search to focus compute on high-probability areas
4. **Visualizes** reasoning in real-time via a web dashboard
5. **Expands** knowledge by researching new strategies when current ones are exhausted

---

## Architecture Decisions (Locked)

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Database | PostgreSQL on VPS | Low latency to engine, full control |
| Initial Regimes | 4 | Start simple, documented extension process |
| Parameter Search | Bayesian (default) | Grid only for <10 total combinations |
| Research Trigger | Automated on exhaustion | LLM-powered, context-aware |
| Notifications | Dashboard + Telegram + Google Sheets | Sheets deprecated eventually |
| Dashboard Location | VPS (http://ip:3000) | Domain later |

---

## System Architecture

```
                              RALPH TRADES V3
    ┌─────────────────────────────────────────────────────────────────┐
    │                                                                  │
    │  ┌─────────────┐    ┌─────────────┐    ┌─────────────────────┐  │
    │  │   BRAIN     │    │   ENGINE    │    │      ORACLE         │  │
    │  │ (PostgreSQL)│◄──►│  (Python)   │◄──►│  (ML Components)    │  │
    │  │             │    │             │    │  - Regime Detector  │  │
    │  │ Port: 5432  │    │ systemd svc │    │  - Thompson Sampler │  │
    │  └─────────────┘    └─────────────┘    │  - Bayesian Opt     │  │
    │        │                  │            │  - DSR Validator    │  │
    │        │                  │            └─────────────────────┘  │
    │        │                  │                                      │
    │        ▼                  ▼                                      │
    │  ┌─────────────────────────────────────────────────────────┐    │
    │  │                    HONO API (Bun)                        │    │
    │  │                    Port: 4000                            │    │
    │  └─────────────────────────────────────────────────────────┘    │
    │                            │                                     │
    │        ┌───────────────────┼───────────────────┐                │
    │        ▼                   ▼                   ▼                │
    │  ┌───────────┐      ┌───────────┐      ┌───────────────┐       │
    │  │ DASHBOARD │      │ TELEGRAM  │      │ GOOGLE SHEETS │       │
    │  │ (Next.js) │      │   BOT     │      │  (Legacy)     │       │
    │  │ Port:3000 │      │           │      │               │       │
    │  └───────────┘      └───────────┘      └───────────────┘       │
    │                                                                  │
    │  ┌─────────────────────────────────────────────────────────┐    │
    │  │              RESEARCH MODULE (LLM)                       │    │
    │  │         Triggered when strategies exhausted              │    │
    │  └─────────────────────────────────────────────────────────┘    │
    │                                                                  │
    └─────────────────────────────────────────────────────────────────┘
    
    DEPLOYMENT: Ubuntu VPS (dora)
    SYNC: ~/live/ralph-trades-v3/ via Syncthing
```

---

## Directory Structure

```
~/live/ralph-trades-v3/
├── docs/
│   ├── PLAN.md                    # This file
│   ├── ARCHITECTURE.md            # Detailed system design
│   ├── EXTENDING.md               # How to add instruments, strategies, regimes
│   └── RUNBOOK.md                 # Operations guide
│
├── engine/                        # Python - Core backtest engine
│   ├── pyproject.toml
│   ├── src/
│   │   ├── __init__.py
│   │   ├── main.py                # Entry point
│   │   ├── config.py              # Environment/settings
│   │   │
│   │   ├── core/
│   │   │   ├── backtest.py        # Pessimistic backtest runner
│   │   │   ├── instruments.py     # Load from DB
│   │   │   ├── strategies.py      # Strategy implementations
│   │   │   └── metrics.py         # Sharpe, Sortino, etc.
│   │   │
│   │   ├── learning/
│   │   │   ├── regime.py          # K-Means regime detector
│   │   │   ├── bandit.py          # Thompson Sampling
│   │   │   ├── bayesian.py        # Gaussian Process optimizer
│   │   │   └── dsr.py             # Deflated Sharpe Ratio
│   │   │
│   │   ├── database/
│   │   │   ├── connection.py      # PostgreSQL pool
│   │   │   ├── models.py          # SQLAlchemy models
│   │   │   ├── runs.py            # Run CRUD
│   │   │   ├── bandits.py         # Bandit weights CRUD
│   │   │   └── regimes.py         # Regime history CRUD
│   │   │
│   │   ├── notifications/
│   │   │   ├── telegram.py        # Telegram bot integration
│   │   │   └── sheets.py          # Google Sheets integration
│   │   │
│   │   └── utils/
│   │       ├── hashing.py         # Parameter deduplication
│   │       └── logging.py         # Structured logging
│   │
│   └── tests/
│
├── api/                           # TypeScript - Hono REST API
│   ├── package.json
│   ├── tsconfig.json
│   ├── src/
│   │   ├── index.ts
│   │   ├── db.ts                  # Postgres client
│   │   ├── routes/
│   │   │   ├── runs.ts
│   │   │   ├── bandits.ts
│   │   │   ├── regimes.ts
│   │   │   ├── winners.ts
│   │   │   ├── stats.ts
│   │   │   └── research.ts
│   │   └── websocket.ts           # Live updates
│   └── Dockerfile
│
├── dashboard/                     # TypeScript - Next.js frontend
│   ├── package.json
│   ├── next.config.js
│   ├── src/
│   │   ├── app/
│   │   │   ├── layout.tsx
│   │   │   ├── page.tsx           # Main dashboard
│   │   │   ├── runs/
│   │   │   │   └── page.tsx       # Run explorer
│   │   │   ├── heatmap/
│   │   │   │   └── page.tsx       # Strategy x Instrument
│   │   │   ├── regimes/
│   │   │   │   └── page.tsx       # Regime timeline
│   │   │   ├── winners/
│   │   │   │   └── page.tsx       # Leaderboard
│   │   │   └── research/
│   │   │       └── page.tsx       # Paper/idea browser
│   │   ├── components/
│   │   │   ├── HeatMap.tsx
│   │   │   ├── RegimeTimeline.tsx
│   │   │   ├── RunTable.tsx
│   │   │   ├── BayesianSurface.tsx
│   │   │   └── LiveRunCard.tsx
│   │   └── lib/
│   │       └── api.ts             # API client
│   └── Dockerfile
│
├── research/                      # Python - LLM research module
│   ├── crawler.py                 # Fetch papers from ArXiv/SSRN
│   ├── extractor.py               # Parse strategies from papers
│   ├── generator.py               # Generate new strategy ideas
│   └── prompts/
│       ├── extract_strategy.md
│       └── generate_ideas.md
│
├── scripts/
│   ├── init_db.sql                # Full schema
│   ├── seed_instruments.py        # Load from instruments.json
│   ├── seed_strategies.py         # Load from strategy_presets_v2.json
│   └── migrate_legacy.py          # Import old runs if any
│
├── docker-compose.yml
├── .env.example
└── README.md
```

---

## Database Schema

### Core Tables

```sql
-- ═══════════════════════════════════════════════════════════════════════════
-- INSTRUMENTS: Every tradeable asset
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE instruments (
    id TEXT PRIMARY KEY,                    -- "NQ.v.0"
    symbol TEXT NOT NULL,                   -- "NQ"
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

-- ═══════════════════════════════════════════════════════════════════════════
-- STRATEGY_TYPES: Classes of trading logic
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE strategy_types (
    id TEXT PRIMARY KEY,                    -- "orb", "trend", "mr"
    name TEXT NOT NULL,                     -- "Opening Range Breakout"
    description TEXT,
    category TEXT,                          -- "breakout", "trend", "reversion"
    parameter_schema JSONB NOT NULL,        -- Valid parameter ranges
    active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT NOW()
);

-- ═══════════════════════════════════════════════════════════════════════════
-- REGIMES: Market state classifications
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE regimes (
    id SERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,              -- "HighVol_TrendUp"
    description TEXT,
    volatility_range TEXT,                  -- "high", "low"
    trend_direction TEXT,                   -- "up", "down", "neutral"
    detection_rules JSONB,
    color TEXT,                             -- For dashboard visualization
    created_at TIMESTAMP DEFAULT NOW()
);

-- Initial 4 regimes
INSERT INTO regimes (name, description, volatility_range, trend_direction, color) VALUES
('LowVol_Ranging', 'Low volatility, sideways price action', 'low', 'neutral', '#6B7280'),
('LowVol_Trending', 'Low volatility, directional move', 'low', 'up', '#10B981'),
('HighVol_Ranging', 'High volatility, choppy action', 'high', 'neutral', '#F59E0B'),
('HighVol_Trending', 'High volatility, strong trend', 'high', 'up', '#EF4444');

-- ═══════════════════════════════════════════════════════════════════════════
-- RUNS: Every backtest execution
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    
    -- What was tested
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    parameters JSONB NOT NULL,
    parameter_hash TEXT NOT NULL,           -- For deduplication
    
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
    engine_version TEXT,
    raw_results JSONB
);

CREATE INDEX idx_runs_hash_regime ON runs(parameter_hash, regime_id);
CREATE INDEX idx_runs_strategy_instrument ON runs(strategy_type_id, instrument_id);
CREATE INDEX idx_runs_passed ON runs(passed_filter) WHERE passed_filter = TRUE;
CREATE INDEX idx_runs_timestamp ON runs(run_timestamp DESC);

-- ═══════════════════════════════════════════════════════════════════════════
-- BANDIT_WEIGHTS: Thompson Sampling state
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE bandit_weights (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    alpha REAL DEFAULT 1.0,                 -- Beta distribution param
    beta REAL DEFAULT 1.0,
    
    total_trials INTEGER DEFAULT 0,
    total_wins INTEGER DEFAULT 0,
    
    last_updated TIMESTAMP DEFAULT NOW(),
    
    UNIQUE(strategy_type_id, instrument_id, regime_id)
);

-- ═══════════════════════════════════════════════════════════════════════════
-- OPTIMIZER_STATE: Bayesian optimizer checkpoints
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE optimizer_state (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    model_pickle BYTEA,                     -- Serialized sklearn model
    observation_count INTEGER DEFAULT 0,
    best_score REAL,
    best_params JSONB,
    exhausted BOOLEAN DEFAULT FALSE,        -- True when space fully explored
    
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
    
    -- Features used for classification
    atr_20d REAL,
    atr_pct REAL,                           -- ATR as % of price
    adx_14d REAL,
    price_vs_sma200 REAL,                   -- % above/below
    
    raw_features JSONB,
    
    UNIQUE(date, instrument_id)
);

-- ═══════════════════════════════════════════════════════════════════════════
-- WINNERS: Strategies that passed all filters
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE winners (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID REFERENCES runs(id),
    
    -- Denormalized for display
    strategy_type_id TEXT,
    instrument_id TEXT,
    parameters JSONB,
    
    -- Metrics
    net_profit REAL,
    sharpe_ratio REAL,
    deflated_sharpe REAL,
    trials_at_discovery INTEGER,
    
    -- Status workflow
    status TEXT DEFAULT 'discovered',       -- discovered, validated, deployed, retired
    
    -- Generated code
    ninja_script TEXT,
    
    -- Notifications
    notified_telegram BOOLEAN DEFAULT FALSE,
    notified_sheets BOOLEAN DEFAULT FALSE,
    
    created_at TIMESTAMP DEFAULT NOW(),
    validated_at TIMESTAMP,
    deployed_at TIMESTAMP
);

-- ═══════════════════════════════════════════════════════════════════════════
-- RESEARCH: Strategy knowledge base
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE research_papers (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    authors TEXT,
    source TEXT,                            -- "ArXiv", "SSRN", "Book"
    url TEXT,
    abstract TEXT,
    full_text TEXT,
    
    -- LLM analysis
    summary TEXT,
    extracted_strategies JSONB,
    relevance_score REAL,
    
    -- Status
    fetched_at TIMESTAMP DEFAULT NOW(),
    analyzed_at TIMESTAMP,
    reviewed BOOLEAN DEFAULT FALSE
);

CREATE TABLE strategy_ideas (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    source_paper_id INTEGER REFERENCES research_papers(id),
    
    -- Logic
    logic_pseudocode TEXT,
    entry_rules TEXT,
    exit_rules TEXT,
    suitable_instruments TEXT[],
    
    -- Implementation
    estimated_complexity TEXT,              -- "simple", "medium", "complex"
    parameter_suggestions JSONB,
    
    -- Status
    implemented BOOLEAN DEFAULT FALSE,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    implementation_notes TEXT,
    
    created_at TIMESTAMP DEFAULT NOW()
);

-- ═══════════════════════════════════════════════════════════════════════════
-- EXHAUSTION TRACKING: Know when to trigger research
-- ═══════════════════════════════════════════════════════════════════════════
CREATE TABLE space_exhaustion (
    id SERIAL PRIMARY KEY,
    strategy_type_id TEXT REFERENCES strategy_types(id),
    instrument_id TEXT REFERENCES instruments(id),
    regime_id INTEGER REFERENCES regimes(id),
    
    total_possible INTEGER,                 -- Estimated parameter combinations
    total_tested INTEGER DEFAULT 0,
    coverage_pct REAL DEFAULT 0,
    exhausted_at TIMESTAMP,
    
    UNIQUE(strategy_type_id, instrument_id, regime_id)
);

-- View: Check if research is needed
CREATE VIEW research_trigger AS
SELECT 
    COUNT(*) FILTER (WHERE exhausted_at IS NOT NULL) as exhausted_spaces,
    COUNT(*) as total_spaces,
    ROUND(100.0 * COUNT(*) FILTER (WHERE exhausted_at IS NOT NULL) / NULLIF(COUNT(*), 0), 1) as exhaustion_pct
FROM space_exhaustion;
```

---

## Learning Components

### 1. Regime Detection

**File:** `engine/src/learning/regime.py`

Classifies markets into 4 states based on:
- **Volatility:** 20-day ATR as % of price
- **Trend Strength:** 14-day ADX
- **Trend Direction:** Price vs 200 SMA

```python
class RegimeDetector:
    """
    K-Means clustering for market regime detection.
    
    Regimes:
    0 = LowVol_Ranging  (ATR% < median, ADX < 25)
    1 = LowVol_Trending (ATR% < median, ADX >= 25)
    2 = HighVol_Ranging (ATR% >= median, ADX < 25)
    3 = HighVol_Trending (ATR% >= median, ADX >= 25)
    """
```

### 2. Thompson Sampling (Bandit)

**File:** `engine/src/learning/bandit.py`

Selects which strategy type to test next. Balances:
- **Exploitation:** Test strategies that have worked
- **Exploration:** Try uncertain strategies to learn

### 3. Bayesian Optimization

**File:** `engine/src/learning/bayesian.py`

Within a strategy type, suggests optimal parameters using:
- **Gaussian Process:** Models the performance surface
- **Expected Improvement:** Picks points likely to beat current best

### 4. Deflated Sharpe Ratio

**File:** `engine/src/learning/dsr.py`

Prevents false positives by raising the bar based on trial count.

---

## Main Loop

```python
# engine/src/main.py

async def main_loop():
    """The Ralph V3 main loop."""
    
    while True:
        # 1. REGIME CHECK
        for instrument in get_active_instruments():
            regime = regime_detector.classify_today(instrument)
            save_regime_history(instrument, regime)
        
        # 2. CHECK EXHAUSTION → TRIGGER RESEARCH
        if all_spaces_exhausted():
            await trigger_research_module()
        
        # 3. SELECT INSTRUMENT (no preference - goes where results are)
        instrument = bandit.select_instrument()
        regime = get_current_regime(instrument)
        
        # 4. SELECT STRATEGY TYPE (Thompson Sampling)
        strategy_type = bandit.select_strategy(instrument, regime)
        
        # 5. CHECK SPACE EXHAUSTION
        optimizer = get_optimizer(strategy_type, instrument, regime)
        if optimizer.exhausted:
            mark_space_exhausted(strategy_type, instrument, regime)
            continue
        
        # 6. SUGGEST PARAMETERS (Bayesian)
        params = optimizer.suggest()
        param_hash = hash_params(strategy_type, instrument, params)
        
        # 7. DEDUPLICATE
        if run_exists(param_hash, regime):
            continue
        
        # 8. EXECUTE BACKTEST
        result = await run_pessimistic_backtest(
            strategy_type, instrument, params
        )
        
        # 9. RECORD
        run_id = save_run(strategy_type, instrument, params, regime, result)
        
        # 10. LEARN
        optimizer.record(params, result.sharpe)
        passed = result.sharpe > 1.5 and result.profit_factor > 1.5
        bandit.update(strategy_type, instrument, regime, success=passed)
        
        # 11. VALIDATE WINNERS
        if passed:
            n_trials = count_trials(strategy_type, instrument, regime)
            min_sharpe = dsr.minimum_required(n_trials)
            
            if result.sharpe > min_sharpe:
                winner = save_winner(run_id, result, n_trials)
                
                # Notify
                await notify_telegram(winner)
                await notify_sheets(winner)
                await broadcast_websocket(winner)
        
        # 12. PACE
        await asyncio.sleep(0.5)
```

---

## Research Module

Triggered when `space_exhaustion` coverage reaches threshold (e.g., 90%).

### Crawler

Fetches papers from:
- ArXiv (quantitative finance)
- SSRN (working papers)
- QuantConnect forums

### Extractor

Uses Claude to parse papers:

```markdown
# Strategy Extraction Prompt

You are analyzing a quantitative trading paper. Extract:

1. **Strategy Name:** Short identifier
2. **Category:** trend, reversion, breakout, momentum, volatility
3. **Entry Logic:** Step-by-step conditions
4. **Exit Logic:** How positions are closed
5. **Parameters:** What can be tuned (with suggested ranges)
6. **Suitable Markets:** Which instruments this applies to

CRITICAL: Check against existing strategies and DO NOT extract duplicates:
{existing_strategies_list}

Paper:
{paper_content}
```

### Generator

When existing papers are exhausted, generates new ideas:

```markdown
# Strategy Generation Prompt

You are a quantitative researcher. Generate novel strategy ideas that:

1. Are NOT in this existing list: {existing_strategies}
2. Are feasible for retail futures trading
3. Have clear, testable entry/exit rules
4. Can be parameterized for optimization

Focus on:
- Underexplored timeframes (weekly, monthly patterns)
- Cross-asset relationships
- Seasonality and calendar effects
- Microstructure edges

Generate 5 new strategy ideas with full specifications.
```

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/stats` | Dashboard summary stats |
| GET | `/api/runs` | Paginated run history |
| GET | `/api/runs/:id` | Single run details |
| GET | `/api/bandits` | Current bandit weights |
| GET | `/api/regimes/current` | Today's regime per instrument |
| GET | `/api/regimes/history` | Regime timeline |
| GET | `/api/heatmap` | Strategy x Instrument matrix |
| GET | `/api/winners` | Leaderboard |
| POST | `/api/winners/:id/validate` | Mark as validated |
| POST | `/api/winners/:id/deploy` | Mark as deployed |
| GET | `/api/research/papers` | Paper list |
| GET | `/api/research/ideas` | Strategy ideas |
| GET | `/api/exhaustion` | Space exhaustion status |
| WS | `/ws/live` | Real-time run updates |

---

## Implementation Phases

### Phase 1: Foundation (3-4 days)
- [ ] Create full directory structure
- [ ] Set up PostgreSQL on VPS with Docker
- [ ] Create database schema (init_db.sql)
- [ ] Seed instruments from instruments.json
- [ ] Seed strategy types from strategy_presets_v2.json
- [ ] Build Python database connection layer
- [ ] Write EXTENDING.md documentation

### Phase 2: Learning Core (4-5 days)
- [ ] Implement RegimeDetector (K-Means)
- [ ] Implement ThompsonSampler (Bandit)
- [ ] Implement BayesianParamOptimizer (skopt wrapper)
- [ ] Implement DSR calculator
- [ ] Migrate PessimisticExecution.py
- [ ] Unit tests for all learning components

### Phase 3: Engine (3-4 days)
- [ ] Build main.py with full loop
- [ ] Integrate all learning components
- [ ] Add deduplication logic
- [ ] Add space exhaustion tracking
- [ ] Add structured logging
- [ ] Local testing with small dataset

### Phase 4: Notifications (2 days)
- [ ] Telegram bot integration
- [ ] Google Sheets integration (reuse existing)
- [ ] Winner notification workflow

### Phase 5: API (3 days)
- [ ] Set up Hono project
- [ ] Implement all REST endpoints
- [ ] Add WebSocket for live updates
- [ ] API documentation

### Phase 6: Dashboard (5-6 days)
- [ ] Set up Next.js project
- [ ] Main dashboard page
- [ ] Run explorer with search/filter
- [ ] Heatmap visualization
- [ ] Regime timeline
- [ ] Winners leaderboard
- [ ] Dark theme styling

### Phase 7: Deployment (2 days)
- [ ] docker-compose.yml finalization
- [ ] Caddy reverse proxy setup
- [ ] systemd service for engine
- [ ] Syncthing configuration
- [ ] End-to-end testing on VPS

### Phase 8: Research Module (3-4 days)
- [ ] Paper crawler
- [ ] LLM extraction pipeline
- [ ] Strategy idea generator
- [ ] Integration with main loop

---

## Success Metrics

| Metric | Target | How Measured |
|--------|--------|--------------|
| Compute Efficiency | 80% fewer duplicate tests | `unique_runs / total_attempts` |
| Discovery Rate | 1 winner per 10,000 runs | `winners / total_runs` |
| Regime Accuracy | 70%+ | Cross-validation on historical |
| DSR Validation | 0 false positives live | Winners that fail in sim |
| Dashboard Latency | <200ms page loads | Real monitoring |
| Research Quality | 50%+ ideas implementable | Manual review |

---

## Estimated Timeline

| Phase | Duration | Cumulative |
|-------|----------|------------|
| Phase 1: Foundation | 4 days | 4 days |
| Phase 2: Learning | 5 days | 9 days |
| Phase 3: Engine | 4 days | 13 days |
| Phase 4: Notifications | 2 days | 15 days |
| Phase 5: API | 3 days | 18 days |
| Phase 6: Dashboard | 6 days | 24 days |
| Phase 7: Deployment | 2 days | 26 days |
| Phase 8: Research | 4 days | 30 days |

**Total: ~30 days to full implementation**

---

## Next Steps

Upon approval, begin with **Phase 1: Foundation**:

1. Create full directory structure
2. Write `docker-compose.yml` for PostgreSQL
3. Create `init_db.sql` with full schema
4. Write seed scripts for instruments and strategies
5. Create `EXTENDING.md` documentation

---

**Status: Ready for review and approval.**
