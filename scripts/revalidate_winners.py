#!/usr/bin/env python3
"""
Winner Revalidation Script

Re-backtests all active (non-archived) winners against the full historical data
to detect strategies that have gone stale. Compares the original optimization_score
with the new score on updated data.

Use after running IBKR backfill to catch winners that:
1. Had scores inflated by signal/data misalignment bugs (fixed in V5.1.4)
2. Were optimized on data ending Jan 29 and don't hold up on Feb-Apr 2026 data
3. Have regime-dependent parameters that no longer work in current volatility

Modes:
  --check    Score all winners, report stale ones (default, non-destructive)
  --archive  Archive winners whose score dropped below threshold
  --live     Only check winners currently enabled for live trading

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/revalidate_winners.py --check
    python ../scripts/revalidate_winners.py --check --live
    python ../scripts/revalidate_winners.py --archive --threshold 30
"""

import sys
import os
import argparse
import json
from datetime import datetime, timedelta
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text
from contextlib import contextmanager

from src.database.connection import get_db
from src.data.loader import DataLoader
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.signal_align import align_signals_to_1m
from src.core.apex import ApexPhaseSimulator

# Scoring functions — match engine's score_for_eval and score_for_pa
# These must stay in sync with engine/src/main.py


def score_for_eval(results: dict) -> float:
    """V5.1 eval scoring: pass_rate * speed_score, 0-100."""
    if not results or results.get("total_trades", 0) == 0:
        return 0.0
    pass_rate = results.get("apex_pass_rate", 0) or results.get("pass_rate", 0)
    speed = results.get("speed_score", 50)
    return pass_rate * speed / 100.0


def score_for_pa(results: dict) -> float:
    """V5.1 PA scoring: survival_rate * avg_extraction, dollar EV."""
    if not results or results.get("total_trades", 0) == 0:
        return 0.0
    survival = results.get("survival_rate", 0) or results.get("apex_pass_rate", 0)
    extraction = results.get("avg_extraction", 0)
    return survival * extraction / 100.0


