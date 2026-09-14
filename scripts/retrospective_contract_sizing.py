#!/usr/bin/env python3
"""
Ralph Trades V3.14 - Retrospective Contract Sizing Analysis

This script analyzes existing runs that failed due to excessive drawdown
and determines if they would pass at smaller contract sizes.

For each candidate run:
1. Load the original trades from parquet
2. Scale profits for each contract size [0.1, 0.2, 0.5]
3. Re-run Apex simulation
4. If it passes winner criteria, create a new winner entry

Usage:
    python retrospective_contract_sizing.py                  # Analyze all eligible runs
    python retrospective_contract_sizing.py --limit 100     # Analyze first 100 runs
    python retrospective_contract_sizing.py --dry-run       # Report only, don't create winners
    python retrospective_contract_sizing.py --strategy mr   # Only analyze 'mr' strategy
"""

import argparse
import sys
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional
import json
from multiprocessing import Pool, cpu_count
from functools import partial

# Add engine/src to path
sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

import pandas as pd
import numpy as np
from sqlalchemy import text

from src.config import get_settings
from src.database.connection import get_db
from src.database.models import Run, Winner
from src.core.apex import (
    ApexPhaseSimulator,
    evaluate_strategy_for_apex,
    calculate_fee_for_contract_size,
    scale_trades_for_contract_size,
    calculate_all_phase_scores,
    calculate_optimization_target,
    PhaseWeights,
)
from src.learning.dsr import deflated_sharpe_ratio
from src.utils.namer import generate_name

settings = get_settings()

# Contract sizes to try (smaller than 1.0)
CONTRACT_SIZES_TO_TRY = [0.1, 0.2, 0.5]

# Winner thresholds (from config)
MIN_PROFIT_FACTOR = settings.winner_min_profit_factor  # 1.05
MIN_TRADES_PER_DAY = settings.winner_min_trades_per_day  # 0.5
MIN_APEX_SCORE = 50.0  # Minimum apex potential score
MIN_PHASE_PASS_RATE = 0.30  # 30%


def get_candidate_runs(
    limit: Optional[int] = None,
    strategy_filter: Optional[str] = None,
    min_drawdown: float = 50000,
) -> list[dict]:
    """
    Get runs that:
    1. Have high drawdown (> $50K by default)
    2. Have parquet trade data available
    3. Haven't been analyzed for contract sizing yet
    4. Have profit_factor close to viable (> 0.8)
    """
    with get_db() as db:
        query = """
        SELECT 
            r.id,
            r.strategy_type_id,
            r.instrument_id,
            r.parameters,
            r.max_drawdown,
            r.profit_factor,
            r.total_trades,
            r.net_profit,
            r.sharpe_ratio,
            r.win_rate,
            r.run_timestamp,
            r.regime_id,
            r.base_timeframe
        FROM runs r
        WHERE r.max_drawdown > :min_drawdown
          AND r.profit_factor > 0.8
          AND r.profit_factor < 1.5
          AND r.total_trades > 50
          AND r.contract_size = 1.0
          AND NOT EXISTS (
              SELECT 1 FROM winners w 
              WHERE w.parameters->>'_retrospective_parent_id' = r.id::text
          )
        """

        if strategy_filter:
            query += " AND r.strategy_type_id = :strategy"

        query += " ORDER BY r.profit_factor DESC, r.max_drawdown ASC"

        if limit:
            query += f" LIMIT {limit}"

        params = {"min_drawdown": min_drawdown}
        if strategy_filter:
            params["strategy"] = strategy_filter

        result = db.execute(text(query), params)

        runs = []
        for row in result:
            runs.append(
                {
                    "id": str(row.id),
                    "strategy_type_id": row.strategy_type_id,
                    "instrument_id": row.instrument_id,
                    "parameters": row.parameters,
                    "max_drawdown": row.max_drawdown,
                    "profit_factor": row.profit_factor,
                    "total_trades": row.total_trades,
                    "net_profit": row.net_profit,
                    "sharpe_ratio": row.sharpe_ratio,
                    "win_rate": row.win_rate,
                    "run_timestamp": row.run_timestamp,
                    "regime_id": row.regime_id,
                    "base_timeframe": row.base_timeframe or "1m",
                }
            )

        return runs


