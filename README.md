# Ralph Trades V3 - Apex Edition

**Self-Learning Strategy Discovery Engine with Apex Trader Funding Integration**

[![Version](https://img.shields.io/badge/version-3.15.0-blue.svg)](CHANGELOG.md)
[![Status](https://img.shields.io/badge/status-production-green.svg)](docs/RUNBOOK.md)
[![License](https://img.shields.io/badge/license-Private-red.svg)]()

---

## What is Ralph V3?

Ralph V3 is a **machine learning-powered strategy discovery engine** that automatically finds profitable futures trading strategies and validates them against **Apex Trader Funding** evaluation criteria.

### Key Innovation

Unlike traditional backtesting systems, Ralph V3 evaluates every strategy against **real Apex Phase 1, 2, and 3 requirements**, ensuring discovered strategies are immediately deployable to funded accounts.

### Current Capabilities (V3.15.0)

- **15 Strategies** (including 5 scalping strategies for Phase 2/3)
- **27 Instruments** across 5 families (Indices, Metals, Energy, Currencies, Rates)
- **7 Timeframes** (1m, 2m, 5m, 10m, 15m, 30m, 60m - all derived from 1m)
- **~14 runs/minute** with 16 parallel workers (systemd managed)
- **Numba JIT optimization** - 40x faster backtests, O(n) indicators
- **Per-strategy slippage tiers** - Realistic execution modeling
- **ATR expansion filters** - False breakout rejection in ranging markets
- **Apex early-exit** - Losing strategies filtered in <1s
- **Exploration/Exploitation balance** - V3.11 prevents strategy type monopoly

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
# Check service status
ssh dora "systemctl status ralph-engine && systemctl --user status ralph-api"

# View logs
ssh dora "journalctl -u ralph-engine -n 50"

# Restart engine
ssh dora "sudo systemctl restart ralph-engine"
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
│                     RALPH TRADES V3.15                          │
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
