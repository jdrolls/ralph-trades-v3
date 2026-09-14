#!/usr/bin/env python3
"""
Re-simulate top NG fractional-contract winners at 1.0 contracts.

Seeds the Bayesian optimizer with warm observations at tradeable sizes.
Takes top 50 NG PA winners (by optimization_score) that used fractional
contract sizes, re-runs their backtest at contract_size=1.0, and inserts
new runs/winners if they still pass the winner threshold.

Usage:
    cd engine
    source .venv/bin/activate
    python -m scripts.resim_ng_at_full_contract [--dry-run] [--limit 50]

Or from project root:
    cd engine && python ../scripts/resim_ng_at_full_contract.py [--dry-run] [--limit 50]
"""

import argparse
import json
import sys
import os
import uuid
from datetime import datetime, timezone

# Add engine src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine", "src"))

from src.main import RalphEngine
from src.core.apex import (
    evaluate_strategy_v5,
    score_for_eval,
    score_for_pa,
)
from src.database.connection import get_db
from src.config import Settings
from sqlalchemy import text
import structlog

log = structlog.get_logger()


def get_top_ng_fractional_winners(limit: int = 50):
    """Get top NG PA winners with fractional contract sizes."""
    with get_db() as db:
        result = db.execute(text("""
            SELECT
                w.id, w.name, w.strategy_type_id, w.instrument_id,
                w.parameters, w.base_timeframe, w.winner_mode,
                r.optimization_score, r.id as run_id
            FROM winners w
            JOIN runs r ON r.id = w.run_id
            WHERE w.instrument_id = 'NG.v.0'
              AND w.winner_mode = 'pa'
              AND (w.parameters->>'contract_size')::float < 1.0
              AND r.optimization_score > 0
            ORDER BY r.optimization_score DESC
            LIMIT :limit
        """), {"limit": limit})
        return [dict(row._mapping) for row in result.fetchall()]


