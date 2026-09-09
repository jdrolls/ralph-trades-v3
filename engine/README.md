# Ralph Trades V3.15.0 Engine

**Self-learning quantitative strategy discovery engine.**

The engine is the "brain" of Ralph V3. It runs a continuous loop of:
1. **Observing** the market regime (using Online K-Means)
2. **Selecting** a strategy+instrument pair (using Hierarchical Thompson Sampling)
3. **Optimizing** parameters (using Bayesian Optimization with timeframe + contract size exploration)
4. **Backtesting** with Per-Strategy Volatility-Adjusted Slippage (V3.15)
5. **Validating** using Global Deflated Sharpe Ratio (DSR)
6. **Simulating** Apex phases (Phase 1, 2, 3 evaluation)

## Key Features

- **15 Strategies** - 10 original + 5 V3.13 scalping strategies
- **27 Instruments** - Across 5 families (Indices, Metals, Energy, Currencies, Rates)
- **Multi-Timeframe** - 1m→60m resampling at runtime (V3.7)
- **Timeframe Exploration** - Base timeframe as Bayesian hyperparameter (V3.8)
- **Contract Size Exploration** - 0.1 to 2.0 as Bayesian hyperparameter (V3.14)
- **Per-Strategy Slippage** - Aggressive/Standard/Pessimistic tiers (V3.15)
- **ATR Expansion Filters** - False breakout rejection for 4 strategies (V3.15)
- **O(n) Numba Indicators** - Sliding sums + monotonic deques (V3.15)
- **16 Parallel Workers** - ~14 runs/minute via coordinator
- **Apex Integration** - Phase 1/2/3 simulation with early-exit optimization

## Directory Structure

```
engine/
├── src/
│   ├── main.py             # Main discovery loop (RalphEngine class)
│   ├── coordinator.py      # Parallel worker management
│   ├── config.py           # Pydantic settings + SLIPPAGE_TIERS
│   ├── strategies/         # 15 strategy implementations
│   │   ├── __init__.py     # BaseStrategy + registry + slippage_tier
│   │   ├── orb.py          # + ATR expansion filter (V3.15)
│   │   ├── donchian.py     # + ATR expansion filter (V3.15)
│   │   ├── keltner.py      # + ATR expansion filter (V3.15)
│   │   ├── bb_squeeze.py   # + ATR expansion filter (V3.15)
│   │   ├── va.py           # VWAP + ATR rewrite (V3.15)
│   │   └── ...             # 10 more strategies
│   ├── learning/           # Thompson Sampling, Bayesian, DSR, Regime
│   ├── core/               # Apex simulator
│   ├── data/               # Multi-timeframe data loader with cache
│   ├── backtest/           # Numba JIT vectorized backtester
│   ├── indicators/         # Numba JIT indicator library (O(n))
│   └── database/           # SQLAlchemy models
├── data/
│   ├── nt_exports/         # NinjaTrader 1m bar exports + parquet cache
│   └── results/            # Parquet trade files
└── state/
    ├── status.json         # Runtime status (do NOT commit)
    └── mode.json           # Engine mode configuration
```

## Running

```bash
# Single worker (development)
cd engine && source .venv/bin/activate
python -m src.main

# Parallel workers (production - recommended)
python -m src.coordinator --workers 16
```

## Configuration

Key environment variables (see `config.py`):

```env
# Workers
RALPH_WORKERS=16
# BLAS/OpenMP/Numba threads per discovery worker (issue #1692). Default 1.
# Applied before numerical imports via src.thread_budget.apply_thread_budget.
RALPH_BLAS_THREADS=1

# Timeframe exploration
RALPH_TIMEFRAME_EXPLORATION=true
RALPH_EXPLORATION_TIMEFRAMES=1m,5m,15m

# Contract size exploration (V3.14)
RALPH_CONTRACT_SIZE_EXPLORATION=true
RALPH_CONTRACT_SIZES=0.1,0.2,0.5,1.0,2.0

# Hierarchical bandit (V3.15)
RALPH_USE_HIERARCHICAL_BANDIT=true
RALPH_HIERARCHICAL_PRIOR_WEIGHT=0.3
RALPH_MIN_TRIALS_PER_PAIR=100

# Exploration settings (V3.11)
RALPH_EXPLORATION_EPSILON=0.15
RALPH_USE_UCB_ACQUISITION=true

# Phase weights (V3.8.1)
RALPH_PHASE1_WEIGHT=0.33
RALPH_PHASE2_WEIGHT=0.33
RALPH_PHASE3_WEIGHT=0.34
```

## Documentation

See [../AGENTS.md](../AGENTS.md) for the authoritative project entry point.
