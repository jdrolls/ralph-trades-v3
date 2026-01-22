# Ralph Trades V3 - Apex Edition

**Self-Learning Strategy Discovery Engine with Apex Trader Funding Integration**

[![Version](https://img.shields.io/badge/version-3.1.0-blue.svg)](CHANGELOG.md)
[![Status](https://img.shields.io/badge/status-production-green.svg)](docs/DEPLOYMENT_STATUS.md)
[![License](https://img.shields.io/badge/license-Private-red.svg)]()

---

## What is Ralph V3?

Ralph V3 is a **machine learning-powered strategy discovery engine** that automatically finds profitable futures trading strategies and validates them against **Apex Trader Funding** evaluation criteria.

### Key Innovation

Unlike traditional backtesting systems, Ralph V3 evaluates every strategy against **real Apex Phase 1, 2, and 3 requirements**, ensuring discovered strategies are immediately deployable to funded accounts.

### Performance

- **3.5-4.0 backtests/second**
- **5-10% win rate** (Apex filter - stricter than generic Sharpe)
- **150-300 winners/day** (all Apex-validated)
- **Runs continuously 24/7**

## Quick Start

### 1. Start Database

```bash
cd ~/live/ralph-trades-v3
cp .env.example .env
# Edit .env with your POSTGRES_PASSWORD

docker-compose up -d postgres
```

### 2. Seed Data

```bash
cd engine
uv venv
source .venv/bin/activate
uv pip install -e .

python ../scripts/seed_instruments.py
python ../scripts/seed_strategies.py
```

### 3. Start API

```bash
cd ../api
bun install
bun run dev
```

### 4. Start Engine

```bash
cd ../engine
python -m src.main
```

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                     RALPH TRADES V3                              │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────────────┐  │
│  │   BRAIN     │    │   ENGINE    │    │      ORACLE         │  │
│  │ (PostgreSQL)│◄──►│  (Python)   │◄──►│  - Regime Detector  │  │
│  │             │    │             │    │  - Thompson Sampler │  │
│  │ Port: 5432  │    │ systemd svc │    │  - Bayesian Opt     │  │
│  └─────────────┘    └─────────────┘    │  - DSR Validator    │  │
│                                         └─────────────────────┘  │
│        ┌─────────────────────────────────────────────────┐      │
│        │                 HONO API (Port 4000)             │      │
│        └─────────────────────────────────────────────────┘      │
│        ┌─────────────────────────────────────────────────┐      │
│        │              NEXT.JS DASHBOARD (Port 3000)       │      │
│        └─────────────────────────────────────────────────┘      │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

## Key Components

### Learning System

| Component | Purpose |
|-----------|---------|
| **Regime Detection** | K-Means clustering classifies market into 4 states |
| **Thompson Sampling** | Multi-armed bandit selects which strategy to test |
| **Bayesian Optimization** | Gaussian Process suggests optimal parameters |
| **Deflated Sharpe Ratio** | Prevents false positives from multiple testing |

### Database Tables

| Table | Purpose |
|-------|---------|
| `runs` | Every backtest ever executed |
| `bandit_weights` | Thompson Sampling state |
| `optimizer_state` | Bayesian optimizer checkpoints |
| `regime_history` | Daily regime classifications |
| `winners` | Strategies that passed all filters |

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/stats` | Dashboard summary |
| GET | `/api/runs` | Paginated run history |
| GET | `/api/bandits` | Bandit weights |
| GET | `/api/regimes/current` | Today's regime |
| GET | `/api/heatmap` | Strategy x Instrument matrix |
| GET | `/api/winners` | Leaderboard |

## Extending

See `docs/EXTENDING.md` for guides on adding:

- New instruments
- New strategy types
- New regimes
- New research sources

## Documentation

- `docs/PLAN.md` - Full implementation plan
- `docs/EXTENDING.md` - Extension guides
- `docs/ARCHITECTURE.md` - System design

## License

Proprietary - Jonathan Rhoades