def find_parquet_for_run(run_id: str, run_timestamp: datetime) -> Optional[Path]:
    """Find the parquet file for a given run."""
    base_path = Path(__file__).parent.parent / "engine" / "data" / "results"

    # Try exact date path
    if run_timestamp:
        date_path = (
            base_path
            / str(run_timestamp.year)
            / f"{run_timestamp.month:02d}"
            / f"{run_timestamp.day:02d}"
        )
        parquet_path = date_path / f"{run_id}.parquet"
        if parquet_path.exists():
            return parquet_path

    # Search all date folders
    for year_dir in base_path.glob("*"):
        if not year_dir.is_dir():
            continue
        for month_dir in year_dir.glob("*"):
            if not month_dir.is_dir():
                continue
            for day_dir in month_dir.glob("*"):
                if not day_dir.is_dir():
                    continue
                parquet_path = day_dir / f"{run_id}.parquet"
                if parquet_path.exists():
                    return parquet_path

    return None


def analyze_run_at_contract_size(
    trades_df: pd.DataFrame,
    instrument: str,
    contract_size: float,
) -> dict:
    """
    Analyze a run at a specific contract size.

    Returns metrics including Apex results and whether it would pass winner criteria.
    """
    # Scale the trades
    scaled_df = scale_trades_for_contract_size(
        trades_df=trades_df,
        contract_size=contract_size,
        instrument=instrument,
        base_contract_size=1.0,
    )

    # Calculate basic metrics
    total_profit = scaled_df["Profit"].sum()
    winners = scaled_df[scaled_df["Profit"] > 0]
    losers = scaled_df[scaled_df["Profit"] < 0]

    gross_profit = winners["Profit"].sum() if not winners.empty else 0
    gross_loss = abs(losers["Profit"].sum()) if not losers.empty else 0.01
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else 10.0

    win_rate = len(winners) / len(scaled_df) if len(scaled_df) > 0 else 0

    # Calculate max drawdown
    cum_profit = scaled_df["Profit"].cumsum()
    drawdown = cum_profit - cum_profit.cummax()
    max_drawdown = abs(drawdown.min())

    # Sharpe ratio (simplified)
    returns = scaled_df["Profit"]
    sharpe = (
        (returns.mean() / returns.std()) * np.sqrt(252 * 23) if returns.std() > 0 else 0
    )

    # Run Apex simulation
    try:
        apex_result = evaluate_strategy_for_apex(
            # ``scaled_df`` is already expressed at ``contract_size``. Declare
            # that source quantity so the simulator's absolute contract options
            # do not reinterpret and scale the artifact a second time.
            scaled_df,
            instrument,
            base_contracts=contract_size,
        )
    except Exception as e:
        print(f"    Apex simulation failed: {e}")
        apex_result = None

    # Calculate phase scores
    if apex_result:
        phase_scores = calculate_all_phase_scores(
            apex_result, trades_per_tradeable_day=1.0
        )
        weights = PhaseWeights(
            phase1=settings.ralph_phase1_weight,
            phase2=settings.ralph_phase2_weight,
            phase3=settings.ralph_phase3_weight,
        )
        optimization_score = calculate_optimization_target(phase_scores, weights)
    else:
        phase_scores = {"phase1": 0, "phase2": 0, "phase3": 0}
        optimization_score = 0

    # Check winner criteria
    passes_criteria = (
        profit_factor >= MIN_PROFIT_FACTOR
        and apex_result is not None
        and apex_result.get("best_pr", 0) >= MIN_PHASE_PASS_RATE
        and max_drawdown < 50000  # Must fit within Apex drawdown limit scaled
    )

    return {
        "contract_size": contract_size,
        "net_profit": total_profit,
        "profit_factor": profit_factor,
        "win_rate": win_rate,
        "max_drawdown": max_drawdown,
        "sharpe_ratio": sharpe,
        "total_trades": len(scaled_df),
        "apex_result": apex_result,
        "phase_scores": phase_scores,
        "optimization_score": optimization_score,
        "passes_criteria": passes_criteria,
        "apex_best_phase": apex_result.get("best_phase") if apex_result else None,
        "apex_best_pr": apex_result.get("best_pr") if apex_result else None,
        "apex_potential_score": apex_result.get("potential_score", 0)
        if apex_result
        else 0,
    }


