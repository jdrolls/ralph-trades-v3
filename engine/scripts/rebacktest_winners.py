#!/usr/bin/env python3
"""
Re-backtest all winners and save individual trades to raw_results.

This script:
1. Loads all winners from the database
2. Re-runs each backtest with current parameters
3. Updates raw_results with the trades array
4. Can be run with --limit to test on a few winners first

Usage:
    python rebacktest_winners.py --limit 5  # Test with 5 winners
    python rebacktest_winners.py            # Run all winners
    python rebacktest_winners.py --winner-id <uuid>  # Single winner
"""

import sys
import json
import argparse
from pathlib import Path
from datetime import datetime, date, timedelta

# Add parent to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pandas as pd
import structlog
from sqlalchemy import text

from database.connection import get_db, sync_engine as engine
from database.models import Run, Winner
from backtest.vectorized import VectorizedBacktester
from core.apex import ApexPhaseSimulator
from data.loader import DataLoader

log = structlog.get_logger()


def get_strategy_module(strategy_type_id: str):
    """Import and return the strategy module."""
    try:
        if strategy_type_id == "mr":
            from strategies.mr import MeanReversionStrategy

            return MeanReversionStrategy()
        elif strategy_type_id == "trend":
            from strategies.trend import TrendStrategy

            return TrendStrategy()
        elif strategy_type_id == "orb":
            from strategies.orb import ORBStrategy

            return ORBStrategy()
        elif strategy_type_id == "donchian":
            from strategies.donchian import DonchianStrategy

            return DonchianStrategy()
        elif strategy_type_id == "keltner":
            from strategies.keltner import KeltnerStrategy

            return KeltnerStrategy()
        elif strategy_type_id == "bb_squeeze":
            from strategies.bb_squeeze import BBSqueezeStrategy

            return BBSqueezeStrategy()
        elif strategy_type_id == "stoch_pop":
            from strategies.stoch_pop import StochasticPopStrategy

            return StochasticPopStrategy()
        elif strategy_type_id == "session_mom":
            from strategies.session_mom import SessionMomentumStrategy

            return SessionMomentumStrategy()
        elif strategy_type_id == "va":
            from strategies.va import ValueAreaStrategy

            return ValueAreaStrategy()
        else:
            log.warning("unknown_strategy_type", strategy_type_id=strategy_type_id)
            return None
    except ImportError as e:
        log.warning(
            "strategy_import_failed", strategy_type_id=strategy_type_id, error=str(e)
        )
        return None


def run_backtest_for_winner(
    winner_id: str,
    run_id: str,
    strategy_type_id: str,
    instrument_id: str,
    parameters: dict,
    data_loader: DataLoader,
) -> dict | None:
    """Run backtest and return trades array."""

    # Get instrument symbol
    symbol = instrument_id.replace(".v.0", "")

    # Load data
    df = data_loader.get_data(symbol)
    if df.empty:
        log.warning("no_data", symbol=symbol)
        return None

    # Get instrument config
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(symbol, {})
    if apex_cfg:
        config = {
            "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
            "point_value": apex_cfg["point_value"],
            "fee": apex_cfg["fee"],
        }
    else:
        log.warning("unknown_instrument_using_defaults", symbol=symbol)
        config = {"tick_size": 0.25, "point_value": 50.0, "fee": 1.55}

    # Get strategy module
    strategy = get_strategy_module(strategy_type_id)
    if strategy is None:
        log.warning("strategy_not_found", strategy_type_id=strategy_type_id)
        return None

    # Generate signals
    try:
        signals = strategy.generate_signals(df, parameters)
    except Exception as e:
        log.error("signal_generation_failed", error=str(e), winner_id=winner_id)
        return None

    # Setup TP/SL in price units
    tp_ticks = parameters.get("tp_ticks", 40)
    sl_ticks = parameters.get("sl_ticks", 20)
    tp_price = tp_ticks * config["tick_size"]
    sl_price = sl_ticks * config["tick_size"]

    # Run backtest
    bt = VectorizedBacktester(config)
    try:
        trades_df = bt.run(df, signals, tp_price, sl_price)
    except Exception as e:
        log.error("backtest_failed", error=str(e), winner_id=winner_id)
        return None

    if trades_df.empty:
        log.warning("no_trades_generated", winner_id=winner_id)
        return []

    # Convert trades to list of dicts
    trades_list = trades_df.to_dict(orient="records")
    for trade in trades_list:
        for key, val in trade.items():
            if hasattr(val, "isoformat"):  # pd.Timestamp
                trade[key] = val.isoformat()
            elif hasattr(val, "item"):  # numpy scalar
                trade[key] = val.item()

    return trades_list


