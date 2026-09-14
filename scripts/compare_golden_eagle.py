"""
Compare Golden Eagle backtest vs live trades for 2026-03-23.

Runs the exact backtest logic on yesterday's data and compares
to the actual live trades from the NinjaTrader CSV.
"""
import sys
sys.path.insert(0, "/Users/jdrolls/live/ralph-trades-v3/engine")

import pandas as pd
import numpy as np
from src.strategies.trend_mtf import TrendMTFStrategy
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.execution_profile import build_instrument_backtest_config
from src.core.apex import ApexPhaseSimulator

# Golden Eagle winner parameters
PARAMS = {
    "fast_period": 18,
    "slow_period": 16,
    "htf_ema_period": 10,
    "tp_ticks": 16,
    "sl_ticks": 39,
    "base_timeframe": "15m",
}

# This historical diagnostic keeps its original economics explicitly while
# sharing the versioned resolver. The corrected producer cutover is #1899.
ES_CONFIG = build_instrument_backtest_config(
    "ES",
    ApexPhaseSimulator.INSTRUMENT_CONFIG["ES"],
    slippage_eta=0.1,
    historical_replay=True,
)


def load_data():
    """Load ES data from parquet cache (same source as backtester)."""
    from src.data.loader import DataLoader
    loader = DataLoader()

    # Load multi-timeframe data like the backtest does
    data = loader.get_multi_timeframe_data("ES.v.0", ["1m", "15m"])
    return data


