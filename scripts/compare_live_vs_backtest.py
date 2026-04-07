"""
Compare live trades vs backtest for strategies #8, #9, #10.

Runs the same strategy + parameters through the backtester for the
live trading period, then compares trade count, direction, and P&L.

Usage: cd engine && python -m scripts.compare_live_vs_backtest
  (or: cd engine && python ../scripts/compare_live_vs_backtest.py)
"""

import sys
import os

# Add engine/src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from datetime import datetime, timezone
from src.data.loader import DataLoader
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import ApexPhaseSimulator

# Strategy definitions from the database
STRATEGIES = {
    8: {
        "name": "Trend Crossover",
        "strategy_id": "trend",
        "instrument_id": "YM.v.0",
        "symbol": "YM",
        "params": {
            "sl_ticks": 85,
            "tp_ticks": 338,
            "fast_period": 16,
            "slow_period": 42,
            "contract_size": 0.5,
            "base_timeframe": "15m",
        },
        "live_start": "2026-04-02",
        "live_end": "2026-04-06",
    },
    9: {
        "name": "Trend MTF",
        "strategy_id": "trend_mtf",
        "instrument_id": "YM.v.0",
        "symbol": "YM",
        "params": {
            "sl_ticks": 47,
            "tp_ticks": 42,
            "fast_period": 3,
            "slow_period": 50,
            "contract_size": 1.0,
            "base_timeframe": "1m",
            "htf_ema_period": 10,
        },
        "live_start": "2026-03-31",
        "live_end": "2026-04-06",
    },
    10: {
        "name": "Trend MTF",
        "strategy_id": "trend_mtf",
        "instrument_id": "NG.v.0",
        "symbol": "NG",
        "params": {
            "sl_ticks": 12,
            "tp_ticks": 51,
            "fast_period": 18,
            "slow_period": 12,
            "contract_size": 1.0,
            "base_timeframe": "5m",
            "htf_ema_period": 45,
        },
        "live_start": "2026-04-06",
        "live_end": "2026-04-06",
    },
}

# Live trade data (from DB query)
LIVE_TRADES = {
    8: [
        {"dir": "long", "qty": 5, "entry": 46813.4, "pnl": -158.5, "opened": "2026-04-02 14:45:09", "closed": "2026-04-02 14:46:57"},
        {"dir": "long", "qty": 5, "entry": 46738.8, "pnl": -227.0, "opened": "2026-04-02 14:47:07", "closed": "2026-04-02 14:50:20"},
        {"dir": "long", "qty": 5, "entry": 46651.8, "pnl": -197.0, "opened": "2026-04-02 14:50:29", "closed": "2026-04-02 16:08:56"},
    ],
    9: [
        {"dir": "long", "qty": 1, "entry": 46004.0, "pnl": -195.0, "opened": "2026-03-31 13:30:10"},
        {"dir": "long", "qty": 1, "entry": 45964.0, "pnl": -240.0, "opened": "2026-03-31 13:30:41"},
        {"dir": "short", "qty": 1, "entry": 45912.0, "pnl": 220.0, "opened": "2026-03-31 13:32:07"},
        {"dir": "long", "qty": 1, "entry": 45958.0, "pnl": -235.0, "opened": "2026-03-31 13:42:47"},
        {"dir": "short", "qty": 1, "entry": 45896.0, "pnl": -195.0, "opened": "2026-03-31 13:44:23"},
        {"dir": "long", "qty": 1, "entry": 45937.0, "pnl": 160.0, "opened": "2026-03-31 13:45:49"},
        {"dir": "long", "qty": 1, "entry": 46012.0, "pnl": -215.0, "opened": "2026-03-31 14:26:57"},
        {"dir": "short", "qty": 1, "entry": 45965.0, "pnl": 180.0, "opened": "2026-03-31 14:37:09"},
        {"dir": "long", "qty": 1, "entry": 45928.0, "pnl": 90.0, "opened": "2026-03-31 15:06:04"},
        {"dir": "short", "qty": 1, "entry": 45934.0, "pnl": 180.0, "opened": "2026-03-31 15:28:16"},
    ],
    10: [
        {"dir": "short", "qty": 2, "entry": 2.811, "pnl": -240.0, "opened": "2026-04-06 14:43:10"},
        {"dir": "long", "qty": 2, "entry": 2.825, "pnl": -240.0, "opened": "2026-04-06 15:34:10"},
        {"dir": "short", "qty": 2, "entry": 2.815, "pnl": -240.0, "opened": "2026-04-06 16:23:10"},
        {"dir": "short", "qty": 2, "entry": 2.827, "pnl": 480.0, "opened": "2026-04-06 17:35:30"},
    ],
}