def resim_winner(engine: RalphEngine, winner: dict, dry_run: bool = False):
    """Re-simulate a single winner at contract_size=1.0."""
    params = dict(winner["parameters"])
    original_cs = float(params.get("contract_size", 1.0))
    params["contract_size"] = 1.0

    strategy_type = None
    instrument = None
    for st in engine.strategy_types:
        if st["id"] == winner["strategy_type_id"]:
            strategy_type = st
            break
    for inst in engine.instruments:
        if inst["id"] == winner["instrument_id"]:
            instrument = inst
            break

    if not strategy_type or not instrument:
        log.warning("missing_strategy_or_instrument",
                    strategy=winner["strategy_type_id"],
                    instrument=winner["instrument_id"])
        return None

    # Run backtest at 1.0 contracts (backtest always runs at 1.0 internally)
    result = engine.run_backtest(strategy_type, instrument, params)
    if not result or result.get("total_trades", 0) < 10:
        log.info("backtest_insufficient_trades",
                 name=winner["name"], trades=result.get("total_trades", 0) if result else 0)
        return None

    trades_df = result.get("trades")
    if trades_df is None or trades_df.empty:
        return None

    # Evaluate at 1.0 contracts (no scaling needed — backtest already at 1.0)
    settings = Settings()
    v5_results = evaluate_strategy_v5(
        trades_df=trades_df,
        instrument=winner["instrument_id"],
        base_contracts=1.0,
        account_size=settings.ralph_apex_account_size,
        drawdown_type=settings.ralph_apex_drawdown_type,
        expected_equity_path_contract=result.get("equity_path_contract"),
    )

    # Score for both modes
    eval_score = score_for_eval(v5_results["eval"], v5_results["market_edge"])
    pa_score = score_for_pa(v5_results["pa"])

    log.info("resim_result",
             name=winner["name"],
             original_cs=original_cs,
             original_pa_score=winner["optimization_score"],
             new_pa_score=round(pa_score, 1),
             new_eval_score=round(eval_score, 1),
             survival_rate=round(v5_results["pa"]["survival_rate_90d"], 3),
             avg_extracted=round(v5_results["pa"]["avg_total_extracted"], 1),
             passes_eval=v5_results["eval"]["passes_eval"])

    if dry_run:
        return {
            "name": winner["name"],
            "pa_score": pa_score,
            "eval_score": eval_score,
            "v5_results": v5_results,
            "result": result,
        }

    # Insert new run and winner if PA score > 0
    if pa_score <= 0:
        log.info("resim_skipped_zero_score", name=winner["name"])
        return None

    with get_db() as db:
        run_id = str(uuid.uuid4())
        winner_id = str(uuid.uuid4())

        # Insert run
        db.execute(text("""
            INSERT INTO runs (
                id, strategy_type_id, instrument_id, parameters, parameter_hash,
                net_profit, sharpe_ratio, total_trades, win_rate,
                profit_factor, max_drawdown, avg_trade_value,
                optimization_score, optimization_mode,
                apex_potential_score,
                apex_phase1_pr90, apex_phase1_avg_days,
                apex_phase2_pr90, apex_phase2_avg_days,
                apex_phase3_pr365, apex_phase3_avg_days,
                contract_size,
                run_timestamp,
                backtest_start, backtest_end
            ) VALUES (
                :id, :strategy_type_id, :instrument_id, CAST(:parameters AS jsonb), :parameter_hash,
                :net_profit, :sharpe_ratio, :total_trades, :win_rate,
                :profit_factor, :max_drawdown, :avg_trade_value,
                :optimization_score, 'pa',
                :apex_potential_score,
                :apex_phase1_pr90, :apex_phase1_avg_days,
                :apex_phase2_pr90, :apex_phase2_avg_days,
                :apex_phase3_pr365, :apex_phase3_avg_days,
                1.0,
                NOW(),
                NOW() - INTERVAL '90 days', NOW()
            )
        """), {
            "id": run_id,
            "strategy_type_id": winner["strategy_type_id"],
            "instrument_id": winner["instrument_id"],
            "parameters": json.dumps(params),
            "parameter_hash": f"resim_{winner['id']}",
            "net_profit": result["net_profit"],
            "sharpe_ratio": result["sharpe_ratio"],
            "total_trades": result["total_trades"],
            "win_rate": result["win_rate"],
            "profit_factor": result.get("profit_factor", 0),
            "max_drawdown": result.get("max_drawdown", 0),
            "avg_trade_value": result.get("avg_trade_value", 0),
            "optimization_score": pa_score,
            "apex_potential_score": v5_results["pa"]["pa_score"],
            "apex_phase1_pr90": v5_results["eval"]["pass_rate_90d"],
            "apex_phase1_avg_days": v5_results["eval"]["avg_days_to_pass"],
            "apex_phase2_pr90": v5_results["pa"]["survival_rate_90d"],
            "apex_phase2_avg_days": v5_results["pa"]["avg_payout_cycles"],
            "apex_phase3_pr365": v5_results["pa"].get("survival_rate_365d", 0),
            "apex_phase3_avg_days": 0,
        })

        # Insert winner
        db.execute(text("""
            INSERT INTO winners (
                id, run_id, strategy_type_id, instrument_id,
                name, parameters, base_timeframe,
                status, winner_mode, refinement_status,
                apex_pass_rate, apex_phase, apex_potential_score,
                net_profit, sharpe_ratio,
                created_at, discovery_data_end
            ) VALUES (
                :id, :run_id, :strategy_type_id, :instrument_id,
                :name, CAST(:parameters AS jsonb), :base_timeframe,
                'discovered', 'pa', 'pending',
                :apex_pass_rate, :apex_phase, :apex_potential_score,
                :net_profit, :sharpe_ratio,
                -- #876: seed discovery_data_end = created_at so this out-of-band
                -- insert can edge-validate (mirrors save_winner's #869 seed);
                -- without it the winner gets a NULL boundary and never validates.
                NOW(), NOW()
            )
        """), {
            "id": winner_id,
            "run_id": run_id,
            "strategy_type_id": winner["strategy_type_id"],
            "instrument_id": winner["instrument_id"],
            "name": f"{winner['name']} (1.0x)",
            "parameters": json.dumps(params),
            "base_timeframe": winner.get("base_timeframe", "1m"),
            "apex_pass_rate": v5_results["eval"]["pass_rate_90d"],
            "apex_phase": settings.ralph_apex_account_size,
            "apex_potential_score": v5_results["pa"]["pa_score"],
            "net_profit": result["net_profit"],
            "sharpe_ratio": result["sharpe_ratio"],
        })

        db.commit()
        log.info("resim_winner_inserted",
                 name=f"{winner['name']} (1.0x)",
                 winner_id=winner_id,
                 pa_score=round(pa_score, 1))

    return {
        "name": winner["name"],
        "pa_score": pa_score,
        "eval_score": eval_score,
        "winner_id": winner_id,
    }


def main():
    parser = argparse.ArgumentParser(description="Re-simulate NG winners at 1.0 contracts")
    parser.add_argument("--dry-run", action="store_true", help="Don't insert, just show scores")
    parser.add_argument("--limit", type=int, default=50, help="Number of top winners to re-sim")
    args = parser.parse_args()

    log.info("resim_starting", limit=args.limit, dry_run=args.dry_run)

    # Get top fractional NG winners
    winners = get_top_ng_fractional_winners(limit=args.limit)
    log.info("found_candidates", count=len(winners))

    if not winners:
        log.info("no_candidates_found")
        return

    # Initialize engine (loads data, strategies, etc.)
    engine = RalphEngine(mode="pa")
    engine.load_from_database()

    results = []
    for i, winner in enumerate(winners):
        log.info("resim_progress", current=i + 1, total=len(winners), name=winner["name"])
        try:
            result = resim_winner(engine, winner, dry_run=args.dry_run)
            if result:
                results.append(result)
        except Exception as e:
            log.error("resim_failed", name=winner["name"], error=str(e))

    # Summary
    log.info("resim_complete",
             total_candidates=len(winners),
             successful=len(results),
             avg_pa_score=round(sum(r["pa_score"] for r in results) / len(results), 1) if results else 0)

    if args.dry_run:
        print("\n=== DRY RUN RESULTS ===")
        print(f"{'Name':<25} {'Orig CS':>8} {'Orig PA':>10} {'New PA @1.0':>12} {'Eval':>8}")
        print("-" * 70)
        for w, r in zip(winners[:len(results)], results):
            print(f"{r['name']:<25} {float(w['parameters'].get('contract_size', 1)):.1f}     "
                  f"{w['optimization_score']:>10.1f} {r['pa_score']:>12.1f} {r['eval_score']:>8.1f}")


if __name__ == "__main__":
    main()
