#!/usr/bin/env python3
"""Attended, immutable evaluation replay publisher (#1926).

The default operation is a reviewable dry run.  ``--publish`` is an explicit
operator action and is intentionally never scheduled by this module.  The
driver only writes the append-only economic evidence tables; it never updates
winner, run, live-seat, or legacy firm-score rows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))

from sqlalchemy import text

from src.core.apex import (
    _bounded_start_indices, _equity_paths_for_simulation,
    _transaction_costs_for_eval,
)
from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
from src.core.firm_configs import (
    FIRM_ECONOMIC_EVALUATION_VERSION, FIRM_SCORE_EPOCH,
    FIRM_SIMULATION_CONTRACT_VERSION,
    score_winner_all_firms_batched,
)
from src.core.pa_lifecycle import TradePath
from src.database.connection import get_db

OBJECTIVE = "purchased-eval:net_received_cash:v1"
MODEL_VERSION = "apex-evaluation-cash-v1"
PRODUCT_RULE_VERSION = "apex-50k-intraday-tradovate-eval-2026-09-15-v1"
PRODUCT = "evaluation"
PLAN = "50k-trailing-intraday"
FIRM = "apex"
DEFAULT_HORIZON = 90


@dataclass(frozen=True)
class PurchaseContext:
    platform: str
    economic_context: str
    evaluation_fee: float
    activation_fee: float
    horizon_days: int = DEFAULT_HORIZON

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "PurchaseContext":
        required = ("platform", "economic_context", "evaluation_fee", "activation_fee")
        missing = [key for key in required if key not in raw]
        if missing:
            raise ValueError("purchase context missing: " + ", ".join(missing))
        platform = str(raw["platform"]).strip().lower()
        context = str(raw["economic_context"]).strip().lower()
        if platform != "tradovate":
            raise ValueError("only the verified Tradovate evaluation contract is supported")
        if context != "purchased_untouched":
            raise ValueError("evaluation publication requires economic_context=purchased_untouched")
        fee = float(raw["evaluation_fee"])
        activation = float(raw["activation_fee"])
        horizon = int(raw.get("horizon_days", DEFAULT_HORIZON))
        if fee < 0 or activation < 0 or horizon <= 0:
            raise ValueError("fees must be non-negative and horizon_days positive")
        return cls(platform, context, fee, activation, horizon)


def source_revision() -> str:
    configured = os.environ.get("RALPH_CODE_REVISION", "").strip()
    if configured:
        return configured
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True, check=False, timeout=10)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("cannot establish immutable source revision")
    return result.stdout.strip()


def inventory_query() -> str:
    """Full inventory query.  Mode is joined and filtered explicitly."""
    return """
      SELECT w.id::text AS winner_id, w.run_id::text AS run_id,
             w.strategy_type_id, w.instrument_id, w.parameters,
             w.winner_mode, w.status, w.edge_status, w.edge_validated_at,
             w.edge_gate_version, w.edge_fill_model, w.edge_oos_start,
             w.edge_oos_end, r.optimization_mode, r.dataset_hash,
             r.dataset_manifest, r.provenance, r.code_revision,
             r.fill_model_version, r.rule_version, r.parameters AS run_parameters
        FROM winners w
        LEFT JOIN runs r ON r.id = w.run_id
                         AND r.optimization_mode = w.winner_mode
       ORDER BY w.id
    """


def _mapping(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value)


def classify_inventory(rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict], list[dict]]:
    """Return all eligible rows and explicit exclusion records."""
    eligible: list[dict] = []
    excluded: list[dict] = []
    for row in rows:
        reasons: list[str] = []
        mode = row.get("winner_mode")
        if row.get("status") == "archived": reasons.append("archived")
        if mode not in {"eval", "pa"}: reasons.append("missing_or_invalid_winner_mode")
        if row.get("optimization_mode") != mode: reasons.append("run_mode_mismatch_or_missing")
        if row.get("edge_status") != "edge_validated" or not row.get("edge_validated_at"):
            reasons.append("missing_current_edge_validation")
        if not _mapping(row.get("parameters")):
            reasons.append("missing_or_invalid_winner_parameters")
        if not row.get("dataset_hash") or not _mapping(row.get("provenance")):
            reasons.append("missing_dataset_or_provenance")
        if not row.get("instrument_id") or not row.get("strategy_type_id"):
            reasons.append("missing_strategy_or_instrument")
        if reasons:
            excluded.append({"winner_id": row.get("winner_id"), "reasons": reasons})
        else:
            eligible.append(dict(row))
    return eligible, excluded


def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"): return value.isoformat()
    if hasattr(value, "item"): return value.item()
    if isinstance(value, Mapping): return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [_jsonable(v) for v in value]
    return value


def source_snapshot_hash(*, winner: Mapping[str, Any], replay: Mapping[str, Any], context: PurchaseContext) -> str:
    payload = {
        "winner_id": winner["winner_id"], "run_id": winner["run_id"],
        "winner_mode": winner["winner_mode"], "dataset_provenance": replay["dataset_provenance"],
        "execution_contract": replay["backtest_execution_contract"],
        "parameters": replay["parameters"], "product": PRODUCT, "plan": PLAN,
        "context": _jsonable(context.__dict__), "source_revision": source_revision(),
    }
    return hashlib.sha256(json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _trade_paths(trades_df, expected_contract: Mapping[str, Any], calendar_id: str) -> tuple[tuple[TradePath, ...], Any, Any, Any]:
    """Convert only independently verified backtest paths to lifecycle rows."""
    import numpy as np
    import pandas as pd
    frame = trades_df.copy().sort_values("CloseTime", kind="stable")
    frame["CloseTime"] = pd.to_datetime(frame["CloseTime"], utc=True)
    from src.utils.trading_calendar import trading_session_ordinals
    dates = trading_session_ordinals(frame["CloseTime"], calendar_id=calendar_id)
    profits = frame["Profit"].to_numpy(dtype=np.float64)
    costs = _transaction_costs_for_eval(frame)
    if costs is None: raise ValueError("backtest has no verified transaction costs")
    values, offsets, verified = _equity_paths_for_simulation(frame, expected_contract)
    if not verified: raise ValueError("backtest has no independently verified equity paths")
    paths = tuple(TradePath(int(dates[i]), float(profits[i]),
                            tuple(float(v) for v in values[offsets[i]:offsets[i + 1]]),
                            float(costs[i])) for i in range(len(frame)))
    starts, _censored, mask = _bounded_start_indices(
        dates, np.unique(dates), int(dates.max()), DEFAULT_HORIZON
    )
    return paths, starts, mask, dates


def replay_winner(winner: Mapping[str, Any], context: PurchaseContext) -> dict[str, Any]:
    pairs = [(FIRM, 50000)]
    row = (winner["strategy_type_id"], winner["instrument_id"], winner["parameters"],
           winner.get("apex_potential_score", 0), winner["winner_mode"])
    result = score_winner_all_firms_batched(winner["winner_id"], pairs, row, backtest_only=True)
    replay = result.get("__backtest__")
    if not replay: raise RuntimeError("corrected backtest did not return __backtest__")
    if replay.get("data_end_day") is None:
        raise RuntimeError("corrected replay missing required data_end_day")
    evaluation_config, funded_contract = purchased_apex_50k_contracts(
        float(replay["strategy_contracts"]), platform=context.platform
    )
    # The standalone publisher uses one verified trade path for both stages;
    # evaluation_lifecycle owns the explicit purchase/activation cash ledger.
    paths, starts, mask, dates = _trade_paths(
        replay["trades"], replay["equity_path_contract"], evaluation_config.session_calendar_id
    )
    batch = evaluate_fresh_attempt_batch(
        paths, starts, mask, evaluation_config, paths, funded_contract,
        evaluation_fee=context.evaluation_fee, activation_fee=context.activation_fee,
        evaluation_rule_version=PRODUCT_RULE_VERSION,
        evidence=tuple(evaluation_config.evidence), horizon_days=30,
        cash_horizon_days=context.horizon_days, economic_context=context.economic_context,
        strategy_identity=f"winner:{winner['winner_id']};contracts:{replay['strategy_contracts']}",
        funded_config=evaluation_config, data_end_day=int(replay["data_end_day"]),
    )
    result = batch.to_dict()
    result.update({"winner_id": winner["winner_id"], "run_id": winner["run_id"],
                   "winner_mode": winner["winner_mode"], "firm": FIRM,
                   "account_size": 50000, "product": PRODUCT, "plan": PLAN,
                   "horizon_days": context.horizon_days,
                   "dataset_provenance": replay["dataset_provenance"],
                   "data_end_timestamp": replay["data_end_timestamp"],
                   "source_snapshot_hash": source_snapshot_hash(winner=winner, replay=replay, context=context)})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context-json", required=True, help="Purchased product context JSON file")
    parser.add_argument("--output", default="evaluation-publisher-review.json")
    parser.add_argument("--publish", action="store_true", help="Explicitly write append-only evidence")
    args = parser.parse_args()
    context = PurchaseContext.from_mapping(json.loads(Path(args.context_json).read_text()))
    with get_db() as db:
        rows = [dict(row._mapping) for row in db.execute(text(inventory_query())).fetchall()]
    eligible, excluded = classify_inventory(rows)
    report: dict[str, Any] = {"phase": "capture", "source_revision": source_revision(),
                              "inventory_count": len(rows), "eligible_count": len(eligible),
                              "excluded_count": len(excluded), "excluded": excluded, "replays": []}
    for winner in eligible:
        report["replays"].append(replay_winner(winner, context))
    Path(args.output).write_text(json.dumps(_jsonable(report), indent=2, sort_keys=True) + "\n")
    if args.publish:
        raise RuntimeError("publication requires the API agent's final immutable writer signature")
    print(json.dumps({"output": args.output, "inventory": len(rows), "eligible": len(eligible),
                      "excluded": len(excluded), "published": False}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
