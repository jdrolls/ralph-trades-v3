"""
Winner Re-Evaluation Pipeline

Daily re-backtest of all live-enabled winners against latest data.
Compares current metrics to original and flags degradation.
"""

import asyncio
import logging
from datetime import datetime, date

from sqlalchemy import text

from src.config import get_settings
from src.database.connection import get_db
from src.monitoring.degradation import (
    check_degradation,
    DegradationThresholds,
)

log = logging.getLogger(__name__)


async def reeval_winner(winner_id: str, settings=None) -> dict:
    """Re-evaluate a single winner with latest data.

    Steps:
    1. Load winner's strategy, instrument, and parameters
    2. Load latest data (including recent bars)
    3. Re-run backtest with exact parameters
    4. Re-run Apex simulation
    5. Compare to original metrics
    6. Store results in winner_performance table
    """
    settings = settings or get_settings()

    with get_db() as db:
        winner = db.execute(
            text("""
                SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
                       w.net_profit, w.sharpe_ratio, w.apex_potential_score,
                       w.base_timeframe, w.contract_size,
                       r.max_drawdown, r.win_rate, r.profit_factor, r.total_trades,
                       r.apex_phase1_pr90, r.apex_phase2_pr90, r.apex_phase3_pr365,
                       r.optimization_score
                FROM winners w
                JOIN runs r ON r.id = w.run_id
                WHERE w.id = :wid
            """),
            {"wid": winner_id},
        ).fetchone()

    if not winner:
        return {"error": f"Winner {winner_id} not found"}

    # Re-run backtest with current data
    from src.strategies import STRATEGY_REGISTRY
    from src.data.loader import DataLoader

    strategy = STRATEGY_REGISTRY.get(winner.strategy_type_id)
    if not strategy:
        return {"error": f"Strategy {winner.strategy_type_id} not registered"}

    loader = DataLoader()
    timeframe = winner.base_timeframe or "1m"

    try:
        if hasattr(strategy, "required_timeframes") and len(
            strategy.required_timeframes
        ) > 1:
            data = loader.load_multi_timeframe(
                winner.instrument_id, strategy.required_timeframes
            )
        else:
            data = loader.load(winner.instrument_id, timeframe)
    except Exception as e:
        return {"error": f"Data load failed: {e}"}

    if data is None or (hasattr(data, "empty") and data.empty):
        return {"error": "No data available"}

    # Generate signals
    params = winner.parameters or {}
    try:
        signals = strategy.generate_signals(data, params)
    except Exception as e:
        return {"error": f"Signal generation failed: {e}"}

    # Run backtest
    from src.backtest.vectorized import run_backtest

    try:
        bt_result = run_backtest(
            data if not isinstance(data, dict) else data.get(timeframe, data),
            signals,
            params,
            winner.instrument_id,
            contract_size=winner.contract_size or 1.0,
        )
    except Exception as e:
        return {"error": f"Backtest failed: {e}"}

    # Run Apex simulation
    from src.core.apex import run_apex_simulation

    try:
        apex_result = run_apex_simulation(
            bt_result.get("trades", []),
            winner.instrument_id,
        )
    except Exception as e:
        apex_result = {}

    # Compute current metrics
    current = {
        "net_profit": bt_result.get("net_profit", 0),
        "sharpe_ratio": bt_result.get("sharpe_ratio", 0),
        "max_drawdown": bt_result.get("max_drawdown", 0),
        "win_rate": bt_result.get("win_rate", 0),
        "profit_factor": bt_result.get("profit_factor", 0),
        "total_trades": bt_result.get("total_trades", 0),
        "apex_score": apex_result.get("optimization_score", 0),
        "p1_pass_rate": apex_result.get("phase1_pr90", 0),
        "p2_pass_rate": apex_result.get("phase2_pr90", 0),
        "p3_pass_rate": apex_result.get("phase3_pr365", 0),
    }

    # Original metrics
    original = {
        "net_profit": float(winner.net_profit or 0),
        "sharpe_ratio": float(winner.sharpe_ratio or 0),
        "max_drawdown": float(winner.max_drawdown or 0),
        "win_rate": float(winner.win_rate or 0),
        "apex_score": float(winner.optimization_score or 0),
    }

    # Check degradation
    degradation = check_degradation(original, current)

    # Store in winner_performance table
    today = date.today()
    with get_db() as db:
        db.execute(
            text("""
                INSERT INTO winner_performance
                (winner_id, eval_date,
                 current_net_profit, current_sharpe, current_profit_factor,
                 current_max_drawdown, current_win_rate, current_total_trades,
                 current_p1_pass_rate, current_p2_pass_rate, current_p3_pass_rate,
                 current_apex_score,
                 profit_delta, sharpe_delta, apex_score_delta,
                 degradation_flag, degradation_reason)
                VALUES
                (:wid, :date,
                 :np, :sr, :pf, :mdd, :wr, :tt,
                 :p1, :p2, :p3, :apex,
                 :pd, :sd, :ad,
                 :flag, :reason)
                ON CONFLICT (winner_id, eval_date) DO UPDATE SET
                    current_net_profit = EXCLUDED.current_net_profit,
                    current_sharpe = EXCLUDED.current_sharpe,
                    current_profit_factor = EXCLUDED.current_profit_factor,
                    current_max_drawdown = EXCLUDED.current_max_drawdown,
                    current_win_rate = EXCLUDED.current_win_rate,
                    current_total_trades = EXCLUDED.current_total_trades,
                    current_p1_pass_rate = EXCLUDED.current_p1_pass_rate,
                    current_p2_pass_rate = EXCLUDED.current_p2_pass_rate,
                    current_p3_pass_rate = EXCLUDED.current_p3_pass_rate,
                    current_apex_score = EXCLUDED.current_apex_score,
                    profit_delta = EXCLUDED.profit_delta,
                    sharpe_delta = EXCLUDED.sharpe_delta,
                    apex_score_delta = EXCLUDED.apex_score_delta,
                    degradation_flag = EXCLUDED.degradation_flag,
                    degradation_reason = EXCLUDED.degradation_reason
            """),
            {
                "wid": winner_id,
                "date": today,
                "np": current["net_profit"],
                "sr": current["sharpe_ratio"],
                "pf": current["profit_factor"],
                "mdd": current["max_drawdown"],
                "wr": current["win_rate"],
                "tt": current["total_trades"],
                "p1": current["p1_pass_rate"],
                "p2": current["p2_pass_rate"],
                "p3": current["p3_pass_rate"],
                "apex": current["apex_score"],
                "pd": current["net_profit"] - original["net_profit"],
                "sd": current["sharpe_ratio"] - original["sharpe_ratio"],
                "ad": current["apex_score"] - original["apex_score"],
                "flag": degradation.is_degraded,
                "reason": "; ".join(degradation.reasons) if degradation.reasons else None,
            },
        )

    log.info(
        "winner_reeval_complete: winner_id=%s degraded=%s reasons=%s",
        winner_id, degradation.is_degraded,
        degradation.reasons if degradation.is_degraded else None,
    )

    return {
        "winner_id": winner_id,
        "current": current,
        "original": original,
        "degradation": {
            "is_degraded": degradation.is_degraded,
            "reasons": degradation.reasons,
            "metrics": degradation.metrics,
        },
    }


