# Ralph Trades V3.8.1 Engine

**Self-learning quantitative strategy discovery engine.**

The engine is the "brain" of Ralph V3. It runs a continuous loop of:
1. **Observing** the market regime (using Online K-Means)
2. **Selecting** a strategy+instrument pair (using Thompson Sampling)
3. **Optimizing** parameters (using Bayesian Optimization with timeframe exploration)
4. **Backtesting** with Volatility-Adjusted Slippage
5. **Validating** using Global Deflated Sharpe Ratio (DSR)
6. **Simulating** Apex phases (Phase 1, 2, 3 evaluation)

## Key Features

- **10 Strategies** - orb, trend, trend_mtf, mr, donchian, va, keltner, bb_squeeze, stoch_pop, session_mom
- **Multi-Timeframe** - 1m→60m resampling at runtime (V3.7)
- **Timeframe Exploration** - Base timeframe as Bayesian hyperparameter (V3.8)
- **Phase Weight Config** - Prioritize Phase 1, 2, or 3 optimization (V3.8.1)
- **5 Parallel Workers** - ~30 backtests/second
- **Apex Integration** - Monte Carlo simulation of Apex rules

## Directory Structure

```
engine/
├── src/
│   ├── main.py             # Main discovery loop (RalphEngine class)
│   ├── coordinator.py      # Parallel worker management
│   ├── config.py           # Environment configuration
│   ├── strategies/         # 10 strategy implementations
│   ├── learning/           # Thompson Sampling, Bayesian, DSR, Regime
│   ├── core/               # Apex simulator
│   ├── data/               # Multi-timeframe data loader
│   ├── backtest/           # Vectorized backtester
│   └── database/           # SQLAlchemy models
├── data/
│   ├── nt_exports/         # NinjaTrader 1m bar exports
│   └── results/            # Parquet trade files
└── state/
    ├── status.json         # Runtime status
    └── mode.json           # Engine mode configuration
```

## Running

```bash
# Single worker
cd engine && source .venv/bin/activate
python -m src.main

# Parallel workers (recommended)
python -m src.coordinator
```

## Configuration

Key environment variables (see `config.py`):

```env
# Workers
RALPH_WORKERS=5

# Timeframe exploration
RALPH_TIMEFRAME_EXPLORATION=true
RALPH_EXPLORATION_TIMEFRAMES=1m,5m,15m

# Phase weights (V3.8.1)
RALPH_PHASE1_WEIGHT=0.33
RALPH_PHASE2_WEIGHT=0.33
RALPH_PHASE3_WEIGHT=0.34
```

## Documentation

See [../AGENTS.md](../AGENTS.md) for the authoritative project entry point.
