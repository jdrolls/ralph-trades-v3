#!/usr/bin/env python3
"""
PA Survival Analysis — Month-by-Month Regime Validation

Takes Ralph's top PA-mode winners and runs them through the Apex PA simulator
for specific date ranges (Jan, Feb, Mar 2026 by default). Shows whether
backtested survival rates hold up in recent market conditions or if there's
regime degradation.

Uses the same _run_pa_simulation() pipeline as the engine — same Numba-JIT
PA simulator, same account config, same consistency/payout rules. The only
difference is constraining start dates to a specific calendar month.

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/pa_survival_analysis.py
    python ../scripts/pa_survival_analysis.py --top 50 --months "2026-01,2026-02,2026-03"
    python ../scripts/pa_survival_analysis.py --min-survival 0.80
    python ../scripts/pa_survival_analysis.py --account-size 50000
"""

import sys
import os
import argparse
import json
from datetime import datetime, timedelta, date
from calendar import monthrange
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.database.connection import get_db
from src.data.loader import DataLoader
from src.strategies import get_strategy
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import (
    ApexPhaseSimulator,
    ApexAccountConfig,
    APEX_V4_ACCOUNTS,
    run_pa_sim_batch,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def get_instrument_config(symbol: str) -> Optional[dict]:
    """Get backtester config from ApexPhaseSimulator.INSTRUMENT_CONFIG."""
    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    try:
        from src.config import SLIPPAGE_TIERS
        eta = SLIPPAGE_TIERS.get("standard", 0.1)
    except Exception:
        eta = 0.1
    return {
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": eta,
    }


def parse_month(month_str: str) -> Tuple[date, date]:
    """Parse 'YYYY-MM' into (first_day, last_day) of that month."""
    year, month = int(month_str.split("-")[0]), int(month_str.split("-")[1])
    first_day = date(year, month, 1)
    last_day = date(year, month, monthrange(year, month)[1])
    return first_day, last_day


def run_pa_for_window(
    trades_df: pd.DataFrame,
    instrument: str,
    account_config: ApexAccountConfig,
    strategy_contracts: float,
    window_start: date,
    window_end: date,
) -> dict:
    """
    Run PA simulation using only start dates within [window_start, window_end].

    This is the core of the month-by-month analysis. We use the full trades_df
    (so the sim can play trades forward from the start date), but constrain
    which dates are eligible as starting points to the specified window.

    Returns same dict structure as _run_pa_simulation().
    """
    empty_result = {
        "survival_rate": 0.0,
        "avg_payout_cycles": 0.0,
        "avg_total_extracted": 0.0,
        "consistency_violation_rate": 0.0,
        "pa_score": 0.0,
        "n_starts": 0,
    }

    if trades_df.empty or len(trades_df) < 10:
        return empty_result

    df = trades_df.copy()
    df["CloseTime"] = pd.to_datetime(df["CloseTime"], utc=True)
    df = df.sort_values("CloseTime")
    df["DateInt"] = df["CloseTime"].dt.date.apply(lambda x: x.toordinal())

    if "MAE" not in df.columns:
        df["MAE"] = df["Profit"].apply(lambda x: abs(x) if x < 0 else 0.0)

    # Constrain start dates to the requested window
    window_start_ord = window_start.toordinal()
    window_end_ord = window_end.toordinal()

    all_dates = df["DateInt"].unique()
    eligible_dates = all_dates[(all_dates >= window_start_ord) & (all_dates <= window_end_ord)]

    if len(eligible_dates) == 0:
        return empty_result

    # Use all trades from 30 days before window_start onwards
    # (the sim needs prior context for drawdown computation)
    warmup_start = pd.Timestamp(window_start - timedelta(days=30), tz="UTC")
    sim_data = df[df["CloseTime"] >= warmup_start]

    if sim_data.empty:
        return empty_result

    profits_arr = sim_data["Profit"].values.astype(np.float64)
    dates_arr = sim_data["DateInt"].values.astype(np.int64)
    mae_arr = sim_data["MAE"].values.astype(np.float64)

    start_indices = np.array(
        [np.searchsorted(dates_arr, d) for d in eligible_dates], dtype=np.int64
    )

    # Contract scaling ratios
    pa_max = account_config.pa_max_contracts
    pa_start = account_config.pa_scaling_start_contracts
    effective_contracts = max(strategy_contracts, 0.1)
    max_ratio = min(1.0, pa_max / effective_contracts)
    start_ratio = min(max_ratio, pa_start / effective_contracts)

    safety_net = float(
        account_config.account_size
        - account_config.trailing_drawdown
        + account_config.safety_net_buffer
    )
    dd_type = 0 if account_config.drawdown_type == "intraday" else 1

    survived_arr, cycles_arr, extracted_arr, violations_arr = run_pa_sim_batch(
        profits_arr, dates_arr, mae_arr, start_indices,
        float(account_config.account_size),
        account_config.trailing_drawdown,
        safety_net,
        max_ratio,
        start_ratio,
        account_config.consistency_threshold,
        account_config.payout_qualifying_days,
        account_config.payout_min_day_profit,
        dd_type,
        account_config.daily_loss_limit,
    )

    count = len(eligible_dates)
    survival_rate = float(np.sum(survived_arr)) / count if count > 0 else 0.0
    avg_cycles = float(np.mean(cycles_arr))
    avg_extracted = float(np.mean(extracted_arr))

    total_violations = float(np.sum(violations_arr))
    total_cycles_attempted = float(np.sum(cycles_arr)) + total_violations
    violation_rate = (
        total_violations / total_cycles_attempted if total_cycles_attempted > 0 else 0.0
    )

    survival_score = survival_rate * 50
    cycle_score = min(30, avg_cycles * 10)
    consistency_score = max(0, 20 * (1.0 - violation_rate))
    pa_score = survival_score + cycle_score + consistency_score

    return {
        "survival_rate": survival_rate,
        "avg_payout_cycles": avg_cycles,
        "avg_total_extracted": avg_extracted,
        "consistency_violation_rate": violation_rate,
        "pa_score": pa_score,
        "n_starts": count,
    }


def generate_trades(
    strategy_type_id: str,
    instrument_id: str,
    params: dict,
) -> Optional[pd.DataFrame]:
    """Generate trade list for a winner via backtest. Returns trades DataFrame or None."""
    symbol = instrument_id.split(".")[0]
    inst_config = get_instrument_config(symbol)
    if not inst_config:
        print(f"  [SKIP] No instrument config for {symbol}")
        return None

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        print(f"  [SKIP] Strategy not found: {e}")
        return None

    loader = DataLoader()
    params_copy = params.copy()
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = (
        hasattr(strategy, "required_timeframes")
        and len(strategy.required_timeframes) > 1
    )

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(
                set(
                    (strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]
                )
            )
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        print(f"  [SKIP] Data load error: {e}")
        return None

    if df_1m.empty:
        print(f"  [SKIP] No data for {symbol}")
        return None

    # Generate signals
    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        print(f"  [SKIP] Signal gen error: {e}")
        return None

    # V5.1.4: Reindex signals to 1m if needed
    if len(signals) != len(df_1m):
        signals = signals.reindex(df_1m.index, fill_value=False)

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks)
    except Exception as e:
        print(f"  [SKIP] Backtest error: {e}")
        return None

    if trades_df is None or trades_df.empty:
        print(f"  [SKIP] No trades generated")
        return None

    return trades_df


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="PA Survival Analysis — month-by-month regime validation"
    )
    parser.add_argument(
        "--top",
        type=int,
        default=30,
        help="Number of top PA winners to analyze (default: 30)",
    )
    parser.add_argument(
        "--months",
        type=str,
        default="2026-01,2026-02,2026-03",
        help="Comma-separated YYYY-MM months to test (default: 2026-01,2026-02,2026-03)",
    )
    parser.add_argument(
        "--min-survival",
        type=float,
        default=0.70,
        help="Minimum original survival rate filter (default: 0.70)",
    )
    parser.add_argument(
        "--account-size",
        type=int,
        default=50000,
        help="Apex account size for PA simulation (default: 50000)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="JSON output path (default: docs/prop-farming/pa_analysis_results.json)",
    )
    args = parser.parse_args()

    months = [m.strip() for m in args.months.split(",")]
    month_windows = {m: parse_month(m) for m in months}

    output_path = args.output or os.path.join(
        os.path.dirname(__file__), "..", "docs", "prop-farming", "pa_analysis_results.json"
    )
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    account_config = APEX_V4_ACCOUNTS.get(args.account_size, APEX_V4_ACCOUNTS[50000])

    print("=" * 100)
    print("PA SURVIVAL ANALYSIS — Month-by-Month Regime Validation")
    print("=" * 100)
    print(f"  Top winners:     {args.top}")
    print(f"  Months:          {', '.join(months)}")
    print(f"  Min survival:    {args.min_survival:.0%}")
    print(f"  Account size:    ${args.account_size:,}")
    print(f"  Output:          {output_path}")
    print()

    # -----------------------------------------------------------------------
    # 1. Query top PA-mode winners
    # -----------------------------------------------------------------------
    print("Querying top PA-mode winners...")

    with get_db() as db:
        query = text("""
            SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                   w.apex_pass_rate, w.apex_potential_score,
                   st.name as strategy_name
            FROM winners w
            JOIN strategy_types st ON w.strategy_type_id = st.id
            WHERE w.winner_mode = 'pa'
              AND w.status = 'discovered'
              AND COALESCE(w.apex_pass_rate, 0) >= :min_survival
            ORDER BY w.apex_potential_score DESC
            LIMIT :top_n
        """)
        rows = db.execute(
            query, {"min_survival": args.min_survival, "top_n": args.top}
        ).fetchall()

    if not rows:
        print("No PA-mode winners found matching criteria.")
        return

    print(f"Found {len(rows)} winners to analyze.\n")

    # -----------------------------------------------------------------------
    # 2. Run PA simulation per winner per month
    # -----------------------------------------------------------------------
    results = []
    strategy_type_summary = defaultdict(lambda: {"count": 0, "deltas": []})

    for i, row in enumerate(rows):
        winner_id = str(row.id)[:8]
        strategy_type = row.strategy_type_id
        instrument = row.instrument_id
        params = row.parameters if isinstance(row.parameters, dict) else json.loads(row.parameters)
        original_survival = float(row.apex_pass_rate or 0)
        original_score = float(row.apex_potential_score or 0)
        contract_size = float(params.get("contract_size", 1.0))

        print(
            f"[{i+1}/{len(rows)}] {winner_id} | {strategy_type:20s} | {instrument:10s} | "
            f"orig_survival={original_survival:.0%}"
        )

        # Generate trades from full data
        trades_df = generate_trades(strategy_type, instrument, params)
        if trades_df is None:
            entry = {
                "winner_id": str(row.id),
                "winner_id_short": winner_id,
                "strategy_type": strategy_type,
                "strategy_name": row.strategy_name,
                "instrument": instrument,
                "original_survival": original_survival,
                "original_score": original_score,
                "error": "no_trades",
            }
            for m in months:
                entry[f"survival_{m}"] = None
                entry[f"pa_score_{m}"] = None
                entry[f"n_starts_{m}"] = 0
                entry[f"extracted_{m}"] = None
            entry["avg_recent_survival"] = None
            entry["delta"] = None
            results.append(entry)
            continue

        total_trades = len(trades_df)
        data_start = str(trades_df["CloseTime"].min())[:10]
        data_end = str(trades_df["CloseTime"].max())[:10]
        print(f"         {total_trades} trades | {data_start} to {data_end}")

        entry = {
            "winner_id": str(row.id),
            "winner_id_short": winner_id,
            "strategy_type": strategy_type,
            "strategy_name": row.strategy_name,
            "instrument": instrument,
            "original_survival": original_survival,
            "original_score": original_score,
            "total_trades": total_trades,
            "data_range": f"{data_start} to {data_end}",
        }

        month_survivals = []
        for m in months:
            window_start, window_end = month_windows[m]
            pa_result = run_pa_for_window(
                trades_df, instrument.split(".")[0], account_config,
                contract_size, window_start, window_end,
            )
            surv = pa_result["survival_rate"]
            entry[f"survival_{m}"] = surv
            entry[f"pa_score_{m}"] = pa_result["pa_score"]
            entry[f"n_starts_{m}"] = pa_result["n_starts"]
            entry[f"extracted_{m}"] = pa_result["avg_total_extracted"]

            if pa_result["n_starts"] > 0:
                month_survivals.append(surv)

            status = f"{surv:.0%}" if pa_result["n_starts"] > 0 else "NO DATA"
            n_str = f"({pa_result['n_starts']} starts)"
            print(f"         {m}: {status:>6s}  {n_str}")

        # Compute average and delta
        if month_survivals:
            avg_recent = sum(month_survivals) / len(month_survivals)
            delta = avg_recent - original_survival
        else:
            avg_recent = None
            delta = None

        entry["avg_recent_survival"] = avg_recent
        entry["delta"] = delta
        results.append(entry)

        # Track strategy-type-level summary
        if delta is not None:
            strategy_type_summary[strategy_type]["count"] += 1
            strategy_type_summary[strategy_type]["deltas"].append(delta)

        # Flag concerning patterns
        flags = []
        if delta is not None and delta < -0.20:
            flags.append("DEGRADED >20%")
        for m in months:
            if entry.get(f"n_starts_{m}", 0) > 0 and entry.get(f"survival_{m}", 1) == 0:
                flags.append(f"ZERO in {m}")
        if flags:
            print(f"         *** {', '.join(flags)}")

        print()

    # -----------------------------------------------------------------------
    # 3. Output summary table
    # -----------------------------------------------------------------------
    print("\n" + "=" * 100)
    print("SUMMARY TABLE")
    print("=" * 100)

    # Header
    month_headers = "".join(f" | {m:>8s}" for m in months)
    print(
        f"{'ID':>8s} | {'Strategy':>20s} | {'Instr':>8s} | {'Orig':>6s}"
        f"{month_headers} | {'Avg':>6s} | {'Delta':>7s}"
    )
    print("-" * (8 + 3 + 20 + 3 + 8 + 3 + 6 + len(months) * 11 + 3 + 6 + 3 + 7))

    degraded = []
    zero_months = []

    for entry in results:
        winner_id = entry["winner_id_short"]
        strat = entry["strategy_type"][:20]
        instr = entry["instrument"].split(".")[0][:8]
        orig = f"{entry['original_survival']:.0%}"

        month_cols = ""
        for m in months:
            surv = entry.get(f"survival_{m}")
            if surv is None:
                month_cols += " |      N/A"
            else:
                month_cols += f" | {surv:>6.0%}"
                if surv == 0 and entry.get(f"n_starts_{m}", 0) > 0:
                    zero_months.append((winner_id, strat, m))

        avg = entry.get("avg_recent_survival")
        delta = entry.get("delta")
        avg_str = f"{avg:.0%}" if avg is not None else "N/A"
        delta_str = f"{delta:+.0%}" if delta is not None else "N/A"

        print(
            f"{winner_id:>8s} | {strat:>20s} | {instr:>8s} | {orig:>6s}"
            f"{month_cols} | {avg_str:>6s} | {delta_str:>7s}"
        )

        if delta is not None and delta < -0.20:
            degraded.append(entry)

    # -----------------------------------------------------------------------
    # 4. Flag concerning patterns
    # -----------------------------------------------------------------------
    print("\n" + "=" * 100)
    print("CONCERNING PATTERNS")
    print("=" * 100)

    if degraded:
        print(f"\n*** {len(degraded)} winners degraded >20% from original ***")
        for entry in degraded:
            print(
                f"  {entry['winner_id_short']} | {entry['strategy_type']:20s} | "
                f"{entry['instrument'].split('.')[0]:8s} | "
                f"orig={entry['original_survival']:.0%} -> avg={entry['avg_recent_survival']:.0%} "
                f"(delta={entry['delta']:+.0%})"
            )
    else:
        print("\nNo winners degraded >20%.")

    if zero_months:
        print(f"\n*** {len(zero_months)} zero-survival months detected ***")
        for wid, strat, m in zero_months:
            print(f"  {wid} | {strat:20s} | month={m}")
    else:
        print("\nNo zero-survival months detected.")

    # Strategy-type aggregate
    print(f"\n{'Strategy Type':>24s} | {'Count':>5s} | {'Avg Delta':>9s} | {'Status':>10s}")
    print("-" * 60)
    for strat_type, info in sorted(
        strategy_type_summary.items(), key=lambda x: np.mean(x[1]["deltas"])
    ):
        avg_delta = np.mean(info["deltas"])
        status = "DEGRADED" if avg_delta < -0.15 else ("WATCH" if avg_delta < -0.05 else "OK")
        print(
            f"{strat_type:>24s} | {info['count']:>5d} | {avg_delta:>+8.0%} | {status:>10s}"
        )

    # -----------------------------------------------------------------------
    # 5. Save JSON output
    # -----------------------------------------------------------------------
    output = {
        "generated_at": datetime.utcnow().isoformat(),
        "config": {
            "top_n": args.top,
            "months": months,
            "min_survival": args.min_survival,
            "account_size": args.account_size,
        },
        "winners": results,
        "strategy_type_summary": {
            k: {
                "count": v["count"],
                "avg_delta": float(np.mean(v["deltas"])),
                "min_delta": float(np.min(v["deltas"])),
                "max_delta": float(np.max(v["deltas"])),
            }
            for k, v in strategy_type_summary.items()
        },
        "flags": {
            "degraded_count": len(degraded),
            "zero_month_count": len(zero_months),
            "degraded_winners": [e["winner_id"] for e in degraded],
        },
    }

    with open(output_path, "w") as f:
        json.dump(output, f, indent=2, default=str)

    print(f"\nResults saved to: {output_path}")
    print(f"\nDone. Analyzed {len(rows)} winners across {len(months)} months.")


if __name__ == "__main__":
    main()