def run_backtest_comparison():
    """Run backtest on yesterday's date range and compare."""
    print("=" * 70)
    print("GOLDEN EAGLE: BACKTEST vs LIVE COMPARISON (2026-03-23)")
    print("=" * 70)

    # Load multi-timeframe data (same as backtester)
    print("\n[1] Loading data...")
    data = load_data()
    df_1m = data.get("1m", pd.DataFrame())
    df_15m = data.get("15m", pd.DataFrame())

    if df_1m.empty:
        print("ERROR: No 1m data found!")
        return

    print(f"  1m bars: {len(df_1m)} (range: {df_1m.index[0]} to {df_1m.index[-1]})")
    if not df_15m.empty:
        print(f"  15m bars: {len(df_15m)} (range: {df_15m.index[0]} to {df_15m.index[-1]})")

    # Use the last available trading date from the data
    all_dates = sorted(set(df_1m.index.strftime("%Y-%m-%d")))
    target_date = all_dates[-1]  # Most recent date with data
    print(f"  Using most recent date: {target_date} (local data doesn't have 2026-03-23)")
    mask_1m = df_1m.index.strftime("%Y-%m-%d") == target_date
    mask_15m = df_15m.index.strftime("%Y-%m-%d") == target_date if not df_15m.empty else pd.Series(dtype=bool)

    # Include some lookback for EMA warmup (need at least slow_period bars before)
    # Get the bars from midnight through end of day, plus 100 bars before for warmup
    day_start_idx = np.where(mask_1m)[0]
    if len(day_start_idx) == 0:
        print(f"ERROR: No data for {target_date}!")
        print(f"  Available dates: {sorted(set(df_1m.index.strftime('%Y-%m-%d')))[-5:]}")
        return

    warmup = 100
    start_idx = max(0, day_start_idx[0] - warmup)
    end_idx = day_start_idx[-1] + 1

    df_1m_slice = df_1m.iloc[start_idx:end_idx]
    print(f"\n  Using 1m slice: {len(df_1m_slice)} bars ({df_1m_slice.index[0]} to {df_1m_slice.index[-1]})")

    # For 15m, also include warmup
    if not df_15m.empty:
        day_15m_idx = np.where(mask_15m)[0]
        if len(day_15m_idx) > 0:
            start_15m = max(0, day_15m_idx[0] - 20)
            end_15m = day_15m_idx[-1] + 1
            df_15m_slice = df_15m.iloc[start_15m:end_15m]
        else:
            df_15m_slice = pd.DataFrame()
    else:
        df_15m_slice = pd.DataFrame()

    # ---- TEST A: Full backtest (multi-timeframe, as intended) ----
    print("\n" + "=" * 70)
    print("[2] BACKTEST A: With 15m HTF filter (as backtester runs)")
    print("=" * 70)

    strategy = TrendMTFStrategy()
    params_clean = {k: v for k, v in PARAMS.items() if k != "base_timeframe"}

    # Generate signals with multi-timeframe data (dict)
    mtf_data = {"1m": df_1m_slice, "15m": df_15m_slice}
    signals_mtf = strategy.generate_signals(mtf_data, params_clean)

    # Filter signals to just the target date
    signals_day = signals_mtf[signals_mtf.index.strftime("%Y-%m-%d") == target_date] if not signals_mtf.empty else signals_mtf
    n_long = signals_day["entry_long"].sum() if not signals_day.empty else 0
    n_short = signals_day["entry_short"].sum() if not signals_day.empty else 0
    print(f"  Signals on {target_date}: {n_long} long, {n_short} short")

    # Run backtest (uses full slice for proper warmup and trade resolution)
    bt = VectorizedBacktester(ES_CONFIG)
    trades_mtf = bt.run(df_1m_slice, signals_mtf, tp_ticks=PARAMS["tp_ticks"], sl_ticks=PARAMS["sl_ticks"])

    # Filter trades to target date
    if not trades_mtf.empty and "EntryTime" in trades_mtf.columns:
        trades_day_mtf = trades_mtf[trades_mtf["EntryTime"].dt.strftime("%Y-%m-%d") == target_date]
    else:
        trades_day_mtf = trades_mtf

    print(f"  Trades on {target_date}: {len(trades_day_mtf)}")
    if not trades_day_mtf.empty:
        for _, t in trades_day_mtf.iterrows():
            direction = "LONG" if t.get("Direction", 0) == 1 else "SHORT"
            print(f"    {direction}: Entry {t['EntryPrice']:.2f} @ {t['EntryTime']} → "
                  f"Exit {t['ExitPrice']:.2f} @ {t['ExitTime']} | "
                  f"P&L: ${t['Profit']:.2f} ({t.get('ExitReason', '?')})")
        total_pnl = trades_day_mtf["Profit"].sum()
        print(f"  TOTAL P&L (ES full contract): ${total_pnl:.2f}")
        print(f"  TOTAL P&L (MES × 5 equiv):   ${total_pnl * 5 / 50:.2f}")

    # ---- TEST B: Without 15m filter (as live executor actually ran) ----
    print("\n" + "=" * 70)
    print("[3] BACKTEST B: Without 15m filter (as live executor ACTUALLY ran)")
    print("=" * 70)

    # Pass single DataFrame (not dict) — this is what the executor does
    signals_1m_only = strategy.generate_signals(df_1m_slice, params_clean)

    signals_day_1m = signals_1m_only[signals_1m_only.index.strftime("%Y-%m-%d") == target_date] if not signals_1m_only.empty else signals_1m_only
    n_long_1m = signals_day_1m["entry_long"].sum() if not signals_day_1m.empty else 0
    n_short_1m = signals_day_1m["entry_short"].sum() if not signals_day_1m.empty else 0
    print(f"  Signals on {target_date}: {n_long_1m} long, {n_short_1m} short")
    print(f"  (vs {n_long} long, {n_short} short WITH 15m filter)")

    bt_1m = VectorizedBacktester(ES_CONFIG)
    trades_1m = bt_1m.run(df_1m_slice, signals_1m_only, tp_ticks=PARAMS["tp_ticks"], sl_ticks=PARAMS["sl_ticks"])

    if not trades_1m.empty and "EntryTime" in trades_1m.columns:
        trades_day_1m = trades_1m[trades_1m["EntryTime"].dt.strftime("%Y-%m-%d") == target_date]
    else:
        trades_day_1m = trades_1m

    print(f"  Trades on {target_date}: {len(trades_day_1m)}")
    if not trades_day_1m.empty:
        for _, t in trades_day_1m.iterrows():
            direction = "LONG" if t.get("Direction", 0) == 1 else "SHORT"
            print(f"    {direction}: Entry {t['EntryPrice']:.2f} @ {t['EntryTime']} → "
                  f"Exit {t['ExitPrice']:.2f} @ {t['ExitTime']} | "
                  f"P&L: ${t['Profit']:.2f} ({t.get('ExitReason', '?')})")
        total_pnl_1m = trades_day_1m["Profit"].sum()
        print(f"  TOTAL P&L (ES full contract): ${total_pnl_1m:.2f}")
        print(f"  TOTAL P&L (MES × 5 equiv):   ${total_pnl_1m * 5 / 50:.2f}")

    # ---- TEST C: With WRONG TP/SL (as live actually executed — points not ticks) ----
    print("\n" + "=" * 70)
    print("[4] BACKTEST C: Wrong TP/SL (16 pts / 39 pts — what live actually used)")
    print("=" * 70)

    # Simulate the bug: pass tp/sl as if they're points (divide by tick_size to get equivalent tick count)
    # The backtester does: tp_dist = tp_ticks * tick_size
    # To get tp_dist = 16.0 pts, we need tp_ticks = 16.0 / 0.25 = 64
    # To get sl_dist = 39.0 pts, we need sl_ticks = 39.0 / 0.25 = 156
    wrong_tp_ticks = int(PARAMS["tp_ticks"] / ES_CONFIG["tick_size"])  # 16/0.25 = 64
    wrong_sl_ticks = int(PARAMS["sl_ticks"] / ES_CONFIG["tick_size"])  # 39/0.25 = 156

    bt_wrong = VectorizedBacktester(ES_CONFIG)
    trades_wrong = bt_wrong.run(df_1m_slice, signals_1m_only, tp_ticks=wrong_tp_ticks, sl_ticks=wrong_sl_ticks)

    if not trades_wrong.empty and "EntryTime" in trades_wrong.columns:
        trades_day_wrong = trades_wrong[trades_wrong["EntryTime"].dt.strftime("%Y-%m-%d") == target_date]
    else:
        trades_day_wrong = trades_wrong

    print(f"  Trades on {target_date}: {len(trades_day_wrong)}")
    if not trades_day_wrong.empty:
        for _, t in trades_day_wrong.iterrows():
            direction = "LONG" if t.get("Direction", 0) == 1 else "SHORT"
            print(f"    {direction}: Entry {t['EntryPrice']:.2f} @ {t['EntryTime']} → "
                  f"Exit {t['ExitPrice']:.2f} @ {t['ExitTime']} | "
                  f"P&L: ${t['Profit']:.2f} ({t.get('ExitReason', '?')})")
        total_pnl_wrong = trades_day_wrong["Profit"].sum()
        print(f"  TOTAL P&L (ES full contract): ${total_pnl_wrong:.2f}")
        print(f"  TOTAL P&L (MES × 5 equiv):   ${total_pnl_wrong * 5 / 50:.2f}")

    # ---- SUMMARY ----
    print("\n" + "=" * 70)
    print("[5] LIVE TRADES (from NinjaTrader CSV)")
    print("=" * 70)
    print("  DEMO6688205 trades (source account):")
    print("    SHORT 5 @ 6668.75 → EXIT 6669.00  | P&L: -$6.25 (signal reversal)")
    print("    SHORT 5 @ 6667.50 → EXIT 6667.75  | P&L: -$6.25 (signal reversal)")
    print("    SHORT 5 @ 6669.25 → EXIT 6669.50  | P&L: -$6.25 (signal reversal)")
    print("    SHORT 5 @ 6672.00 → EXIT 6672.25  | P&L: -$6.25 (signal reversal)")
    print("    LONG  5 @ 6680.75 → EXIT 6696.75  | P&L: +$400  (TP at +16 pts)")
    print("    LONG  5 @ 6683.50 → EXIT 6699.50  | P&L: +$400  (TP at +16 pts)")
    print("    LONG  5 @ 6687.75 → EXIT 6648.50  | P&L: -$981.25 (SL at -39 pts)")
    print("    LONG  5 @ 6687.75 → EXIT 6648.50  | P&L: -$981.25 (SL at -39 pts)")
    print("  DEMO net: -$1,187.50")
    print("  Across ~10 copy accounts: ~-$12,562.50")

    print("\n" + "=" * 70)
    print("[6] KEY DIVERGENCES")
    print("=" * 70)
    print("""
  1. TP/SL UNITS (FIXED): Backtest uses ticks (4pt TP / 9.75pt SL),
     live was using points (16pt TP / 39pt SL). 4x wider targets.

  2. MISSING 15m FILTER (NOT FIXED): Executor passes single DataFrame
     to generate_signals(), not a dict with "1m"/"15m" keys.
     The HTF trend filter is NEVER applied in live trading.
     Strategy runs as pure 1m EMA crossover — no trend confirmation.

  3. POSITION STACKING (NOT FIXED): Backtest enters ONE position at a time.
     Executor has no flat-check — enters on every signal regardless
     of current position. max_positions=NULL in DB. Stacked to 10 contracts.

  4. ENTRY TIMING: Backtest enters at next bar open + slippage.
     Executor enters immediately via market order.

  5. SESSION CLOSE: Backtest force-exits at session close.
     Executor has no session configured (session_start=NULL).
""")


if __name__ == "__main__":
    run_backtest_comparison()
