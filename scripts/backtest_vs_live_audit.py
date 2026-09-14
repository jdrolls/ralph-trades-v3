#!/usr/bin/env python3
"""
Backtest vs Live Trade Audit — April 8, 2026

Pulls historical 1m bars from IBKR for April 8, runs backtests for all 39
live strategies, and compares against actual live_positions from the database.

Usage:
  cd ~/live/ralph-trades-v3/engine
  source .venv/bin/activate
  python ../scripts/backtest_vs_live_audit.py
"""

import sys
import os
import json
import asyncio
from datetime import datetime, timedelta, timezone, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.database.connection import SyncSessionLocal
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import ApexPhaseSimulator
from src.config import SLIPPAGE_TIERS

from ib_async import IB, ContFuture

TARGET_DATE = "2026-04-08"

TF_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "60m": 60}

# IBKR instrument mapping (from ibkr_feed.py)
INSTRUMENT_MAP = {
    "ES.v.0": ("ES", "CME"), "NQ.v.0": ("NQ", "CME"), "YM.v.0": ("YM", "CBOT"),
    "CL.v.0": ("CL", "NYMEX"), "NG.v.0": ("NG", "NYMEX"), "QM.v.0": ("QM", "NYMEX"),
    "ZN.v.0": ("ZN", "CBOT"), "ZB.v.0": ("ZB", "CBOT"), "ZT.v.0": ("ZT", "CBOT"),
    "UB.v.0": ("UB", "CBOT"), "6B": ("GBP", "CME"), "6C.v.0": ("CAD", "CME"),
    "MES.v.0": ("MES", "CME"), "MNQ.v.0": ("MNQ", "CME"), "MYM.v.0": ("MYM", "CBOT"),
}

RESAMPLE_AGG = {
    "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum",
}

TF_TO_OFFSET = {"5m": "5min", "10m": "10min", "15m": "15min", "30m": "30min", "60m": "60min"}


def get_instrument_config(symbol: str) -> dict:
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    from src.backtest.execution_profile import build_instrument_backtest_config
    return build_instrument_backtest_config(
        base,
        apex_cfg,
        slippage_eta=SLIPPAGE_TIERS.get("standard", 0.1),
        historical_replay=True,
    )


async def fetch_ibkr_bars(ib: IB, instrument_id: str) -> pd.DataFrame:
    """Fetch historical 1m bars from IBKR for April 8 with warmup."""
    mapping = INSTRUMENT_MAP.get(instrument_id)
    if not mapping:
        return pd.DataFrame()

    ibkr_symbol, exchange = mapping
    contract = ContFuture(ibkr_symbol, exchange)
    qualified = await ib.qualifyContractsAsync(contract)

    if not qualified:
        print(f"    Could not qualify {ibkr_symbol} on {exchange}")
        return pd.DataFrame()

    resolved = qualified[0]

    # Request enough days to cover April 8 with warmup
    # endDateTime="" means "now"; request 5 days to include April 8 + warmup
    bars = await ib.reqHistoricalDataAsync(
        resolved,
        endDateTime="",
        durationStr="5 D",
        barSizeSetting="1 min",
        whatToShow="TRADES",
        useRTH=False,
        keepUpToDate=False,
    )

    if not bars:
        return pd.DataFrame()

    # Convert to DataFrame
    data = []
    for bar in bars:
        data.append({
            "Open": bar.open,
            "High": bar.high,
            "Low": bar.low,
            "Close": bar.close,
            "Volume": bar.volume,
        })

    df = pd.DataFrame(data)
    # Set index from bar dates
    dates = []
    for bar in bars:
        ts = pd.Timestamp(bar.date)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC")
        else:
            ts = ts.tz_localize("UTC")
        dates.append(ts)
    df.index = pd.DatetimeIndex(dates)
    df.index.name = "timestamp"

    return df