def create_winner_from_analysis(
    run: dict,
    analysis: dict,
    dry_run: bool = False,
) -> Optional[str]:
    """
    Create a winner entry from the retrospective analysis.

    Returns the winner ID if created, None otherwise.
    """
    if not analysis["passes_criteria"]:
        return None

    if dry_run:
        print(
            f"    [DRY RUN] Would create winner for {run['strategy_type_id']}/{run['instrument_id']} at {analysis['contract_size']}x"
        )
        return "dry-run-id"

    # Build parameters with retrospective metadata
    params = run["parameters"].copy()
    params["contract_size"] = analysis["contract_size"]
    params["_retrospective_parent_id"] = run["id"]
    params["_retrospective_timestamp"] = datetime.now().isoformat()

    # Mint winner_id upfront so the hero_name carries its deterministic suffix (issue #348).
    winner_id = uuid.uuid4()
    hero_name = generate_name(
        run["strategy_type_id"],
        run["instrument_id"].split(".")[0],
        params,
        winner_id,
    )

    # Calculate DSR (approximation - use original trial count)
    dsr_result = deflated_sharpe_ratio(
        observed_sharpe=analysis["sharpe_ratio"],
        n_trials=1000,  # Approximate
    )

    with get_db() as db:
        winner = Winner(
            id=winner_id,
            run_id=run["id"],
            name=hero_name,
            strategy_type_id=run["strategy_type_id"],
            instrument_id=run["instrument_id"],
            parameters=params,
            net_profit=float(analysis["net_profit"]),
            sharpe_ratio=float(analysis["sharpe_ratio"]),
            deflated_sharpe=float(dsr_result.deflated_sharpe),
            trials_at_discovery=1000,
            apex_phase=analysis["apex_best_phase"],
            apex_pass_rate=float(analysis["apex_best_pr"])
            if analysis["apex_best_pr"]
            else None,
            apex_contracts=float(analysis["contract_size"]),
            apex_avg_days=None,
            apex_potential_score=float(analysis["apex_potential_score"]),
            profit_factor=float(analysis["profit_factor"]),
            trades_per_tradeable_day=1.0,
            base_timeframe=run["base_timeframe"],
            required_timeframes=[run["base_timeframe"]],
            contract_size=float(analysis["contract_size"]),
            discovery_source="retrospective_v314",
            status="discovered",
            refinement_status="pending",
        )
        db.add(winner)
        db.commit()

        # #876: seed discovery_data_end = created_at (mirrors save_winner's #869
        # seed). discovery_data_end is not an ORM-mapped column, so it must be a
        # raw UPDATE after the insert. Without it this out-of-band winner gets a
        # NULL boundary and can never edge-validate — it just sits in the
        # 'discovered' backlog behind the fail-safe NULL-boundary defer. The
        # idempotent backfill migration re-run would also fix it, but seeding
        # here keeps the script self-contained.
        db.execute(
            text(
                "UPDATE winners SET discovery_data_end = created_at "
                "WHERE id = :wid AND discovery_data_end IS NULL"
            ),
            {"wid": str(winner.id)},
        )
        db.commit()

        return str(winner.id)


def process_single_run(
    run: dict, dry_run: bool = False, verbose: bool = False
) -> Optional[dict]:
    """
    Process a single run - designed to be called in parallel.
    Returns result dict with winner info if found, None otherwise.
    """
    strategy = run["strategy_type_id"]
    instrument = run["instrument_id"]

    # Find parquet file
    parquet_path = find_parquet_for_run(run["id"], run["run_timestamp"])
    if not parquet_path:
        return {"status": "no_parquet", "run": run}

    # Load trades
    try:
        trades_df = pd.read_parquet(parquet_path)
    except Exception as e:
        return {"status": "error", "run": run, "error": str(e)}

    if trades_df.empty:
        return {"status": "empty", "run": run}

    # Try each contract size
    best_analysis = None
    for contract_size in CONTRACT_SIZES_TO_TRY:
        analysis = analyze_run_at_contract_size(
            trades_df=trades_df,
            instrument=instrument,
            contract_size=contract_size,
        )

        if analysis["passes_criteria"]:
            if (
                best_analysis is None
                or analysis["apex_potential_score"]
                > best_analysis["apex_potential_score"]
            ):
                best_analysis = analysis

    # Create winner if any size passes
    if best_analysis:
        winner_id = create_winner_from_analysis(run, best_analysis, dry_run=dry_run)
        if winner_id:
            return {
                "status": "winner",
                "run": run,
                "analysis": best_analysis,
                "winner_id": winner_id,
                "strategy": strategy,
                "instrument": instrument,
            }

    return {"status": "analyzed", "run": run}