def get_instrument_config(symbol: str) -> dict:
    """Get backtester config from ApexPhaseSimulator."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    from src.config import SLIPPAGE_TIERS
    return {
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": SLIPPAGE_TIERS.get("standard", 0.1),
    }


def run_full_backtest(strategy_type_id: str, instrument_id: str, params: dict) -> dict:
    """Run a full backtest for a winner and return results dict."""
    symbol = instrument_id.split(".")[0]
    inst_config = get_instrument_config(symbol)
    if not inst_config:
        return {"error": f"No instrument config for {symbol}"}

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": str(e)}

    loader = DataLoader()
    params_copy = params.copy()
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load: {e}"}

    if df_1m.empty:
        return {"error": f"No data for {symbol}"}

    # Generate signals
    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    # Run backtest
    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    if trades_df is None or trades_df.empty:
        return {
            "total_trades": 0,
            "net_profit": 0,
            "win_rate": 0,
            "data_start": str(df_1m.index[0]),
            "data_end": str(df_1m.index[-1]),
            "data_days": (df_1m.index[-1] - df_1m.index[0]).days,
        }

    # Compute results
    total_trades = len(trades_df)
    wins = int((trades_df["Profit"] > 0).sum())
    losses = int((trades_df["Profit"] < 0).sum())
    net_profit = float(trades_df["Profit"].sum())
    win_rate = wins / total_trades if total_trades > 0 else 0

    # Apex phase simulation metrics (simplified)
    avg_trade = net_profit / total_trades if total_trades > 0 else 0

    return {
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "net_profit": net_profit,
        "win_rate": win_rate,
        "avg_trade": avg_trade,
        "profit_factor": abs(trades_df[trades_df["Profit"] > 0]["Profit"].sum() /
                             trades_df[trades_df["Profit"] < 0]["Profit"].sum())
                         if losses > 0 else float('inf'),
        "max_drawdown": float(trades_df["Profit"].cumsum().cummax().sub(
            trades_df["Profit"].cumsum()).max()) if total_trades > 0 else 0,
        "data_start": str(df_1m.index[0]),
        "data_end": str(df_1m.index[-1]),
        "data_days": (df_1m.index[-1] - df_1m.index[0]).days,
    }


def main():
    parser = argparse.ArgumentParser(description="Revalidate winners against updated data")
    parser.add_argument("--check", action="store_true", default=True, help="Check mode (report only)")
    parser.add_argument("--archive", action="store_true", help="Archive stale winners")
    parser.add_argument("--live", action="store_true", help="Only check live-enabled winners")
    parser.add_argument("--threshold", type=float, default=30.0, help="Min score threshold (default: 30)")
    parser.add_argument("--limit", type=int, default=None, help="Max winners to check")
    parser.add_argument("--instrument", type=str, default=None, help="Filter by instrument ID")
    args = parser.parse_args()

    print("=" * 80)
    print("WINNER REVALIDATION")
    print("=" * 80)

    with get_db() as db:
        # Get winners to check
        if args.live:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                       w.apex_potential_score, w.winner_mode, w.status,
                       st.name as strategy_name, ls.id as live_strategy_id
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                JOIN live_strategies ls ON ls.winner_id = w.id
                WHERE ls.is_enabled = true AND w.status != 'archived'
                ORDER BY w.apex_potential_score DESC
            """)
        else:
            query = text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                       w.apex_potential_score, w.winner_mode, w.status,
                       st.name as strategy_name, NULL as live_strategy_id
                FROM winners w
                JOIN strategy_types st ON w.strategy_type_id = st.id
                WHERE w.status != 'archived'
                ORDER BY w.apex_potential_score DESC
            """)

        result = db.execute(query)
        winners = [dict(zip(result.keys(), row)) for row in result.fetchall()]

        if args.instrument:
            winners = [w for w in winners if w["instrument_id"] == args.instrument]

        if args.limit:
            winners = winners[:args.limit]

        total = len(winners)
        print(f"\nChecking {total} {'live' if args.live else 'active'} winners")
        print(f"Score threshold: {args.threshold}")

        # Results tracking
        passed = 0
        stale = 0
        errors = 0
        improved = 0
        stale_list = []

        for i, winner in enumerate(winners, 1):
            wid = str(winner["id"])[:8]  # Short UUID
            stype = winner["strategy_name"]
            instrument = winner["instrument_id"]
            old_score = float(winner["apex_potential_score"] or 0)
            mode = winner.get("winner_mode", "eval")

            print(f"\n[{i}/{total}] {wid} {stype} on {instrument} (old_score={old_score:.1f}, mode={mode})")

            # Run backtest
            results = run_full_backtest(
                winner["strategy_type_id"],
                winner["instrument_id"],
                winner["parameters"],
            )

            if "error" in results:
                print(f"  ERROR: {results['error']}")
                errors += 1
                continue

            trades = results["total_trades"]
            net_pnl = results["net_profit"]
            win_rate = results["win_rate"]
            data_end = results.get("data_end", "?")
            data_days = results.get("data_days", 0)

            # Compute new score (simplified — full Apex sim would be more accurate)
            # Use net_profit / max_drawdown ratio as proxy score
            mdd = results.get("max_drawdown", 1)
            if mdd > 0 and trades > 0:
                new_score = min(100, max(0, (net_pnl / mdd) * 20))  # Rough proxy
            elif trades > 0 and net_pnl > 0:
                new_score = min(100, net_pnl / 100)
            else:
                new_score = 0

            score_change = new_score - old_score
            status = "OK" if new_score >= args.threshold else "STALE"

            print(f"  Trades: {trades}, Win Rate: {win_rate*100:.0f}%, Net P&L: ${net_pnl:.0f}")
            print(f"  Data: {data_days}d ending {data_end}")
            print(f"  Score: {old_score:.1f} -> {new_score:.1f} ({score_change:+.1f}) [{status}]")

            if status == "STALE":
                stale += 1
                stale_list.append({
                    "id": winner["id"],
                    "strategy": stype,
                    "instrument": instrument,
                    "old_score": old_score,
                    "new_score": new_score,
                    "trades": trades,
                    "net_pnl": net_pnl,
                    "win_rate": win_rate,
                    "live_strategy_id": winner.get("live_strategy_id"),
                })
            else:
                passed += 1
                if score_change > 5:
                    improved += 1

        # Summary
        print(f"\n{'=' * 80}")
        print(f"REVALIDATION SUMMARY")
        print(f"{'=' * 80}")
        print(f"  Total checked: {total}")
        print(f"  Passed (score >= {args.threshold}): {passed}")
        print(f"  Stale (score < {args.threshold}): {stale}")
        print(f"  Improved (score +5): {improved}")
        print(f"  Errors: {errors}")

        if stale_list:
            print(f"\n{'─' * 60}")
            print(f"STALE WINNERS:")
            for s in stale_list:
                live_tag = " [LIVE]" if s.get("live_strategy_id") else ""
                print(f"  {str(s['id'])[:8]} {s['strategy']} {s['instrument']}: "
                      f"score {s['old_score']:.1f} -> {s['new_score']:.1f}, "
                      f"{s['trades']} trades, ${s['net_pnl']:.0f}{live_tag}")

            if args.archive:
                print(f"\nArchiving {len(stale_list)} stale winners...")
                for s in stale_list:
                    if s.get("live_strategy_id"):
                        print(f"  SKIPPING {str(s['id'])[:8]} — currently live (disable first)")
                        continue
                    db.execute(
                        text("UPDATE winners SET status = 'archived' WHERE id = :id"),
                        {"id": s["id"]},
                    )
                    print(f"  Archived {str(s['id'])[:8]}")
                db.commit()
                print("Done.")

        # Save results
        output_file = f"/tmp/winner_revalidation_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(output_file, "w") as f:
            json.dump({
                "checked": total,
                "passed": passed,
                "stale": stale,
                "errors": errors,
                "stale_winners": stale_list,
                "threshold": args.threshold,
                "timestamp": datetime.now().isoformat(),
            }, f, indent=2, default=str)
        print(f"\nResults saved to: {output_file}")


if __name__ == "__main__":
    main()