def run_backtest_on_bars(df_all, strategy_type_id, instrument_id, params):
    """Run backtest using pre-fetched IBKR bars."""
    strategy = get_strategy(strategy_type_id)
    sym = instrument_id.split(".")[0]
    config = get_instrument_config(instrument_id)
    if config is None:
        return None, f"No instrument config for {sym}"

    params_copy = dict(params)
    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    # Session window for April 8: 09:30 ET (13:30 UTC) to 16:00 ET (20:00 UTC)
    session_start = pd.Timestamp(TARGET_DATE + " 13:30:00", tz="UTC")
    session_end = pd.Timestamp(TARGET_DATE + " 20:00:00", tz="UTC")

    # For backtesting, use the session day bars for trade simulation
    df_day = df_all[(df_all.index >= session_start) & (df_all.index <= session_end)]

    if df_day.empty or len(df_day) < 10:
        return None, f"Insufficient data for {sym} on {TARGET_DATE} ({len(df_day)} bars)"

    # Build data for signal generation (needs warmup)
    # Use all available data up to end of session for indicator warmup
    df_for_signals = df_all[df_all.index <= session_end]

    if is_mtf:
        # Multi-timeframe: build dict of DataFrames
        data_for_signals = {"1m": df_for_signals}
        for tf in strategy.required_timeframes:
            if tf == "1m":
                continue
            offset = TF_TO_OFFSET.get(tf)
            if offset:
                resampled = df_for_signals.resample(offset).agg(RESAMPLE_AGG).dropna()
                if not resampled.empty:
                    data_for_signals[tf] = resampled
    elif base_tf != "1m":
        # Single-TF with non-1m base: resample
        offset = TF_TO_OFFSET.get(base_tf)
        if offset:
            data_for_signals = df_for_signals.resample(offset).agg(RESAMPLE_AGG).dropna()
            if data_for_signals.empty or len(data_for_signals) < 50:
                return None, f"Insufficient resampled data for {base_tf}"
        else:
            data_for_signals = df_for_signals
    else:
        data_for_signals = df_for_signals

    # Generate signals
    try:
        signals = strategy.generate_signals(data_for_signals, params_copy)
    except Exception as e:
        return None, f"Signal generation failed: {e}"

    # Align signals to 1m index if needed (V5.1.4 fix)
    if len(signals) != len(df_for_signals) and not df_for_signals.empty:
        signals = signals.reindex(df_for_signals.index, fill_value=False)

    # Trim signals to just the session day
    signals_day = signals[(signals.index >= session_start) & (signals.index <= session_end)]

    # Run backtest on just the session day
    bt = VectorizedBacktester(config)
    tp = int(params_copy.get("tp_ticks", 40))
    sl = int(params_copy.get("sl_ticks", 20))

    try:
        trades_df = bt.run(df_day, signals_day, tp_ticks=tp, sl_ticks=sl)
    except Exception as e:
        return None, f"Backtest failed: {e}"

    return trades_df, None


def get_live_strategies():
    db = SyncSessionLocal()
    result = db.execute(text("""
        SELECT ls.id, w.strategy_type_id, w.instrument_id, w.parameters,
               sa.name as account, ls.contract_size
        FROM live_strategies ls
        JOIN winners w ON ls.winner_id = w.id
        JOIN sim_accounts sa ON ls.sim_account_id = sa.id
        WHERE ls.is_enabled = true
        ORDER BY ls.id
    """))
    strategies = []
    for row in result:
        strategies.append({
            "id": row[0], "strategy_type_id": row[1], "instrument_id": row[2],
            "parameters": row[3] if isinstance(row[3], dict) else json.loads(row[3]),
            "account": row[4], "contract_size": float(row[5]),
        })
    db.close()
    return strategies


def get_live_positions():
    db = SyncSessionLocal()
    result = db.execute(text(f"""
        SELECT lp.id, lp.live_strategy_id, lp.contract_symbol, lp.quantity,
               lp.avg_entry_price, lp.current_price, lp.realized_pnl,
               lp.opened_at, lp.closed_at
        FROM live_positions lp
        WHERE lp.opened_at >= '{TARGET_DATE}'
          AND lp.opened_at < '{TARGET_DATE}'::date + 1
        ORDER BY lp.opened_at
    """))
    positions = []
    for row in result:
        positions.append({
            "id": row[0], "live_strategy_id": row[1], "contract_symbol": row[2],
            "quantity": row[3], "avg_entry_price": float(row[4]) if row[4] else 0,
            "current_price": float(row[5]) if row[5] else 0,
            "realized_pnl": float(row[6]) if row[6] else 0,
            "opened_at": row[7], "closed_at": row[8],
        })
    db.close()
    return positions


def format_time(ts):
    if ts is None:
        return "N/A"
    if hasattr(ts, 'strftime'):
        et = ts - timedelta(hours=4)
        return et.strftime("%H:%M ET")
    return str(ts)