def get_instrument_config(symbol: str) -> dict:
    """Get backtester config from ApexPhaseSimulator."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if apex_cfg:
        return {
            "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
            "point_value": apex_cfg["point_value"],
            "fee": apex_cfg["fee"],
            "slippage_eta": 0.1,
        }
    raise ValueError(f"No config for {symbol}")


def run_backtest_for_strategy(strat_id: int) -> pd.DataFrame:
    """Run the backtester with the exact same params as the live strategy."""
    cfg = STRATEGIES[strat_id]
    params = cfg["params"].copy()

    # Get strategy module
    strategy = get_strategy(cfg["strategy_id"])

    # Extract base_timeframe from params (same as main.py does)
    base_tf = params.pop("base_timeframe", "1m")
    params["base_timeframe"] = base_tf

    # Determine timeframes needed
    if hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1:
        strategy_tfs = strategy.required_timeframes
        higher_tfs = [tf for tf in strategy_tfs if tf != strategy_tfs[0]]
        timeframes = [base_tf] + higher_tfs
    else:
        timeframes = [base_tf]

    # Load data
    loader = DataLoader()
    symbol = cfg["symbol"]

    if len(timeframes) > 1 or base_tf != "1m":
        all_tfs = list(set(timeframes + ["1m"]))
        data = loader.get_multi_timeframe_data(symbol, all_tfs)
        df_1m = data.get("1m", pd.DataFrame())
    else:
        df_1m = loader.get_data(symbol)
        data = df_1m

    if df_1m.empty:
        print(f"  ERROR: No data for {symbol}")
        return pd.DataFrame()

    print(f"  Data loaded: {len(df_1m)} 1m bars, range {df_1m.index[0]} to {df_1m.index[-1]}")

    if isinstance(data, dict):
        for tf, tf_df in data.items():
            print(f"    {tf}: {len(tf_df)} bars")

    # Generate signals
    signals = strategy.generate_signals(data, params)
    n_long = signals["entry_long"].sum()
    n_short = signals["entry_short"].sum()
    print(f"  Signals: {n_long} long, {n_short} short ({n_long + n_short} total)")
    print(f"  Signal index length: {len(signals)}, 1m data length: {len(df_1m)}")

    if len(signals) != len(df_1m):
        print(f"  *** WARNING: Signal/data length MISMATCH! signals={len(signals)} vs 1m_data={len(df_1m)} ***")
        print(f"  *** This means signal indices are misaligned with price data ***")

    # Run backtester
    inst_config = get_instrument_config(symbol)
    bt = VectorizedBacktester(inst_config)
    tp = int(params.get("tp_ticks", 40))
    sl = int(params.get("sl_ticks", 20))

    trades = bt.run(df_1m, signals, tp_ticks=tp, sl_ticks=sl)

    if trades.empty:
        print(f"  No trades from backtest")
        return trades

    print(f"  Backtest: {len(trades)} total trades")

    # Filter to live period
    live_start = pd.Timestamp(cfg["live_start"], tz="UTC")
    live_end = pd.Timestamp(cfg["live_end"], tz="UTC") + pd.Timedelta(days=1)

    # Handle timezone
    if trades["EntryTime"].dt.tz is None:
        trades["EntryTime"] = trades["EntryTime"].dt.tz_localize("UTC")
    if trades["ExitTime"].dt.tz is None:
        trades["ExitTime"] = trades["ExitTime"].dt.tz_localize("UTC")

    period_trades = trades[
        (trades["EntryTime"] >= live_start) & (trades["EntryTime"] < live_end)
    ].copy()

    print(f"  Trades in live period ({cfg['live_start']} to {cfg['live_end']}): {len(period_trades)}")

    return period_trades


def analyze_strategy(strat_id: int):
    """Analyze a single strategy: backtest vs live comparison."""
    cfg = STRATEGIES[strat_id]
    print(f"\n{'='*80}")
    print(f"STRATEGY #{strat_id}: {cfg['name']} {cfg['instrument_id']}")
    print(f"Params: tp={cfg['params']['tp_ticks']}, sl={cfg['params']['sl_ticks']}, "
          f"fast={cfg['params']['fast_period']}, slow={cfg['params']['slow_period']}, "
          f"base_tf={cfg['params']['base_timeframe']}")
    print(f"Live period: {cfg['live_start']} to {cfg['live_end']}")
    print(f"{'='*80}")

    # Run backtest
    print("\n--- Backtest Results ---")
    bt_trades = run_backtest_for_strategy(strat_id)

    # Live trade summary
    live = LIVE_TRADES[strat_id]
    print(f"\n--- Live Trade Summary ---")
    print(f"  Live trades: {len(live)}")
    live_pnl = sum(t["pnl"] for t in live)
    live_wins = sum(1 for t in live if t["pnl"] > 0)
    print(f"  Live P&L: ${live_pnl:.2f}")
    print(f"  Live win rate: {live_wins}/{len(live)} ({100*live_wins/max(len(live),1):.1f}%)")

    if not bt_trades.empty:
        bt_pnl = bt_trades["Profit"].sum()
        bt_wins = (bt_trades["Profit"] > 0).sum()
        bt_total = len(bt_trades)
        print(f"\n--- Backtest for Same Period ---")
        print(f"  Backtest trades: {bt_total}")
        print(f"  Backtest P&L: ${bt_pnl:.2f}")
        print(f"  Backtest win rate: {bt_wins}/{bt_total} ({100*bt_wins/max(bt_total,1):.1f}%)")

        # Show individual backtest trades
        print(f"\n--- Backtest Trades (first 20) ---")
        for _, t in bt_trades.head(20).iterrows():
            direction = "LONG" if t["Direction"] == 1 else "SHORT"
            print(f"  {t['EntryTime']} | {direction:5s} | entry={t['EntryPrice']:.2f} | "
                  f"exit={t['ExitPrice']:.2f} | P&L=${t['Profit']:.2f} | {t['ExitReason']}")

    # Comparison
    print(f"\n--- Comparison ---")
    if not bt_trades.empty:
        print(f"  Trade count: Live={len(live)} vs Backtest={len(bt_trades)} "
              f"({'MATCH' if abs(len(live) - len(bt_trades)) <= 2 else 'DIVERGENT'})")
        print(f"  P&L: Live=${live_pnl:.2f} vs Backtest=${bt_pnl:.2f}")

        # Direction comparison
        live_longs = sum(1 for t in live if t["dir"] == "long")
        live_shorts = len(live) - live_longs
        bt_longs = (bt_trades["Direction"] == 1).sum()
        bt_shorts = (bt_trades["Direction"] == -1).sum()
        print(f"  Longs: Live={live_longs} vs Backtest={bt_longs}")
        print(f"  Shorts: Live={live_shorts} vs Backtest={bt_shorts}")
    else:
        print(f"  Backtest produced no trades for this period!")

    # Per-contract P&L analysis
    inst_config = get_instrument_config(cfg["symbol"])
    tp_dollars = cfg["params"]["tp_ticks"] * inst_config["tick_size"] * inst_config["point_value"]
    sl_dollars = cfg["params"]["sl_ticks"] * inst_config["tick_size"] * inst_config["point_value"]
    breakeven_wr = sl_dollars / (tp_dollars + sl_dollars)

    print(f"\n--- Risk/Reward Analysis ---")
    print(f"  TP per contract: ${tp_dollars:.2f}")
    print(f"  SL per contract: ${sl_dollars:.2f}")
    print(f"  R:R ratio: {tp_dollars/sl_dollars:.2f}")
    print(f"  Breakeven win rate: {100*breakeven_wr:.1f}%")


if __name__ == "__main__":
    for sid in [8, 9, 10]:
        try:
            analyze_strategy(sid)
        except Exception as e:
            print(f"\nERROR analyzing strategy #{sid}: {e}")
            import traceback
            traceback.print_exc()
