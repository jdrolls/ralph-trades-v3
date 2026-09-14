#!/usr/bin/env python3
"""
V3.9 Performance Test Script

Tests the new Numba JIT + signal pre-filtering optimizations.
Compares new vs legacy backtester performance.

Usage:
    cd engine && .venv/bin/python3 scripts/test_v39_performance.py
"""

import sys
import os
import time
from pathlib import Path

# Add engine dir to path (same as main.py does)
script_dir = Path(__file__).parent
engine_dir = script_dir.parent
sys.path.insert(0, str(engine_dir))
os.chdir(engine_dir)

import numpy as np
import pandas as pd

from src.data.loader import DataLoader
from src.backtest.vectorized import VectorizedBacktester, VectorizedBacktesterLegacy
from src.strategies import STRATEGY_REGISTRY
from src.core.apex import ApexPhaseSimulator, evaluate_strategy_for_apex


def generate_test_signals(
    data: pd.DataFrame, signal_density: float = 0.02
) -> pd.DataFrame:
    """Generate random signals for testing."""
    n = len(data)
    np.random.seed(42)

    # Random signals with specified density
    entry_long = np.random.random(n) < signal_density
    entry_short = np.random.random(n) < signal_density

    # Don't have both at same time
    both = entry_long & entry_short
    entry_short[both] = False

    return pd.DataFrame(
        {
            "entry_long": entry_long,
            "entry_short": entry_short,
        },
        index=data.index,
    )


def test_backtest_performance():
    """Compare new vs legacy backtest performance."""
    print("\n" + "=" * 60)
    print("V3.9 BACKTEST PERFORMANCE TEST")
    print("=" * 60)

    # Load data
    print("\nLoading data...")
    loader = DataLoader()
    data = loader.get_data("NQ")
    print(f"  Loaded {len(data):,} bars")

    # Generate signals
    signals = generate_test_signals(data, signal_density=0.02)
    signal_count = signals["entry_long"].sum() + signals["entry_short"].sum()
    print(
        f"  Generated {signal_count:,} signals ({signal_count / len(data) * 100:.2f}% density)"
    )

    # Instrument config
    config = {
        "tick_size": 0.25,
        "point_value": 20.0,
        "fee": 4.0,
        "fee_basis": "round_trip",
        "fee_rate_kind": "all_in",
        "slippage_eta": 0.1,
    }

    # Test Legacy backtester
    print("\n--- Legacy Backtester (Python while loop) ---")
    legacy = VectorizedBacktesterLegacy(config)

    # Warmup
    _ = legacy.run(data.head(1000), signals.head(1000), 100, 50)

    # Timed run
    t0 = time.perf_counter()
    trades_legacy = legacy.run(data, signals, 100, 50)
    t_legacy = time.perf_counter() - t0
    print(f"  Time: {t_legacy:.3f}s")
    print(f"  Trades: {len(trades_legacy)}")
    print(f"  Throughput: {len(data) / t_legacy:,.0f} bars/sec")

    # Test New backtester
    print("\n--- New Backtester (Numba JIT + Signal Pre-filter) ---")
    new = VectorizedBacktester(config)

    # Warmup (includes Numba compilation)
    print("  Warmup (JIT compilation)...")
    t_compile_start = time.perf_counter()
    _ = new.run(data.head(10000), signals.head(10000), 100, 50)
    t_compile = time.perf_counter() - t_compile_start
    print(f"  JIT compile time: {t_compile:.3f}s")

    # Timed run
    t0 = time.perf_counter()
    trades_new = new.run(data, signals, 100, 50)
    t_new = time.perf_counter() - t0
    print(f"  Time: {t_new:.3f}s")
    print(f"  Trades: {len(trades_new)}")
    print(f"  Throughput: {len(data) / t_new:,.0f} bars/sec")

    # Timing breakdown
    timing = new._last_timing
    print(f"\n  Timing breakdown:")
    print(f"    Prep (volatility, session close): {timing['prep_ms']:.1f}ms")
    print(f"    Signal filter: {timing['filter_ms']:.1f}ms")
    print(f"    Numba core: {timing['numba_ms']:.1f}ms")
    print(f"    DataFrame build: {timing['df_ms']:.1f}ms")

    # Comparison
    print("\n--- COMPARISON ---")
    speedup = t_legacy / t_new if t_new > 0 else float("inf")
    print(f"  Speedup: {speedup:.1f}x")
    print(f"  Time saved: {t_legacy - t_new:.3f}s per backtest")

    # Validate results match
    print("\n--- VALIDATION ---")
    if len(trades_legacy) == len(trades_new):
        print(f"  Trade count: MATCH ({len(trades_new)})")

        # Compare profits
        if len(trades_new) > 0:
            profit_legacy = trades_legacy["Profit"].sum()
            profit_new = trades_new["Profit"].sum()
            diff = abs(profit_legacy - profit_new)
            if diff < 0.01:
                print(f"  Total profit: MATCH (${profit_new:.2f})")
            else:
                print(
                    f"  Total profit: MISMATCH (legacy=${profit_legacy:.2f}, new=${profit_new:.2f})"
                )
    else:
        print(
            f"  Trade count: MISMATCH (legacy={len(trades_legacy)}, new={len(trades_new)})"
        )

    return speedup, t_new, t_legacy


