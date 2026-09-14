#!/usr/bin/env python3
"""
Winner Revalidation Script

Re-backtests all active (non-archived) winners against the full historical data
to detect strategies that have gone stale. Staleness uses the canonical scoring
functions in engine/src/core/apex.py, never a local proxy.

Use after running IBKR backfill to catch winners that:
1. Had scores inflated by signal/data misalignment bugs (fixed in V5.1.4)
2. Were optimized on data ending Jan 29 and don't hold up on Feb-Apr 2026 data
3. Have regime-dependent parameters that no longer work in current volatility

Modes:
  --check    Score all winners, report stale ones (default, non-destructive)
  --archive  Archive winners whose canonical score is below its mode's threshold
  --live     Only check winners currently enabled for live trading

Thresholds:
  --threshold     Eval-mode score threshold (0-100; default 30)
  --pa-threshold  PA-mode dollar-EV threshold (required when PA winners are present)

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/revalidate_winners.py --check
    python ../scripts/revalidate_winners.py --check --live
    python ../scripts/revalidate_winners.py --archive --threshold 30
    python ../scripts/revalidate_winners.py --archive --threshold 30 --pa-threshold 500
"""
from __future__ import annotations

import sys
import os
import argparse
import json
import math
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
from src.core.apex import (
    ApexPhaseSimulator,
    evaluate_strategy_v5,
    score_for_eval,
    score_for_pa,
)


#: The only winner modes with a defined canonical score and threshold scale.
#: Anything else (including a NULL winner_mode — prod carries a few) has no
#: meaningful archive decision and is reported as an error instead of guessed at.
KNOWN_WINNER_MODES = ("eval", "pa")


def resolve_thresholds(
    modes: list[str], eval_threshold: float, pa_threshold: float | None,
) -> dict[str, float]:
    """Validate mode-specific thresholds before any winner is scored.

    Eval scores are 0-100 and PA scores are dollar-EV, so one --threshold cannot
    serve both; a PA-mode winner without --pa-threshold aborts the whole run
    rather than silently scoring dollars against a 0-100 bar.
    """
    if "pa" in modes and pa_threshold is None:
        raise ValueError(
            "PA-mode winners require --pa-threshold; refusing to apply the "
            "0-100 eval threshold to dollar-EV PA scores."
        )
    # argparse type=float happily accepts 'nan' and 'inf'. A NaN threshold makes
    # every `score >= threshold` comparison False, so --archive --threshold nan
    # would mark EVERY winner stale and archive the whole population. Reject it here,
    # before anything is scored.
    for name, value in (("--threshold", eval_threshold), ("--pa-threshold", pa_threshold)):
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number, got {value!r}.")
    thresholds = {"eval": eval_threshold}
    if pa_threshold is not None:
        thresholds["pa"] = pa_threshold
    return thresholds


def classify_winner(
    results: dict, mode: str | None, threshold: float | None,
) -> tuple[str, float | None]:
    """Classify only successfully-produced canonical scores.

    Returns ERROR — never STALE — whenever the archive decision would be
    untrustworthy, because STALE winners are archivable and ERROR ones are not:
      * canonical scoring failed or produced None;
      * the winner's mode is unknown/NULL, so neither score nor threshold scale
        is defined for it (guessing PA would judge it on a dollar bar);
      * no threshold exists for its mode.
    """
    if mode not in KNOWN_WINNER_MODES:
        return "ERROR", None
    if threshold is None:
        return "ERROR", None
    if results.get("winner_mode_score_source") != "canonical":
        return "ERROR", None
    new_score = results["eval_score"] if mode == "eval" else results["pa_score"]
    # NaN fails EVERY comparison, so `NaN >= threshold` is False and a non-finite
    # score would read as STALE — i.e. archivable. Treat it like a failed score.
    if new_score is None or not math.isfinite(new_score):
        return "ERROR", None
    return ("OK" if new_score >= threshold else "STALE"), new_score