async def main():
    print("=" * 80)
    print(f"  BACKTEST vs LIVE TRADE AUDIT — {TARGET_DATE}")
    print("=" * 80)
    print()

    strategies = get_live_strategies()
    positions = get_live_positions()

    pos_by_strategy = {}
    for p in positions:
        pos_by_strategy.setdefault(p["live_strategy_id"], []).append(p)

    print(f"Live strategies: {len(strategies)}")
    print(f"Live positions on {TARGET_DATE}: {len(positions)}")
    print()

    # Get unique instruments needed
    instruments = set(s["instrument_id"] for s in strategies)
    print(f"Instruments needed: {sorted(instruments)}")
    print()

    # Connect to IBKR and fetch historical bars
    print("Connecting to IBKR...")
    ib = IB()
    await ib.connectAsync("127.0.0.1", 4001, clientId=99)
    print("Connected.")
    print()

    # Fetch bars for all instruments
    bars_cache = {}
    for inst in sorted(instruments):
        print(f"  Fetching {inst}...", end=" ", flush=True)
        df = await fetch_ibkr_bars(ib, inst)
        if not df.empty:
            # Check if we have April 8 data
            session_start = pd.Timestamp(TARGET_DATE + " 13:30:00", tz="UTC")
            session_end = pd.Timestamp(TARGET_DATE + " 20:00:00", tz="UTC")
            day_bars = df[(df.index >= session_start) & (df.index <= session_end)]
            print(f"{len(df)} total bars, {len(day_bars)} session bars on {TARGET_DATE}")
            bars_cache[inst] = df
        else:
            print(f"NO DATA")
        await asyncio.sleep(1)  # IBKR rate limiting

    ib.disconnect()
    print()

    # Run backtests
    results = []

    for strat in strategies:
        sid = strat["id"]
        stype = strat["strategy_type_id"]
        inst = strat["instrument_id"]
        sym = inst.split(".")[0]
        acct = strat["account"]
        params = dict(strat["parameters"])

        print(f"--- Strategy {sid}: {stype} {sym} ({acct}) ---")

        if inst not in bars_cache:
            print(f"  SKIP: No IBKR data for {inst}")
            results.append({
                "strategy_id": sid, "type": stype, "instrument": sym,
                "account": acct, "bt_trades": 0,
                "live_trades": len(pos_by_strategy.get(sid, [])),
                "status": "SKIP: No data", "bt_entries": [], "live_entries": [],
            })
            print()
            continue

        # Run backtest
        trades_df, error = run_backtest_on_bars(
            bars_cache[inst], stype, inst, params
        )

        if error:
            print(f"  BACKTEST ERROR: {error}")
            results.append({
                "strategy_id": sid, "type": stype, "instrument": sym,
                "account": acct, "bt_trades": 0,
                "live_trades": len(pos_by_strategy.get(sid, [])),
                "status": f"ERROR: {error}", "bt_entries": [], "live_entries": [],
            })
            print()
            continue

        bt_count = len(trades_df) if trades_df is not None and not trades_df.empty else 0
        live_positions_list = pos_by_strategy.get(sid, [])
        live_count = len(live_positions_list)

        # Format backtest trades
        bt_entries = []
        if trades_df is not None and not trades_df.empty:
            for _, t in trades_df.iterrows():
                entry_time = t.get("EntryTime", t.name) if "EntryTime" in trades_df.columns else t.name
                direction = t.get("Direction", "?")
                entry_price = t.get("EntryPrice", 0)
                exit_price = t.get("ExitPrice", 0)
                profit = t.get("Profit", 0)
                exit_reason = t.get("ExitReason", "?")
                bt_entries.append({
                    "time": entry_time, "direction": direction,
                    "entry_price": entry_price, "exit_price": exit_price,
                    "profit": profit, "exit_reason": exit_reason,
                })

        # Format live trades
        live_entries = []
        for p in live_positions_list:
            qty = p["quantity"]
            direction = "Long" if qty > 0 else "Short"
            live_entries.append({
                "time": p["opened_at"], "direction": direction,
                "entry_price": p["avg_entry_price"],
                "exit_price": p["current_price"],
                "pnl": p["realized_pnl"], "closed_at": p["closed_at"],
            })

        # Determine match status
        if bt_count == 0 and live_count == 0:
            status = "MATCH (no trades)"
        elif bt_count == live_count:
            directions_match = all(
                bt["direction"] == lv["direction"]
                for bt, lv in zip(bt_entries, live_entries)
            )
            if directions_match:
                status = f"MATCH ({bt_count} trades, directions match)"
            else:
                status = f"DIRECTION MISMATCH ({bt_count} bt / {live_count} live)"
        elif bt_count > live_count:
            status = f"MISSING LIVE ({bt_count} bt vs {live_count} live — missed {bt_count - live_count})"
        else:
            status = f"EXTRA LIVE ({bt_count} bt vs {live_count} live — {live_count - bt_count} extra)"

        results.append({
            "strategy_id": sid, "type": stype, "instrument": sym,
            "account": acct, "bt_trades": bt_count, "live_trades": live_count,
            "status": status, "bt_entries": bt_entries, "live_entries": live_entries,
        })

        print(f"  Backtest: {bt_count} trades | Live: {live_count} trades | {status}")

        if bt_entries:
            print(f"  BT trades:")
            for bt in bt_entries:
                et = format_time(bt["time"])
                print(f"    {bt['direction']:5s} @ {bt['entry_price']:.4f} → "
                      f"{bt['exit_price']:.4f}  P&L={bt['profit']:+.2f}  "
                      f"exit={bt['exit_reason']}  entry={et}")

        if live_entries:
            print(f"  Live trades:")
            for lv in live_entries:
                et = format_time(lv["time"])
                ct = format_time(lv["closed_at"])
                print(f"    {lv['direction']:5s} @ {lv['entry_price']:.4f} → "
                      f"{lv['exit_price']:.4f}  P&L={lv['pnl']:+.2f}  "
                      f"entry={et}  exit={ct}")

        print()

    # Summary
    print("=" * 80)
    print("  SUMMARY")
    print("=" * 80)

    matches = [r for r in results if r["status"].startswith("MATCH")]
    no_trades = [r for r in matches if "no trades" in r["status"]]
    matched_trades = [r for r in matches if "no trades" not in r["status"]]
    misses = [r for r in results if "MISSING" in r["status"]]
    extras = [r for r in results if "EXTRA" in r["status"]]
    dir_mismatch = [r for r in results if "DIRECTION" in r["status"]]
    errors = [r for r in results if r["status"].startswith("ERROR") or r["status"].startswith("SKIP")]

    print(f"\n  Matched (with trades):  {len(matched_trades)}")
    print(f"  Matched (no trades):    {len(no_trades)}")
    print(f"  Missing live trades:    {len(misses)}")
    print(f"  Extra live trades:      {len(extras)}")
    print(f"  Direction mismatch:     {len(dir_mismatch)}")
    print(f"  Errors/skipped:         {len(errors)}")

    if misses:
        print(f"\n  --- MISSED TRADES (backtest says trade, executor didn't) ---")
        for r in misses:
            print(f"  Strategy {r['strategy_id']} ({r['type']} {r['instrument']} {r['account']}): {r['status']}")
            for bt in r["bt_entries"]:
                et = format_time(bt["time"])
                matched = False
                for lv in r["live_entries"]:
                    if bt["direction"] == lv["direction"]:
                        matched = True
                        break
                marker = "✓" if matched else "✗ MISSED"
                print(f"    BT: {bt['direction']:5s} @ {bt['entry_price']:.4f}  entry={et}  {marker}")
            if r["live_entries"]:
                for lv in r["live_entries"]:
                    et = format_time(lv["time"])
                    print(f"    LIVE: {lv['direction']:5s} @ {lv['entry_price']:.4f}  entry={et}")

    if extras:
        print(f"\n  --- EXTRA TRADES (executor traded, backtest didn't) ---")
        for r in extras:
            print(f"  Strategy {r['strategy_id']} ({r['type']} {r['instrument']} {r['account']}): {r['status']}")
            for lv in r["live_entries"]:
                et = format_time(lv["time"])
                print(f"    LIVE: {lv['direction']:5s} @ {lv['entry_price']:.4f}  entry={et}")

    if dir_mismatch:
        print(f"\n  --- DIRECTION MISMATCHES ---")
        for r in dir_mismatch:
            print(f"  Strategy {r['strategy_id']} ({r['type']} {r['instrument']} {r['account']})")
            for bt, lv in zip(r["bt_entries"], r["live_entries"]):
                print(f"    BT: {bt['direction']:5s} @ {bt['entry_price']:.4f}  vs  "
                      f"LIVE: {lv['direction']:5s} @ {lv['entry_price']:.4f}")

    # Note about executor downtime
    print(f"\n  NOTE: Executor was DOWN ~09:51-15:26 ET on {TARGET_DATE}")
    print(f"  Backtest trades during this window were EXPECTED to be missed by the executor.")

    total_bt = sum(r["bt_trades"] for r in results)
    total_live = sum(r["live_trades"] for r in results)
    print(f"\n  Total backtest trades: {total_bt}")
    print(f"  Total live trades:     {total_live}")


if __name__ == "__main__":
    asyncio.run(main())
