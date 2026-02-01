# Ralph Trades V3.9.0 Documentation Index

**Version:** 3.9.0 "Numba JIT Optimization"  
**Last Updated:** 2026-02-01

---

## Quick Start

| Document | Purpose |
|----------|---------|
| [../AGENTS.md](../AGENTS.md) | **AI Agent entry point - START HERE** |
| [QUICKSTART.md](QUICKSTART.md) | Local development setup |

---

## V3.9.0 Features (Numba JIT Optimization)

**NEW:** 40x faster backtests via Numba JIT compilation. Core backtest loop compiled to native machine code.

| Feature | Description |
|---------|-------------|
| **Numba JIT Backtest** | Core loop: 4.6s → ~0.5s per backtest (40x faster) |
| **Signal Pre-filtering** | Skip 90-95% of bars when flat |
| **Pre-computed Session Close** | Flags stored in parquet cache (8000ms → 26ms) |
| **Batched Apex Simulation** | All starting dates in single Numba call |
| **~660 runs/hour** | With 6 workers (was ~160 runs/hour in V3.8) |

### V3.9 Deployment Notes
- **Cache rebuild required:** Delete `engine/data/nt_exports/cache/*.parquet` after deploy
- **First load is slow:** ~12s per instrument to compute session close flags (one-time)
- **Numba warmup:** First run takes ~1.4s for JIT compilation (cached thereafter)

---

## V3.8.1 Features (Phase Weight Configuration)

**NEW:** Configurable phase weights for optimization prioritization. Most strategies excel at Phase 1 but struggle with Phase 2/3. Now you can focus discovery on specific phases.

| Feature | Description |
|---------|-------------|
| **Phase Weight Environment Variables** | `RALPH_PHASE1/2/3_WEIGHT` to prioritize phases |
| **Dashboard Fixes** | Fixed NaN% in pass rates, empty P1/P2/P3 tabs, variants dropdown |
| **Migration** | `scripts/migrate_v3-8-1_fix_category_view.sql` |

---

## V3.8.0 Features (Timeframe Exploration)

**NEW:** Timeframe is now a Bayesian hyperparameter. The engine automatically discovers optimal base timeframes (1m, 5m, 15m) for each strategy-instrument combination.

| Feature | Description |
|---------|-------------|
| **Timeframe as Hyperparameter** | Bayesian optimizer includes `base_timeframe` as categorical variable |
| **Automatic Discovery** | Engine explores 1m, 5m, 15m timeframes during optimization |
| **Database Storage** | `base_timeframe` and `required_timeframes` columns on runs/winners |
| **Dashboard Visibility** | TF column in leaderboard, badges on explorer cards and detail pages |
| **Config Control** | `RALPH_TIMEFRAME_EXPLORATION=true/false` to enable/disable |

---

## V3.7 Features (Multi-Timeframe - Inherited)

| Feature | Description |
|---------|-------------|
| **On-the-fly Resampling** | 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime |
| **Zero Storage Overhead** | Single source of truth (1m bars), no duplicate data |
| **Strategy Timeframe Declaration** | Strategies declare `required_timeframes = ["1m", "15m"]` |
| **10 Total Strategies** | orb, trend, trend_mtf, mr, donchian, va, keltner, bb_squeeze, stoch_pop, session_mom |

---

## Documentation by Topic

### Getting Started
| Document | Purpose |
|----------|---------|
| [QUICKSTART.md](QUICKSTART.md) | Local development setup, first run |
| [DEVELOPER_HANDOFF.md](DEVELOPER_HANDOFF.md) | Context for new developers joining |
| [PROJECT_OVERVIEW.md](PROJECT_OVERVIEW.md) | Full architecture and components |

### Operations
| Document | Purpose |
|----------|---------|
| [RUNBOOK.md](RUNBOOK.md) | **Operations playbook** - start/stop/monitor/troubleshoot |
| [INFRASTRUCTURE.md](INFRASTRUCTURE.md) | VPS setup, Cloudflare tunnel, services |
| [KNOWN_ISSUES.md](KNOWN_ISSUES.md) | Bug tracker with fixes and workarounds |

### Development
| Document | Purpose |
|----------|---------|
| [EXTENDING.md](EXTENDING.md) | **Adding strategies** - includes single-TF, multi-TF, and timeframe exploration |
| [DATABASE_REFERENCE.md](DATABASE_REFERENCE.md) | Schema reference, common queries, views |
| [API_REFERENCE.md](API_REFERENCE.md) | Full API endpoint documentation |
| [WINNER_MODEL.md](WINNER_MODEL.md) | Winner field definitions (status vs refinement_status) |