async def run_daily_reeval() -> dict:
    """Re-evaluate all live-enabled winners."""
    with get_db() as db:
        winners = db.execute(
            text("""
                SELECT DISTINCT w.id
                FROM winners w
                WHERE w.live_enabled = TRUE
                   OR w.id IN (SELECT winner_id FROM live_strategies WHERE is_enabled = TRUE)
            """)
        ).fetchall()

    winner_ids = [str(row.id) for row in winners]

    log.info("daily_reeval_starting: winners=%d", len(winner_ids))

    results = {}
    degraded = []

    for wid in winner_ids:
        result = await reeval_winner(wid)
        results[wid] = result
        if result.get("degradation", {}).get("is_degraded"):
            degraded.append(wid)

    summary = {
        "total": len(winner_ids),
        "evaluated": len(results),
        "degraded": len(degraded),
        "degraded_ids": degraded,
        "timestamp": datetime.utcnow().isoformat(),
    }

    log.info(
        "daily_reeval_complete: total=%d degraded=%d",
        summary["total"], summary["degraded"],
    )

    # Issue #838 (H12): close the live->discovery loop. Now that today's
    # degradation verdicts are written, feed them back into the bandit priors.
    # Best-effort: a feedback failure must never sink the re-eval run.
    try:
        from src.jobs.live_feedback import apply_live_feedback

        feedback = apply_live_feedback()
        summary["live_feedback"] = feedback
        log.info(
            "daily_reeval_live_feedback: applied=%s unmapped=%s",
            feedback.get("applied"), feedback.get("skipped_unmapped"),
        )
    except Exception as e:  # noqa: BLE001
        log.error("daily_reeval_live_feedback_error: %s", e)
        summary["live_feedback"] = {"error": str(e)}

    return summary


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Ralph V4 Winner Re-Evaluation")
    parser.add_argument("--winner-id", help="Re-evaluate a specific winner")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.winner_id:
        result = asyncio.run(reeval_winner(args.winner_id))
    else:
        result = asyncio.run(run_daily_reeval())

    print(result)


if __name__ == "__main__":
    main()