def get_instrument_config(symbol: str) -> dict:
    """Get backtester config from ApexPhaseSimulator."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    from src.config import SLIPPAGE_TIERS
    from src.backtest.execution_profile import build_instrument_backtest_config
    return build_instrument_backtest_config(
        base,
        apex_cfg,
        slippage_eta=SLIPPAGE_TIERS.get("standard", 0.1),
        historical_replay=False,
        fill_profile="baseline",
    )


def run_full_backtest(
    strategy_type_id: str, instrument_id: str, params: dict, *, winner_mode: str = "eval",
) -> dict:
    """Run a full backtest for a winner and return canonical mode scores."""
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
            "eval_score": 0.0,
            "pa_score": 0.0,
            "winner_mode_score": 0.0,
            "winner_mode_score_source": "canonical",
        }

    # Compute results
    total_trades = len(trades_df)
    wins = int((trades_df["Profit"] > 0).sum())
    losses = int((trades_df["Profit"] < 0).sum())
    net_profit = float(trades_df["Profit"].sum())
    win_rate = wins / total_trades if total_trades > 0 else 0

    # Apex phase simulation metrics (simplified)
    avg_trade = net_profit / total_trades if total_trades > 0 else 0

    results = {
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
    try:
        v5 = evaluate_strategy_v5(
            trades_df,
            symbol,
            expected_equity_path_contract=bt.equity_path_contract,
        )
        eval_score = score_for_eval(v5["eval"], v5["market_edge"])
        pa_score = score_for_pa(v5["pa"])
        results.update({
            "eval_score": eval_score,
            "pa_score": pa_score,
            "winner_mode_score": eval_score if winner_mode == "eval" else pa_score,
            "winner_mode_score_source": "canonical",
        })
    except Exception as e:
        results.update({
            "eval_score": None,
            "pa_score": None,
            "winner_mode_score": None,
            "winner_mode_score_source": "canonical-failed",
            "canonical_error": str(e)[:300],
        })
    return results


def main():
    parser = argparse.ArgumentParser(description="Revalidate winners against updated data")
    parser.add_argument("--check", action="store_true", default=True, help="Check mode (report only)")
    parser.add_argument("--archive", action="store_true", help="Archive stale winners")
    parser.add_argument("--live", action="store_true", help="Only check live-enabled winners")
    parser.add_argument(
        "--threshold", type=float, default=30.0,
        help="Minimum canonical eval score (0-100; default: 30)",
    )
    parser.add_argument(
        "--pa-threshold", type=float, default=None,
        help="Minimum canonical PA dollar-EV score (required for PA-mode winners)",
    )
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

        modes = [winner.get("winner_mode", "eval") for winner in winners]
        try:
            thresholds = resolve_thresholds(modes, args.threshold, args.pa_threshold)
        except ValueError as e:
            print(f"\nERROR: {e}")
            sys.exit(1)

        total = len(winners)
        print(f"\nChecking {total} {'live' if args.live else 'active'} winners")
        print(f"Eval score threshold: {args.threshold}")
        if any(mode != "eval" for mode in modes):
            print(f"PA score threshold: {args.pa_threshold}")

        # Results tracking
        passed = 0
        stale = 0
        errors = 0
        improved = 0
        stale_list = []
        canonical_scoring_failed = False
        canonical_scoring_failure_count = 0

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
                winner_mode=mode,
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

            # .get() rather than [] — an unknown/NULL mode has no threshold, and
            # classify_winner turns that into ERROR instead of a KeyError crash.
            threshold = thresholds.get("eval" if mode == "eval" else "pa")
            status, new_score = classify_winner(results, mode, threshold)
            score_source = results.get("winner_mode_score_source", "unknown")
            if status == "ERROR":
                canonical_scoring_failed = True
                canonical_scoring_failure_count += 1
                if mode not in KNOWN_WINNER_MODES:
                    reason = (f"unknown winner_mode {mode!r} — no canonical score or "
                              f"threshold scale is defined for it")
                elif threshold is None:
                    reason = f"no threshold configured for mode {mode!r}"
                else:
                    reason = results.get("canonical_error", "missing canonical score")
                print(f"  ERROR: not classifiable: {reason}")
                errors += 1
                continue

            score_change = new_score - old_score if mode == "eval" else None

            print(f"  Trades: {trades}, Win Rate: {win_rate*100:.0f}%, Net P&L: ${net_pnl:.0f}")
            print(f"  Data: {data_days}d ending {data_end}")
            if score_change is None:
                print(f"  Score [{score_source}/{mode}]: {new_score:.1f} [{status}]")
            else:
                print(f"  Score [{score_source}/{mode}]: {old_score:.1f} -> {new_score:.1f} "
                      f"({score_change:+.1f}) [{status}]")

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
                    "score_source": score_source,
                    "live_strategy_id": winner.get("live_strategy_id"),
                })
            else:
                passed += 1
                if score_change is not None and score_change > 5:
                    improved += 1

        # Summary
        print(f"\n{'=' * 80}")
        print(f"REVALIDATION SUMMARY")
        print(f"{'=' * 80}")
        print(f"  Total checked: {total}")
        print(f"  Passed (mode score >= its threshold): {passed}")
        print(f"  Stale (mode score < its threshold): {stale}")
        print(f"  Improved (score +5): {improved}")
        print(f"  Errors: {errors}")

        if args.archive and canonical_scoring_failed:
            print("\nERROR: refusing --archive because canonical scoring failed for "
                  f"{canonical_scoring_failure_count} winner(s).")

        if stale_list:
            print(f"\n{'─' * 60}")
            print(f"STALE WINNERS:")
            for s in stale_list:
                live_tag = " [LIVE]" if s.get("live_strategy_id") else ""
                print(f"  {str(s['id'])[:8]} {s['strategy']} {s['instrument']}: "
                      f"score {s['old_score']:.1f} -> {s['new_score']:.1f}, "
                      f"{s['trades']} trades, ${s['net_pnl']:.0f}{live_tag}")

            if args.archive and not canonical_scoring_failed:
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
                "pa_threshold": args.pa_threshold,
                "timestamp": datetime.now().isoformat(),
            }, f, indent=2, default=str)
        print(f"\nResults saved to: {output_file}")

    # Exit non-zero when --archive fail-closed, so automation can tell a refusal
    # apart from a run that archived everything it was asked to. Deliberately after
    # the JSON report is written — the artifact still lands for diagnosis.
    if args.archive and canonical_scoring_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