def update_raw_results_with_trades(run_id: str, trades: list):
    """Update the run's raw_results with trades array."""
    with engine.connect() as conn:
        # Get current raw_results
        result = conn.execute(
            text("SELECT raw_results FROM runs WHERE id = :run_id"), {"run_id": run_id}
        )
        row = result.fetchone()

        if row is None:
            log.error("run_not_found", run_id=run_id)
            return False

        # Parse existing raw_results
        raw_results = row[0] if row[0] else {}
        if isinstance(raw_results, str):
            raw_results = json.loads(raw_results)

        # Add trades
        raw_results["trades"] = trades

        # Update database
        conn.execute(
            text("UPDATE runs SET raw_results = :raw_results WHERE id = :run_id"),
            {"run_id": run_id, "raw_results": json.dumps(raw_results)},
        )
        conn.commit()

    return True


def main():
    parser = argparse.ArgumentParser(description="Re-backtest winners and save trades")
    parser.add_argument(
        "--limit", type=int, default=None, help="Limit number of winners to process"
    )
    parser.add_argument(
        "--winner-id", type=str, default=None, help="Process single winner by ID"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Don't update database, just show what would be done",
    )
    args = parser.parse_args()

    log.info(
        "starting_rebacktest",
        limit=args.limit,
        winner_id=args.winner_id,
        dry_run=args.dry_run,
    )

    # Initialize data loader
    data_loader = DataLoader()

    # Get winners to process
    with engine.connect() as conn:
        if args.winner_id:
            query = """
                SELECT w.id, w.run_id, w.strategy_type_id, w.instrument_id, r.parameters, w.name
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE w.id = :winner_id
            """
            result = conn.execute(text(query), {"winner_id": args.winner_id})
        else:
            # Get winners that don't have trades yet (or all if limit specified)
            query = """
                SELECT w.id, w.run_id, w.strategy_type_id, w.instrument_id, r.parameters, w.name
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE (r.raw_results->'trades' IS NULL OR jsonb_array_length(COALESCE(r.raw_results->'trades', '[]'::jsonb)) = 0)
                ORDER BY w.created_at DESC
            """
            if args.limit:
                query += f" LIMIT {args.limit}"
            result = conn.execute(text(query))

        winners = result.fetchall()

    log.info("winners_to_process", count=len(winners))

    if len(winners) == 0:
        log.info("no_winners_to_process")
        return

    # Process each winner
    success_count = 0
    error_count = 0

    for i, (
        winner_id,
        run_id,
        strategy_type_id,
        instrument_id,
        parameters,
        name,
    ) in enumerate(winners):
        log.info(
            "processing_winner",
            index=i + 1,
            total=len(winners),
            name=name,
            winner_id=str(winner_id)[:8],
            strategy=strategy_type_id,
            instrument=instrument_id,
        )

        try:
            trades = run_backtest_for_winner(
                str(winner_id),
                str(run_id),
                strategy_type_id,
                instrument_id,
                parameters,
                data_loader,
            )

            if trades is None:
                log.warning("backtest_returned_none", winner_id=str(winner_id)[:8])
                error_count += 1
                continue

            log.info(
                "trades_generated", count=len(trades), winner_id=str(winner_id)[:8]
            )

            if not args.dry_run:
                if update_raw_results_with_trades(str(run_id), trades):
                    success_count += 1
                    log.info(
                        "raw_results_updated",
                        winner_id=str(winner_id)[:8],
                        trades=len(trades),
                    )
                else:
                    error_count += 1
            else:
                success_count += 1
                log.info(
                    "dry_run_would_update",
                    winner_id=str(winner_id)[:8],
                    trades=len(trades),
                )

        except Exception as e:
            log.error(
                "winner_processing_failed", winner_id=str(winner_id)[:8], error=str(e)
            )
            error_count += 1

    log.info(
        "rebacktest_complete",
        total=len(winners),
        success=success_count,
        errors=error_count,
    )


if __name__ == "__main__":
    main()