def main():
    parser = argparse.ArgumentParser(
        description="Retrospective contract sizing analysis for Ralph V3.14"
    )
    parser.add_argument("--limit", type=int, help="Maximum runs to analyze")
    parser.add_argument(
        "--dry-run", action="store_true", help="Report only, don't create winners"
    )
    parser.add_argument(
        "--strategy", type=str, help="Only analyze specific strategy type"
    )
    parser.add_argument(
        "--min-drawdown", type=float, default=50000, help="Minimum drawdown to consider"
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument(
        "--workers",
        "-w",
        type=int,
        default=None,
        help="Number of parallel workers (default: CPU count)",
    )

    args = parser.parse_args()

    n_workers = args.workers or cpu_count()

    print("=" * 60)
    print("Ralph V3.14 Retrospective Contract Sizing Analysis")
    print("=" * 60)
    print(f"Contract sizes to try: {CONTRACT_SIZES_TO_TRY}")
    print(f"Min profit factor: {MIN_PROFIT_FACTOR}")
    print(f"Min phase pass rate: {MIN_PHASE_PASS_RATE * 100}%")
    print(f"Dry run: {args.dry_run}")
    print(f"Workers: {n_workers}")
    print()

    # Get candidate runs
    print("Fetching candidate runs...")
    runs = get_candidate_runs(
        limit=args.limit,
        strategy_filter=args.strategy,
        min_drawdown=args.min_drawdown,
    )
    print(f"Found {len(runs)} candidate runs")
    print()

    # Statistics
    stats = {
        "analyzed": 0,
        "no_parquet": 0,
        "winners_created": 0,
        "by_strategy": {},
        "by_contract_size": {cs: 0 for cs in CONTRACT_SIZES_TO_TRY},
    }

    # Process in parallel
    print(f"Processing with {n_workers} workers...")
    worker_fn = partial(process_single_run, dry_run=args.dry_run, verbose=args.verbose)

    with Pool(processes=n_workers) as pool:
        results = []
        for i, result in enumerate(pool.imap_unordered(worker_fn, runs, chunksize=10)):
            if result is None:
                continue

            status = result.get("status")

            if status == "no_parquet":
                stats["no_parquet"] += 1
            elif status == "analyzed" or status == "winner":
                stats["analyzed"] += 1

            if status == "winner":
                stats["winners_created"] += 1
                analysis = result["analysis"]
                strategy = result["strategy"]
                instrument = result["instrument"]

                stats["by_contract_size"][analysis["contract_size"]] += 1

                if strategy not in stats["by_strategy"]:
                    stats["by_strategy"][strategy] = 0
                stats["by_strategy"][strategy] += 1

                print(
                    f"    ✓ WINNER at {analysis['contract_size']}x: {strategy}/{instrument} (PF={analysis['profit_factor']:.2f}, PR={analysis['apex_best_pr'] * 100:.0f}%)"
                )

            # Progress update every 100 runs
            if (i + 1) % 100 == 0:
                print(
                    f"[{i + 1}/{len(runs)}] Analyzed: {stats['analyzed']}, Winners: {stats['winners_created']}"
                )

    # Print summary
    print()
    print("=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"Runs analyzed: {stats['analyzed']}")
    print(f"Missing parquet: {stats['no_parquet']}")
    print(f"Winners created: {stats['winners_created']}")
    print()
    print("Winners by strategy:")
    for strat, count in sorted(stats["by_strategy"].items(), key=lambda x: -x[1]):
        print(f"  {strat}: {count}")
    print()
    print("Winners by contract size:")
    for cs, count in stats["by_contract_size"].items():
        print(f"  {cs}x: {count}")
    print()

    if args.dry_run:
        print("NOTE: This was a dry run. No winners were actually created.")
        print("Run without --dry-run to create winners.")


if __name__ == "__main__":
    main()