def test_apex_performance():
    """Test Apex simulator with batched evaluation."""
    print("\n" + "=" * 60)
    print("V3.9 APEX SIMULATOR PERFORMANCE TEST")
    print("=" * 60)

    # Load data and run a backtest to get trades
    print("\nPreparing test trades...")
    loader = DataLoader()
    data = loader.get_data("NQ")

    # Use a real strategy for more realistic trades
    strategy = STRATEGY_REGISTRY["trend"]
    params = {
        "fast_period": 21,
        "slow_period": 100,
        "tp_ticks": 200,
        "sl_ticks": 100,
    }

    config = {
        "tick_size": 0.25,
        "point_value": 20.0,
        "fee": 4.0,
        "fee_basis": "round_trip",
        "fee_rate_kind": "all_in",
        "slippage_eta": 0.1,
    }

    signals = strategy.generate_signals(data, params)
    backtester = VectorizedBacktester(config)
    trades = backtester.run(data, signals, params["tp_ticks"], params["sl_ticks"])

    print(f"  Generated {len(trades)} trades from trend strategy")

    if len(trades) < 10:
        print("  Not enough trades for Apex test, skipping...")
        return 0, 0

    # Test Apex evaluation
    print("\n--- Apex Phase Evaluation (V3.9 Batched) ---")

    # Warmup
    _ = evaluate_strategy_for_apex(trades.head(100), "NQ", 1.0)

    # Timed run
    t0 = time.perf_counter()
    result = evaluate_strategy_for_apex(trades, "NQ", 1.0)
    t_apex = time.perf_counter() - t0

    print(f"  Time: {t_apex:.3f}s")
    print(f"  Phase 1 PR90: {result['phase1']['pr90']:.1%}")
    print(f"  Phase 2 PR90: {result['phase2']['pr90']:.1%}")
    print(f"  Phase 3 PR365: {result['phase3']['pr365']:.1%}")
    print(f"  Best Phase: {result['best_phase']}")
    print(f"  Potential Score: {result['potential_score']:.1f}")

    return t_apex, len(trades)


def test_full_run_simulation():
    """Simulate a full discovery run to estimate total speedup."""
    print("\n" + "=" * 60)
    print("V3.9 FULL RUN SIMULATION")
    print("=" * 60)

    # Run multiple backtests to simulate discovery loop
    loader = DataLoader()
    data = loader.get_data("NQ")

    config = {
        "tick_size": 0.25,
        "point_value": 20.0,
        "fee": 4.0,
        "fee_basis": "round_trip",
        "fee_rate_kind": "all_in",
        "slippage_eta": 0.1,
    }

    # Test with different strategies
    strategies_to_test = ["trend", "orb", "mr"]

    print("\n--- Simulating 3 discovery runs ---")

    total_time = 0
    for strat_name in strategies_to_test:
        strategy = STRATEGY_REGISTRY[strat_name]

        # Use default params
        params = {
            k: v.get("default", v.get("min", 10))
            for k, v in strategy.parameter_schema.items()
        }
        if "tp_ticks" not in params:
            params["tp_ticks"] = 100
        if "sl_ticks" not in params:
            params["sl_ticks"] = 50

        t0 = time.perf_counter()

        # Signal generation
        signals = strategy.generate_signals(data, params)

        # Backtest
        backtester = VectorizedBacktester(config)
        trades = backtester.run(
            data, signals, params.get("tp_ticks", 100), params.get("sl_ticks", 50)
        )

        # Apex evaluation (if enough trades)
        if len(trades) >= 10:
            result = evaluate_strategy_for_apex(trades, "NQ", 1.0)

        t_run = time.perf_counter() - t0
        total_time += t_run

        print(f"  {strat_name}: {t_run:.2f}s ({len(trades)} trades)")

    avg_time = total_time / len(strategies_to_test)
    runs_per_min = 60 / avg_time

    print(f"\n--- ESTIMATED THROUGHPUT ---")
    print(f"  Avg run time: {avg_time:.2f}s")
    print(f"  Runs/minute: {runs_per_min:.1f}")
    print(f"  Runs/hour: {runs_per_min * 60:.0f}")

    # Compare to V3.8.2 baseline
    baseline_time = 80  # seconds per run in V3.8.2
    baseline_runs_per_min = 60 / baseline_time * 6  # 6 workers

    print(f"\n--- VS V3.8.2 BASELINE ---")
    print(
        f"  V3.8.2: ~{baseline_time}s/run, ~{baseline_runs_per_min:.1f} runs/min (6 workers)"
    )
    print(f"  V3.9: ~{avg_time:.1f}s/run, ~{runs_per_min * 6:.1f} runs/min (6 workers)")
    print(f"  Improvement: {baseline_time / avg_time:.1f}x faster")


if __name__ == "__main__":
    print("=" * 60)
    print("RALPH TRADES V3.9 PERFORMANCE TEST SUITE")
    print("=" * 60)

    # Run tests
    speedup, t_new, t_legacy = test_backtest_performance()
    t_apex, n_trades = test_apex_performance()
    test_full_run_simulation()

    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"  Backtest speedup: {speedup:.1f}x")
    print(f"  Backtest time: {t_new:.3f}s (was {t_legacy:.3f}s)")
    if t_apex > 0:
        print(f"  Apex time: {t_apex:.2f}s")
    print("\nV3.9 performance test complete!")