### Dashboard
| Document | Purpose |
|----------|---------|
| [STRATEGY_PAGE.md](STRATEGY_PAGE.md) | Strategy detail page documentation |

### Apex Integration
| Document | Purpose |
|----------|---------|
| [APEX_INTEGRATION.md](APEX_INTEGRATION.md) | Apex phase simulation, scoring, rules |

### Future
| Document | Purpose |
|----------|---------|
| [V4_ROADMAP.md](V4_ROADMAP.md) | Future enhancements and ideas |

---

## Strategy Registry (10 Strategies)

| Strategy | Category | Timeframes | Description |
|----------|----------|------------|-------------|
| `orb` | breakout | 1m* | Opening Range Breakout |
| `trend` | trend_following | 1m* | EMA Crossover |
| `trend_mtf` | trend_following | 1m, 15m | EMA with 15m trend confirmation |
| `mr` | mean_reversion | 1m* | RSI/Z-Score Mean Reversion |
| `donchian` | breakout | 1m* | Donchian Channel Breakout |
| `va` | mean_reversion | 1m* | Value Area Reversion |
| `keltner` | volatility | 1m* | Keltner Channel Breakout |
| `bb_squeeze` | volatility | 1m* | Bollinger Squeeze Breakout |
| `stoch_pop` | momentum | 1m* | Stochastic Pop |
| `session_mom` | time_based | 1m* | Asian/London Session Momentum |

*With V3.8 timeframe exploration enabled, Bayesian optimizer may test these strategies on 5m or 15m instead.

---

## Quick Links

| Resource | Location |
|----------|----------|
| **Dashboard** | http://69.30.247.103:3000 or https://ralph.rhds.dev |
| **API** | http://69.30.247.103:4000 |
| **VPS SSH** | `ssh dora` |
| **GitHub** | https://github.com/apexedgeagency/ralph-trades-v3 |
| **Database** | `postgresql://ralph:ralph@localhost:5432/ralph` |

---

## Archive

Historical documents organized by type:

### Plans (Completed Versions)
| Document | Version |
|----------|---------|
| [archive/plans/PLAN_v3-8.md](archive/plans/PLAN_v3-8.md) | V3.8 Timeframe Exploration |
| [archive/plans/PLAN_v3-7.md](archive/plans/PLAN_v3-7.md) | V3.7 Multi-Timeframe |
| [archive/plans/PLAN_v3-5.md](archive/plans/PLAN_v3-5.md) | V3.5 Full Spectrum |
| [archive/plans/PLAN_V3-4.md](archive/plans/PLAN_V3-4.md) | V3.4 Continuous Scoring |

### Reports
| Document | Description |
|----------|-------------|
| [archive/reports/CHANGELOG_V3-4-5.md](archive/reports/CHANGELOG_V3-4-5.md) | V3.4.5 Histogram |
| [archive/reports/SESSION_RETROSPECTIVE_20260126.md](archive/reports/SESSION_RETROSPECTIVE_20260126.md) | Session report |

### Legacy (Superseded)
| Document | Reason |
|----------|--------|
| [archive/legacy/AI_AGENT_ONBOARDING.md](archive/legacy/AI_AGENT_ONBOARDING.md) | Replaced by AGENTS.md |
| [archive/legacy/DEPLOYMENT_STATUS.md](archive/legacy/DEPLOYMENT_STATUS.md) | Merged into RUNBOOK.md |

---

## Directory Structure

```
docs/
├── INDEX.md                 # This file - documentation hub
├── QUICKSTART.md            # Getting started guide
├── PROJECT_OVERVIEW.md      # Full architecture
├── RUNBOOK.md               # Operations playbook
├── API_REFERENCE.md         # API documentation
├── DATABASE_REFERENCE.md    # Schema reference
├── WINNER_MODEL.md          # Winner field definitions
├── INFRASTRUCTURE.md        # VPS/Deployment
├── APEX_INTEGRATION.md      # Apex phases
├── EXTENDING.md             # Adding strategies
├── DEVELOPER_HANDOFF.md     # Onboarding
├── STRATEGY_PAGE.md         # Strategy detail page
├── KNOWN_ISSUES.md          # Bugs and fixes
├── V4_ROADMAP.md            # Future plans
└── archive/
    ├── plans/               # Completed version plans
    ├── reports/             # Session/changelog reports
    └── legacy/              # Superseded documents
```

---

## Document Standards

1. **Keep documents current** - Update when features change
2. **Use clear headings** - Enable quick scanning
3. **Include code examples** - Show, don't just tell
4. **Archive, don't delete** - Historical context is valuable
5. **Version headers** - Every doc should have version and last-updated date
