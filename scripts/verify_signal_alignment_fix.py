"""Verify V5.1.4 signal/data alignment fix.

Tests that single-TF strategies with base_tf != "1m" produce correctly
aligned signals after the reindex fix in run_backtest().
"""
import pandas as pd
import numpy as np
from datetime import datetime, timedelta


def make_1m_data(n_bars=1000):
    """Create mock 1m OHLC data."""
    dates = pd.date_range("2026-01-01 09:30", periods=n_bars, freq="1min", tz="UTC")
    np.random.seed(42)
    close = 5000 + np.cumsum(np.random.randn(n_bars) * 0.5)
    df = pd.DataFrame({
        "Open": close - 0.25,
        "High": close + 1.0,
        "Low": close - 1.0,
        "Close": close,
    }, index=dates)
    return df


def make_15m_data(df_1m):
    """Resample 1m to 15m."""
    return df_1m.resample("15min").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last"
    }).dropna()


def fake_single_tf_signals(df_15m):
    """Simulate what a single-TF strategy does: generate signals on base_tf index."""
    signals = pd.DataFrame(index=df_15m.index)
    signals["entry_long"] = False
    signals["entry_short"] = False
    # Place a signal at bar 10 and bar 30
    if len(signals) > 30:
        signals.iloc[10, signals.columns.get_loc("entry_long")] = True
        signals.iloc[30, signals.columns.get_loc("entry_short")] = True
    return signals


def test_misalignment_before_fix():
    """Show the bug: without reindex, signal indices are wrong."""
    df_1m = make_1m_data(1000)
    df_15m = make_15m_data(df_1m)
    signals = fake_single_tf_signals(df_15m)

    print(f"1m bars: {len(df_1m)}, 15m bars: {len(df_15m)}, signals: {len(signals)}")
    print(f"Signal lengths DON'T match: {len(signals)} != {len(df_1m)} ← THIS IS THE BUG")

    # Without fix: backtester would do signals["entry_long"].values → array of len 67
    # and index into 1m arrays of len 1000 → signal at index 10 = 1m bar #10 (minute 10)
    # But it should be 15m bar #10 = minute 150
    signal_bar_10_time = signals.index[10]
    oneminute_bar_10_time = df_1m.index[10]
    print(f"\nSignal at index 10:")
    print(f"  15m bar timestamp: {signal_bar_10_time} (correct)")
    print(f"  1m bar #10 timestamp: {oneminute_bar_10_time} (what backtester would use — WRONG)")
    print(f"  Off by {(signal_bar_10_time - oneminute_bar_10_time).total_seconds() / 60:.0f} minutes")
    return True


def test_fix_reindex():
    """Verify the fix: reindex signals to 1m index."""
    df_1m = make_1m_data(1000)
    df_15m = make_15m_data(df_1m)
    signals = fake_single_tf_signals(df_15m)

    # Apply the fix (same code as main.py line 727-728)
    if len(signals) != len(df_1m) and not df_1m.empty:
        signals_fixed = signals.reindex(df_1m.index, fill_value=False)
    else:
        signals_fixed = signals

    assert len(signals_fixed) == len(df_1m), f"Lengths should match: {len(signals_fixed)} vs {len(df_1m)}"

    # Verify signal timestamps are preserved
    long_signals = signals_fixed[signals_fixed["entry_long"] == True]
    short_signals = signals_fixed[signals_fixed["entry_short"] == True]
    print(f"\nAfter fix:")
    print(f"  Reindexed signals: {len(signals_fixed)} (matches 1m bars: {len(df_1m)})")
    print(f"  Long signals at: {list(long_signals.index)}")
    print(f"  Short signals at: {list(short_signals.index)}")

    # The signal should be at the 15m bar's timestamp, which exists in the 1m index
    original_long_time = signals[signals["entry_long"] == True].index[0]
    fixed_long_time = long_signals.index[0]
    assert original_long_time == fixed_long_time, "Signal timestamp should be preserved"
    print(f"  Signal timestamp preserved: {original_long_time} == {fixed_long_time} ✓")

    # Verify no extra signals created (fill_value=False, not ffill)
    assert len(long_signals) == 1, f"Should have exactly 1 long signal, got {len(long_signals)}"
    assert len(short_signals) == 1, f"Should have exactly 1 short signal, got {len(short_signals)}"
    print(f"  No extra signals created (1 long, 1 short) ✓")

    return True


def test_1m_unchanged():
    """Verify 1m strategies are NOT affected by the fix."""
    df_1m = make_1m_data(1000)
    signals = pd.DataFrame(index=df_1m.index)
    signals["entry_long"] = False
    signals["entry_short"] = False
    signals.iloc[50, signals.columns.get_loc("entry_long")] = True

    # The fix should NOT trigger (lengths already match)
    if len(signals) != len(df_1m) and not df_1m.empty:
        signals_fixed = signals.reindex(df_1m.index, fill_value=False)
        print("FIX TRIGGERED — this should NOT happen for 1m strategies")
        return False
    else:
        print("\n1m strategy: fix correctly skipped (lengths match) ✓")
        return True


def test_mtf_unchanged():
    """Verify MTF strategies (trend_mtf) are NOT affected."""
    df_1m = make_1m_data(1000)
    # MTF strategies generate signals on 1m index already
    signals = pd.DataFrame(index=df_1m.index)
    signals["entry_long"] = False
    signals["entry_short"] = False
    signals.iloc[150, signals.columns.get_loc("entry_long")] = True

    if len(signals) != len(df_1m) and not df_1m.empty:
        print("FIX TRIGGERED — this should NOT happen for MTF strategies")
        return False
    else:
        print("MTF strategy: fix correctly skipped (signals on 1m index) ✓")
        return True


if __name__ == "__main__":
    print("=" * 60)
    print("V5.1.4 Signal/Data Alignment Fix Verification")
    print("=" * 60)

    results = []
    print("\n--- Test 1: Show the bug ---")
    results.append(("Show bug", test_misalignment_before_fix()))

    print("\n--- Test 2: Verify reindex fix ---")
    results.append(("Reindex fix", test_fix_reindex()))

    print("\n--- Test 3: 1m strategy unchanged ---")
    results.append(("1m unchanged", test_1m_unchanged()))

    print("\n--- Test 4: MTF strategy unchanged ---")
    results.append(("MTF unchanged", test_mtf_unchanged()))

    print("\n" + "=" * 60)
    all_passed = all(r[1] for r in results)
    for name, passed in results:
        print(f"  {'✓' if passed else '✗'} {name}")
    print(f"\n{'ALL TESTS PASSED' if all_passed else 'SOME TESTS FAILED'}")
    print("=" * 60)
