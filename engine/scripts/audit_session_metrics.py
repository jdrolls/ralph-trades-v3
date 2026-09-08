#!/usr/bin/env python3
"""Read-only offline comparison of legacy trade metrics and session-return-v2."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.session_metrics import DEFAULT_CAPITAL_DENOMINATOR, calculate_session_metrics


def legacy_metrics(trades: pd.DataFrame) -> dict[str, float]:
    """Reproduce the previous trade-level market-edge formulas for comparison."""
    profits = pd.to_numeric(trades["Profit"], errors="coerce").to_numpy(dtype=float)
    if len(profits) == 0 or not np.all(np.isfinite(profits)):
        return {"sharpe": 0.0, "sortino": 0.0, "max_drawdown_pct": 0.0}
    standard_deviation = float(np.std(profits, ddof=0))
    sharpe = float(np.mean(profits) / standard_deviation * np.sqrt(252)) if standard_deviation else 0.0
    downside = profits[profits < 0]
    downside_deviation = float(np.std(downside, ddof=0)) if len(downside) else 0.0
    sortino = float(np.mean(profits) / downside_deviation * np.sqrt(252)) if downside_deviation else sharpe * 2.0
    cumulative = np.cumsum(profits)
    running_max = np.maximum.accumulate(cumulative)
    maximum_drawdown = float(np.max(running_max - cumulative)) if len(cumulative) else 0.0
    peak = float(np.max(running_max)) if len(running_max) else 0.0
    return {
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown_pct": maximum_drawdown / peak if peak > 0.0 else 1.0,
    }


def compare_payload(payload: dict[str, Any]) -> dict[str, Any]:
    capital = float(payload.get("capital_denominator", DEFAULT_CAPITAL_DENOMINATOR))
    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("input JSON must contain a candidates array")
    comparisons = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("trades"), list):
            raise ValueError("each candidate must contain a trades array")
        trades = pd.DataFrame(candidate["trades"])
        bars = candidate.get("evaluated_bars")
        evaluated_bars = pd.DataFrame(index=pd.to_datetime(bars, utc=True)) if isinstance(bars, list) else None
        legacy = legacy_metrics(trades)
        corrected = calculate_session_metrics(trades, evaluated_bars, capital)
        comparisons.append(
            {
                "candidate_id": str(candidate.get("candidate_id", candidate.get("name", "unnamed"))),
                "old_metrics": legacy,
                "new_metrics": {
                    key: corrected[key]
                    for key in (
                        "metric_version", "return_frequency", "annualization_frequency",
                        "capital_denominator", "status", "observation_count", "sharpe",
                        "sortino", "max_drawdown", "max_drawdown_pct",
                    )
                },
            }
        )
    old_rank = [item["candidate_id"] for item in sorted(comparisons, key=lambda item: item["old_metrics"]["sharpe"], reverse=True)]
    new_rank = [item["candidate_id"] for item in sorted(comparisons, key=lambda item: item["new_metrics"]["sharpe"], reverse=True)]
    return {
        "comparison_version": "session-return-comparison-v1",
        "input_source": "explicit_local_json",
        "candidate_count": len(comparisons),
        "comparisons": comparisons,
        "old_ranking": old_rank,
        "new_ranking": new_rank,
        "ranking_changed": old_rank != new_rank,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_json", type=Path)
    parser.add_argument("output_json", type=Path)
    arguments = parser.parse_args()
    payload = json.loads(arguments.input_json.read_text(encoding="utf-8"))
    result = compare_payload(payload)
    arguments.output_json.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
