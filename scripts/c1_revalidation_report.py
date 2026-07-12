#!/usr/bin/env python3
"""Read-only C1 winner-inventory revalidation coverage report."""

import argparse
import json
import os
import statistics
import sys
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text

from src.database.connection import get_db


# PR #854 (commit a7a778c) — C1 causal-resample fix merged 2026-07-02T05:29Z.
# fresh_score_at at/after this instant was computed with the causal loader (honest ruler);
# earlier ones are look-ahead-inflated.
C1_FIX_TS = "2026-07-02 05:29:00"


def classify_revalidation(
    old_pf: Optional[float], new_pf: Optional[float], edge_pf_floor: float = 1.0
) -> str:
    """Classify a winner whose historical profit factors straddle the C1 fix."""
    if old_pf is None or new_pf is None:
        return "unknown"
    if old_pf >= edge_pf_floor and new_pf < edge_pf_floor:
        return "edge_lost"
    if old_pf >= edge_pf_floor and new_pf >= edge_pf_floor:
        return "still_edge"
    if old_pf < edge_pf_floor and new_pf < edge_pf_floor:
        return "still_dead"
    return "revived"


def weekly_trade_rate(total_trades: Optional[int], data_days: Optional[int]) -> Optional[float]:
    """Return a seven-day-equivalent trade rate, or None for an invalid window."""
    if total_trades is None or data_days is None or data_days <= 0:
        return None
    return total_trades / data_days * 7


