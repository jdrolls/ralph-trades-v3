# Ralph Trades V5.1 - Apex Edition

**Self-Learning Strategy Discovery Engine with Apex Trader Funding Integration**

[![Version](https://img.shields.io/badge/version-5.1.1-blue.svg)](CHANGELOG.md)

> **Documentation:** See [AGENTS.md](AGENTS.md) for AI agent context and [docs/](docs/INDEX.md) for full documentation.
[![Status](https://img.shields.io/badge/status-production-green.svg)](docs/RUNBOOK.md)
[![License](https://img.shields.io/badge/license-Private-red.svg)]()

---

## What is Ralph V5?

Ralph V5 is a **machine learning-powered strategy discovery engine** that automatically finds profitable futures trading strategies and validates them against **Apex Trader Funding V4.0** evaluation criteria, with live execution via Tradovate API.

### Key Innovation

V5 inverts the optimization objective: **optimize for risk-adjusted market edge first** (Sharpe/Sortino/MaxDD), then use Apex compliance as a boolean filter. Strategies are ranked by a composite score (60% edge + 30% PA sustainability + 10% eval pass rate) on a 0-100 scale.

### Current Capabilities (V5.0)

- **15 Strategies** (including 5 scalping strategies)
- **32 Active Instruments** across 5 families (6 metals suspended per Apex rules)
- **7 Timeframes** (1m, 2m, 5m, 10m, 15m, 30m, 60m - all derived from 1m)
- **~14 runs/minute** with 16 parallel workers (systemd managed)
- **V5 composite scoring** — 0-100 scale (edge-first, Apex as filter)
- **Apex 4.0 rules** — simplified eval + PA gauntlet with EOD drawdown support
- **Live trading** — Tradovate API execution with IBKR market data feed
- **Numba JIT optimization** — 40x faster backtests, O(n) indicators
- **Exploration/Exploitation balance** — prevents strategy type monopoly

---

## Quick Start

### For AI Agents / New Developers

**Start with [AGENTS.md](AGENTS.md)** - The authoritative entry point with complete context.

### Documentation

| Document | Purpose |
|----------|---------|
| [AGENTS.md](AGENTS.md) | **AI Agent entry point** - Start here |
| [docs/INDEX.md](docs/INDEX.md) | Documentation navigation hub |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations playbook |
| [docs/EXTENDING.md](docs/EXTENDING.md) | Adding strategies & instruments |

### VPS Access

```bash
# Engine (user-level - NO sudo)
ssh ralph-discovery "systemctl --user status ralph-engine"
ssh ralph-discovery "journalctl --user -u ralph-engine -n 50"

# API/Dashboard (user-level)
ssh ralph-live "systemctl --user status ralph-api ralph-dashboard"

# Live executor (system-level - requires sudo)
# ssh ralph-live then: sudo systemctl status ralph-live
```

### Local Development

```bash
# Database
docker-compose up -d postgres

# API (port 4000)
cd api && bun install && bun run dev

# Dashboard (port 3000)
cd dashboard && bun install && bun run dev

# Engine
cd engine && source .venv/bin/activate && python -m src.main
```

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                     RALPH TRADES V5.0                           │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────────────┐  │
│  │   BRAIN     │    │   ENGINE    │    │      ORACLE         │  │
│  │ (PostgreSQL)│◄──►│  (Python)   │◄──►│  - Regime Detector  │  │
│  │             │    │  16 workers │    │  - Thompson Sampler │  │
│  │ Port: 5432  │    │             │    │  - Bayesian Opt     │  │
│  └─────────────┘    └──────┬──────┘    │  - Apex Simulator   │  │
│                            │           └─────────────────────┘  │
│                            │                                     │
│                            ▼                                     │
│                     ┌──────────────┐                             │
│                     │ STATUS FILE  │                             │
│                     └──────┬───────┘                             │
│                            │                                     │
│        ┌───────────────────▼─────────────────────────────┐      │
│        │                 HONO API (Port 4000)             │      │
│        └─────────────────────────────────────────────────┘      │
│        ┌─────────────────────────────────────────────────┐      │
│        │              NEXT.JS DASHBOARD (Port 3000)       │      │
│        └─────────────────────────────────────────────────┘      │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

---

## Version History

| Version | Date | Focus |
|---------|------|-------|
| **V5.0.0** | 2026-03-12 | Apex 4.0 engine overhaul — edge-first scoring, 2-mode sim, metals suspension |
| **V4.0.4** | 2026-02-16 | Live trading fixes, executor deployment |
| **V4.0.0** | 2026-02-14 | Live trading via Tradovate API, performance monitoring |
| **V3.15.0** | 2026-02-09 | Strategy Quality & Performance Sprint |
| V3.14.7 | 2026-02-07 | Dashboard Worker Count Fix |
| V3.14.0 | 2026-02-03 | Fractional Contract Sizing |
| V3.13.0 | 2026-02-02 | Scalping Suite (5 new strategies) |
| V3.11.2 | 2026-02-01 | Profit factor threshold fix (PF ≥ 1.05) |
| V3.11.1 | 2026-02-01 | Refinement queue fix, balanced phase selection |
| V3.11.0 | 2026-02-01 | Exploration/Exploitation rebalancing |
| V3.10.2 | 2026-02-01 | Systemd services, worker optimization |
| V3.10.0 | 2026-02-01 | Triple Bottleneck Optimization (Numba indicators, Apex early-exit) |
| V3.9.0 | 2026-02-01 | Numba JIT backtest optimization (40x faster) |
| V3.8.x | 2026-01-31 | Timeframe exploration, phase weights |
| V3.7.0 | 2026-01-31 | Multi-timeframe support |
| V3.6.x | 2026-01-27 | Category leaderboard |
| V3.5.x | 2026-01-25 | 9 strategies, 5 instrument families |
| V3.4.x | 2026-01-24 | Continuous scoring, parallel workers |
| V3.3.0 | 2026-01-23 | Robustness upgrade |

See [CHANGELOG.md](CHANGELOG.md) for full history.

---

## Key Components

### Learning System

| Component | Purpose |
|-----------|---------|
| **Regime Detection** | K-Means clustering classifies market into 4 states |
| **Thompson Sampling** | Multi-armed bandit selects strategy+instrument |
| **Bayesian Optimization** | Gaussian Process suggests optimal parameters |
| **Apex Simulator** | Validates against Phase 1, 2, 3 rules |
| **Deflated Sharpe Ratio** | Statistical validation for multiple testing |

### Database

| Table | Purpose |
|-------|---------|
| `runs` | Every backtest executed |
| `winners` | Strategies passing validation |
| `bandit_weights` | Thompson Sampling state |
| `optimizer_state` | Bayesian optimizer checkpoints |
| `category_leaderboard` | Grouped strategy view |

---

## API Highlights

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/stats` | Dashboard summary |
| GET | `/api/leaderboard` | Full leaderboard with filters |
| GET | `/api/categories` | Category-grouped view |
| GET | `/api/winners/:id` | Strategy details |
| GET | `/api/export/ninjascript/:id` | Generate .cs strategy file |

See [docs/API_REFERENCE.md](docs/API_REFERENCE.md) for complete API documentation.

---

## License

Proprietary - Jonathan Rhoades
