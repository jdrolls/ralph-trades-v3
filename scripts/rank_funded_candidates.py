#!/usr/bin/env python3
"""Print consistency-aware funded-seat candidates and rank-shift evidence.

This script is read-only: it selects score-version-6+ firm scores and never
inserts, updates, or deletes database rows.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text

from src.database.connection import get_db


_CANDIDATES_CTE = """
    WITH candidates AS (
        SELECT
            wfs.winner_id,
            w.name,
            st.name AS strategy_type,
            w.instrument_id AS instrument,
            wfs.pa_net_received_cash AS pa_score,
            wfs.pa_survival_rate,
            wfs.pa_avg_extracted,
            wfs.pa_avg_cycles,
            wfs.pa_consistency_violation_rate,
            (COALESCE(wfs.pa_survival_rate, 0.0)
             * COALESCE(wfs.pa_avg_extracted, 0.0)) AS old_score
        FROM winner_firm_scores_current wfs
        JOIN winners w ON w.id = wfs.winner_id
        LEFT JOIN strategy_types st ON st.id = w.strategy_type_id
        WHERE wfs.firm = :firm
          AND wfs.contract_compatible = true
          AND wfs.error_message IS NULL
          AND w.winner_mode = 'pa'
          AND wfs.economic_optimization_mode = w.winner_mode
          AND wfs.score_version >= 6
          AND COALESCE(wfs.pa_survival_rate, 0.0) >= :min_survival
          AND (:account_size IS NULL OR wfs.account_size = :account_size)
          AND (
              :firm != 'bulenox'
              OR wfs.news_safe IS NULL
              OR wfs.news_safe = true
          )
    ), ranked AS (
        SELECT
            *,
            ROW_NUMBER() OVER (
                ORDER BY pa_score DESC NULLS LAST, winner_id
            ) AS rank_new,
            ROW_NUMBER() OVER (
                ORDER BY old_score DESC NULLS LAST, winner_id
            ) AS rank_old
        FROM candidates
    )
"""

RANKED_CANDIDATES_SQL = text(
    _CANDIDATES_CTE
    + """
    SELECT *
    FROM ranked
    ORDER BY pa_score DESC NULLS LAST, winner_id
    LIMIT :limit
    """
)

DEMOTIONS_SQL = text(
    _CANDIDATES_CTE
    + """
    SELECT *
    FROM ranked
    WHERE rank_old - rank_new <= -10
    ORDER BY rank_old - rank_new ASC, pa_consistency_violation_rate DESC NULLS LAST,
             winner_id
    LIMIT :limit
    """
)


def _format(value, precision: int = 2) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, float):
        return f"{value:.{precision}f}"
    return str(value)


def _print_table(rows) -> None:
    headers = [
        "rank_new",
        "winner_id",
        "name",
        "strategy_type",
        "instrument",
        "pa_score",
        "old_score",
        "pa_avg_cycles",
        "pa_consistency_violation_rate",
        "rank_old",
    ]
    rendered = []
    for row in rows:
        record = dict(row._mapping)
        rendered.append(
            [
                str(record["rank_new"]),
                str(record["winner_id"]),
                _format(record["name"]),
                _format(record["strategy_type"]),
                _format(record["instrument"]),
                _format(record["pa_score"]),
                _format(record["old_score"]),
                _format(record["pa_avg_cycles"]),
                _format(record["pa_consistency_violation_rate"], 4),
                str(record["rank_old"]),
            ]
        )

    widths = [len(header) for header in headers]
    for values in rendered:
        for index, value in enumerate(values):
            widths[index] = max(widths[index], len(value))

    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for values in rendered:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(values)))


def _print_demotions(rows) -> None:
    print("\nDEMOTIONS")
    if not rows:
        print("No candidates were demoted by 10 or more places.")
        return

    headers = ["winner_id", "rank_old", "rank_new", "rank_shift", "violation_rate"]
    rendered = []
    for row in rows:
        record = dict(row._mapping)
        rank_shift = record["rank_old"] - record["rank_new"]
        rendered.append(
            [
                str(record["winner_id"]),
                str(record["rank_old"]),
                str(record["rank_new"]),
                str(rank_shift),
                _format(record["pa_consistency_violation_rate"], 4),
            ]
        )

    widths = [len(header) for header in headers]
    for values in rendered:
        for index, value in enumerate(values):
            widths[index] = max(widths[index], len(value))
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for values in rendered:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(values)))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rank funded-seat candidates using consistency-aware PA scores"
    )
    parser.add_argument("--firm", required=True, help="Firm name, for example bulenox")
    parser.add_argument(
        "--account-size", type=int, default=None, help="Optional account-size filter"
    )
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--min-survival", type=float, default=0.0)
    args = parser.parse_args()

    if args.limit <= 0:
        parser.error("--limit must be positive")
    if args.min_survival < 0.0:
        parser.error("--min-survival must be non-negative")

    params = {
        "firm": args.firm.lower(),
        "account_size": args.account_size,
        "limit": args.limit,
        "min_survival": args.min_survival,
    }
    with get_db() as db:
        rows = db.execute(RANKED_CANDIDATES_SQL, params).fetchall()
        demotions = db.execute(DEMOTIONS_SQL, params).fetchall()

    if not rows:
        print("no rows at score_version >= 6 yet — run the firm scorer first")
        return 0

    _print_table(rows)
    _print_demotions(demotions)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