def coverage_rollup(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """Sum coverage counts for all non-1m timeframe rows."""
    keys = ("total", "active", "ever_fresh", "fresh_post_c1", "stale_pre_c1")
    rollup = {key: 0 for key in keys}
    for row in rows:
        if row.get("base_timeframe") == "1m":
            continue
        for key in keys:
            rollup[key] += int(row.get(key) or 0)
    return rollup


def _as_dicts(result: Any) -> List[Dict[str, Any]]:
    """Convert SQLAlchemy mappings to ordinary dictionaries for printing and JSON."""
    return [dict(row) for row in result.mappings().all()]


def fetch_coverage(db: Any) -> List[Dict[str, Any]]:
    """Fetch per-timeframe inventory coverage using only a SELECT statement."""
    result = db.execute(text("""
        SELECT
            COALESCE(base_timeframe, 'unknown') AS base_timeframe,
            count(*) AS total,
            count(*) FILTER (WHERE status <> 'archived') AS active,
            count(*) FILTER (WHERE fresh_score_at IS NOT NULL) AS ever_fresh,
            count(*) FILTER (
                WHERE status <> 'archived'
                  AND fresh_score_at >= CAST(:c1 AS timestamp)
            ) AS fresh_post_c1,
            count(*) FILTER (
                WHERE status <> 'archived'
                  AND fresh_score_at < CAST(:c1 AS timestamp)
            ) AS stale_pre_c1
        FROM winners
        GROUP BY COALESCE(base_timeframe, 'unknown')
        ORDER BY COALESCE(base_timeframe, 'unknown')
    """), {"c1": C1_FIX_TS})
    return _as_dicts(result)


def fetch_dual_score_rows(db: Any) -> List[Dict[str, Any]]:
    """Fetch latest pre- and post-C1 score-history rows for active non-1m winners."""
    result = db.execute(text("""
        SELECT w.id AS winner_id, before_history.profit_factor AS old_profit_factor,
               after_history.profit_factor AS new_profit_factor
        FROM winners w
        JOIN LATERAL (
            SELECT profit_factor
            FROM winner_score_history
            WHERE winner_id = w.id AND computed_at < CAST(:c1 AS timestamp)
            ORDER BY computed_at DESC
            LIMIT 1
        ) before_history ON true
        JOIN LATERAL (
            SELECT profit_factor
            FROM winner_score_history
            WHERE winner_id = w.id AND computed_at >= CAST(:c1 AS timestamp)
            ORDER BY computed_at DESC
            LIMIT 1
        ) after_history ON true
        WHERE w.status <> 'archived'
          AND COALESCE(w.base_timeframe, 'unknown') <> '1m'
    """), {"c1": C1_FIX_TS})
    return _as_dicts(result)


def fetch_post_c1_trade_rates(db: Any) -> List[Optional[float]]:
    """Return each active non-1m winner's latest post-C1 weekly backtest rate."""
    result = db.execute(text("""
        SELECT w.id AS winner_id, latest.total_trades, latest.data_days
        FROM winners w
        JOIN LATERAL (
            SELECT total_trades, data_days
            FROM winner_score_history
            WHERE winner_id = w.id AND computed_at >= CAST(:c1 AS timestamp)
            ORDER BY computed_at DESC
            LIMIT 1
        ) latest ON true
        WHERE w.status <> 'archived'
          AND COALESCE(w.base_timeframe, 'unknown') <> '1m'
    """), {"c1": C1_FIX_TS})
    rates = []
    for row in _as_dicts(result):
        rate = weekly_trade_rate(row["total_trades"], row["data_days"])
        if rate is None:
            print("[backtest weekly rate unavailable: "
                  f"winner={row['winner_id']} has missing total_trades or data_days <= 0]")
        else:
            rates.append(rate)
    return rates


def fetch_live_actual_weekly_rate(db: Any) -> Dict[str, Any]:
    """Per-seat live round-trip trade rate (trailing 90d), comparable in grain to the
    per-winner backtest rate.

    A "trade" is ONE ``live_positions`` round-trip (a strategy entering and exiting),
    NOT a fill leg — so this matches the backtest ``total_trades`` unit. Counting is
    per enabled non-1m seat, then aggregated (median/mean) across seats, so the
    resulting ``backtest_median / live_median`` ratio is a like-for-like per-strategy
    comparison. (An earlier version summed fleet-wide fill legs and divided by weeks,
    which mixed grain and unit and produced a meaningless ratio.) An unavailable
    source never aborts the report."""
    probes = [
        ("live_positions", text("""
            SELECT lp.live_strategy_id AS seat, count(*) AS trades
            FROM live_positions lp
            JOIN live_strategies ls ON ls.id = lp.live_strategy_id
            JOIN winners w ON w.id = ls.winner_id
            WHERE lp.opened_at >= CURRENT_TIMESTAMP - INTERVAL '90 days'
              AND ls.is_enabled = true
              AND w.status <> 'archived'
              AND COALESCE(w.base_timeframe, 'unknown') <> '1m'
            GROUP BY lp.live_strategy_id
        """)),
        ("nt_executions", text("""
            SELECT lp.live_strategy_id AS seat, count(DISTINCT lp.id) AS trades
            FROM nt_executions ne
            JOIN live_positions lp ON lp.id = ne.matched_position_id
            JOIN live_strategies ls ON ls.id = lp.live_strategy_id
            JOIN winners w ON w.id = ls.winner_id
            WHERE ne.received_at >= CURRENT_TIMESTAMP - INTERVAL '90 days'
              AND ls.is_enabled = true
              AND w.status <> 'archived'
              AND COALESCE(w.base_timeframe, 'unknown') <> '1m'
            GROUP BY lp.live_strategy_id
        """)),
    ]
    errors = []
    for source, query in probes:
        try:
            exists = db.execute(
                text("SELECT to_regclass(:table_name)"), {"table_name": source}
            ).scalar_one()
            if exists is None:
                errors.append(f"{source}: missing table")
                print(f"[live actual probe unavailable: {source} (missing table)]")
                continue
            rows = db.execute(query).fetchall()
            per_seat_rates = [int(r[1]) / 90 * 7 for r in rows if r[1] is not None]
            if not per_seat_rates:
                errors.append(f"{source}: no rows in window")
                continue
            return {
                "status": "AVAILABLE",
                "source": source,
                "grain": "per_seat_round_trip",
                "n_seats": len(per_seat_rates),
                "weekly_rate": statistics.median(per_seat_rates),
                "mean_per_seat": statistics.mean(per_seat_rates),
            }
        except Exception as exc:
            errors.append(f"{source}: {exc.__class__.__name__}")
            print(f"[live actual probe unavailable: {source} ({exc.__class__.__name__})]")
            db.rollback()
    return {"status": "UNAVAILABLE", "source": None, "weekly_rate": None, "errors": errors}


def _coverage_percentage(rollup: Dict[str, int]) -> Optional[float]:
    active = rollup["active"]
    return rollup["fresh_post_c1"] / active * 100 if active else None


def print_report(report: Dict[str, Any]) -> None:
    """Print a compact human-readable rendering of the JSON report payload."""
    print("C1 WINNER INVENTORY REVALIDATION REPORT")
    print(f"C1 causal fix timestamp: {C1_FIX_TS}")
    print("\nCoverage by base timeframe")
    print("timeframe total active ever_fresh post_c1 stale_pre_c1 pct_covered")
    for row in report["coverage"]["by_timeframe"]:
        active = row["active"]
        pct = row["fresh_post_c1"] / active * 100 if active else None
        pct_display = f"{pct:.1f}%" if pct is not None else "N/A"
        print(f"{row['base_timeframe']:>9} {row['total']:>5} {active:>6} "
              f"{row['ever_fresh']:>10} {row['fresh_post_c1']:>7} "
              f"{row['stale_pre_c1']:>12} {pct_display:>12}")
    rollup = report["coverage"]["non_1m_rollup"]
    print("NON-1M    " + json.dumps(rollup, sort_keys=True) +
          f" pct_covered={report['coverage']['non_1m_pct_covered']}")

    attribution = report["dual_score_attribution"]
    print("\nDual-score attribution")
    print(f"re-scored across boundary: {attribution['total']}")
    print(json.dumps(attribution["counts"], sort_keys=True))

    rates = report["weekly_trade_rates"]
    print("\nExpected-vs-actual weekly trade rate")
    print(f"backtest mean={rates['backtest_mean']} median={rates['backtest_median']} "
          f"n={rates['backtest_winners']}")
    if rates["live_actual"]["status"] == "AVAILABLE":
        la = rates["live_actual"]
        print(f"live actual median={la['weekly_rate']} mean={la.get('mean_per_seat')} "
              f"per-seat (n_seats={la.get('n_seats')}) source={la['source']} "
              f"grain={la.get('grain')}")
        print(f"backtest_ewt/live_actual_ewt (median/median) = {rates['ratio']}")
        if rates["ratio"] is None:
            print("[ewt ratio unavailable: no valid backtest rate or live actual rate is zero]")
    else:
        print("live_actual = UNAVAILABLE")


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only C1 winner revalidation report")
    parser.add_argument("--json-out", default=None, help="Optional JSON output path")
    parser.add_argument("--edge-pf-floor", type=float, default=1.0,
                        help="Profit-factor floor used for dual-score attribution")
    args = parser.parse_args()

    with get_db() as db:
        coverage_rows = fetch_coverage(db)
        dual_rows = fetch_dual_score_rows(db)
        rates = fetch_post_c1_trade_rates(db)
        live_actual = fetch_live_actual_weekly_rate(db)

    attribution_counts = {key: 0 for key in
                          ("edge_lost", "still_edge", "still_dead", "revived", "unknown")}
    for row in dual_rows:
        classification = classify_revalidation(
            row["old_profit_factor"], row["new_profit_factor"], args.edge_pf_floor
        )
        if classification == "unknown":
            print(f"[dual-score attribution unknown: winner={row['winner_id']} has NULL profit_factor]")
        attribution_counts[classification] += 1

    non_1m = coverage_rollup(coverage_rows)
    backtest_mean = statistics.mean(rates) if rates else None
    backtest_median = statistics.median(rates) if rates else None
    if not rates:
        print("[backtest weekly rate unavailable: no post-C1 rows have data_days > 0]")
    live_rate = live_actual["weekly_rate"]
    # median/median keeps grain consistent: per-winner backtest vs per-seat live.
    ratio = backtest_median / live_rate if backtest_median is not None and live_rate else None
    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "c1_fix_ts": C1_FIX_TS,
        "edge_pf_floor": args.edge_pf_floor,
        "coverage": {
            "by_timeframe": coverage_rows,
            "non_1m_rollup": non_1m,
            "non_1m_pct_covered": _coverage_percentage(non_1m),
        },
        "dual_score_attribution": {"total": len(dual_rows), "counts": attribution_counts},
        "weekly_trade_rates": {
            "backtest_winners": len(rates),
            "backtest_mean": backtest_mean,
            "backtest_median": backtest_median,
            "live_actual": live_actual,
            "ratio": ratio,
        },
    }
    output_path = args.json_out or os.path.join(
        "/tmp", f"c1_revalidation_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    print_report(report)
    with open(output_path, "w", encoding="utf-8") as output_file:
        json.dump(report, output_file, indent=2, sort_keys=True)
    print(f"\nJSON written to {output_path}")


if __name__ == "__main__":
    main()
