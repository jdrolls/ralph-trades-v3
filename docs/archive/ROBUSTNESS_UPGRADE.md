# Ralph Trades V3.3: Robustness Upgrade

**Date:** Jan 23, 2026
**Status:** Implemented

## Overview

Ralph V3.3 introduces a fundamental architectural shift from "Peak Optimization" (Curve Fitting) to "Robustness First" learning. This upgrade addresses four critical vulnerabilities identified in the Red Team analysis of V3.0.

## The 4 Pillars of Robustness

### 1. Global Deflated Sharpe Ratio (DSR)
**The Problem:** Previously, the "Trial Counter" reset for every new strategy type. This severely underestimated the probability of finding a winning strategy by pure luck.
**The Fix:**
- **Global Counter:** A persistent `GlobalStat` table now tracks `total_trials` across the entire lifetime of the engine.
- **Impact:** If the engine has run 50,000 tests since inception, the "Hurdle Rate" for a new strategy is calculated using $N=50,000$. This sets an extremely high bar for statistical significance, ensuring only truly anomalous performance passes.

### 2. Plateau Selection (Noise Injection)
**The Problem:** The engine previously selected parameter sets that yielded the highest backtest score (Peak Selection). These are often "fragile peaks" that collapse with slight changes in market noise.
**The Fix:**
- **Robust Backtesting:** Every parameter set is tested three times:
    1.  Base parameters
    2.  Parameters + 5% (Jitter Up)
    3.  Parameters - 5% (Jitter Down)
- **Scoring:** The final score is the **average** of these three runs.
- **Result:** Strategies that are sensitive to small parameter changes (fragile) are penalized. Strategies that perform well across a range of values (plateaus) are rewarded.

### 3. Volatility-Adjusted Slippage
**The Problem:** The simulation assumed guaranteed fills at the exact price, making high-frequency scalping strategies look artificially profitable.
**The Fix:**
- **Dynamic Slippage Model:** `Slippage = Eta * Current_Volatility`.
- **Logic:** In calm markets, slippage is low. In volatile (stormy) markets, slippage increases drastically.
- **Impact:** Strategies that try to "scalp noise" during volatility spikes will now be crushed by simulated transaction costs, reflecting reality.

### 4. Online Regime Detection
**The Problem:** The previous regime detector calculated "High Volatility" using the average of the *entire* dataset (including the future), creating Look-Ahead Bias.
**The Fix:**
- **Welford's Algorithm:** We now normalize data using an "Online Scaler" that updates its mean and variance incrementally with each new data point.
- **Mini-Batch K-Means:** Clusters are updated incrementally.
- **Result:** The "Regime" is determined strictly using past data, with zero knowledge of future volatility.

## Database Changes

- **New Table:** `global_stats` (Tracks `total_trials`)
- **Truncated:** All previous `runs`, `winners`, and `learning_state` have been purged to ensure the dataset represents only Robust V3.3 strategies.

## Usage

The engine automatically applies these protections. No configuration changes are required.

```bash
# Check global trial count
docker-compose exec postgres psql -U ralph -d ralph -c "SELECT * FROM global_stats;"
```
