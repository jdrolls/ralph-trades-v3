# Ralph Trades V3 Engine

**Self-learning quantitative strategy discovery engine.**

The engine is the "brain" of Ralph V3. It runs a continuous loop of:
1.  **Observing** the market regime (using Online K-Means).
2.  **Selecting** a strategy type to test (using Thompson Sampling).
3.  **Optimizing** parameters (using Bayesian Optimization with Robustness Jitter).
4.  **Backtesting** with Volatility-Adjusted Slippage.
5.  **Validating** using Global Deflated Sharpe Ratio (DSR).

## Key Features

*   **Robustness First:** Prioritizes parameter stability over peak performance.
*   **Global Statistical Rigor:** DSR accounts for every test ever run.
*   **Reality Simulation:** Models slippage dynamically based on volatility.
*   **Zero Look-Ahead:** Uses online learning for regime detection.

## Directory Structure

*   `src/main.py`: Entry point and main discovery loop.
*   `src/learning/`: Bandit, Bayesian Optimizer, Regime Detector, DSR.
*   `src/backtest/`: High-performance Vectorized Backtester.
*   `src/database/`: SQLAlchemy models and connection logic.
*   `src/data/`: Data loading and caching.

## Running

Ensure you have the virtual environment active:

```bash
# From engine/ directory
python -m src.main
```

## Robustness Upgrade (V3.3)

See `../docs/ROBUSTNESS_UPGRADE.md` for details on the architectural shift to robust learning.
