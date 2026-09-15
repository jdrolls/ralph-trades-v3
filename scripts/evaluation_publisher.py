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
from dataclasses import asdict, replace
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
from src.core.apex_evaluation_product import purchased_apex_50k_contracts, RULE_SOURCES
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
    fee_plan: str
    evaluation_fee: float
    activation_fee: float
    horizon_days: int = DEFAULT_HORIZON

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "PurchaseContext":
        required = ("platform", "economic_context", "fee_plan", "evaluation_fee", "activation_fee")
        missing = [key for key in required if key not in raw]
        if missing:
            raise ValueError("purchase context missing: " + ", ".join(missing))
        platform = str(raw["platform"]).strip().lower()
        context = str(raw["economic_context"]).strip().lower()
        fee_plan = str(raw["fee_plan"]).strip().lower()
        if platform != "tradovate":
            raise ValueError("only the verified Tradovate evaluation contract is supported")
        if context != "purchased_untouched":
            raise ValueError("evaluation publication requires economic_context=purchased_untouched")
        if fee_plan not in {"standard", "no_activation_fee"}:
            raise ValueError("fee_plan must be standard or no_activation_fee")
        if any(isinstance(raw[key], bool) for key in ("evaluation_fee", "activation_fee")):
            raise ValueError("fees must be finite numeric values, not booleans")
        fee = float(raw["evaluation_fee"])
        activation = float(raw["activation_fee"])
        raw_horizon = raw.get("horizon_days", DEFAULT_HORIZON)
        if isinstance(raw_horizon, bool) or not isinstance(raw_horizon, int):
            raise ValueError("horizon_days must be an integer")
        horizon = int(raw_horizon)
        import math
        if not math.isfinite(fee) or not math.isfinite(activation) or fee < 0 or activation < 0 or horizon < 30:
            raise ValueError("fees must be non-negative and horizon_days positive")
        if fee_plan == "no_activation_fee" and activation != 0:
            raise ValueError("no_activation_fee requires activation_fee=0")
        return cls(platform, context, fee_plan, fee, activation, horizon)


def source_revision() -> str:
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
             w.edge_oos_end, w.best_session, w.apex_potential_score,
             r.optimization_mode, r.dataset_hash,
             r.dataset_manifest, r.provenance, r.code_revision, r.parameter_hash,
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


def _trade_paths(trades_df, expected_contract: Mapping[str, Any], calendar_id: str) -> tuple[tuple[TradePath, ...], Any, Any, Any, int, int]:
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
    end_day = int(dates.max())
    candidate_dates = np.unique(dates)
    candidate_dates = candidate_dates[candidate_dates >= end_day - 364]
    starts, censored, mask = _bounded_start_indices(
        dates, candidate_dates, end_day, DEFAULT_HORIZON
    )
    if not np.any(mask):
        raise ValueError("replay has no complete 90-day starts in the declared 365-day window")
    return paths, starts, mask, dates, end_day, int(censored)


def replay_winner(winner: Mapping[str, Any], context: PurchaseContext) -> dict[str, Any]:
    pairs = [(FIRM, 50000)]
    row = (winner["strategy_type_id"], winner["instrument_id"], winner["parameters"],
           winner.get("apex_potential_score", 0), winner["winner_mode"])
    result = score_winner_all_firms_batched(winner["winner_id"], pairs, row, backtest_only=True)
    replay = result.get("__backtest__")
    if not replay: raise RuntimeError("corrected backtest did not return __backtest__")
    evaluation_config, funded_contract = purchased_apex_50k_contracts(
        float(replay["strategy_contracts"]), platform=context.platform
    )
    funded_config = replace(
        evaluation_config,
        daily_loss_limit=1000.0,
        eval_max_contracts=evaluation_config.pa_max_contracts,
    )
    # The standalone publisher uses one verified trade path for both stages;
    # evaluation_lifecycle owns the explicit purchase/activation cash ledger.
    paths, starts, mask, dates, data_end_day, censored_count = _trade_paths(
        replay["trades"], replay["equity_path_contract"], evaluation_config.session_calendar_id
    )
    batch = evaluate_fresh_attempt_batch(
        paths, starts, mask, evaluation_config, paths, funded_contract,
        evaluation_fee=context.evaluation_fee, activation_fee=context.activation_fee,
        evaluation_rule_version=PRODUCT_RULE_VERSION,
        evidence=tuple(RULE_SOURCES), horizon_days=30,
        cash_horizon_days=context.horizon_days, economic_context=context.economic_context,
        strategy_identity=f"winner:{winner['winner_id']};contracts:{replay['strategy_contracts']}",
        funded_config=funded_config, data_end_day=data_end_day,
    )
    result = batch.to_dict()
    result["lifecycle_starts"] = [None if item is None else _jsonable(asdict(item)) for item in batch.attempts]
    result["recent_censored_count"] = censored_count
    result["fee_context"] = _jsonable(asdict(context))
    result.update({"winner_id": winner["winner_id"], "run_id": winner["run_id"],
                   "winner_mode": winner["winner_mode"], "firm": FIRM,
                   "account_size": 50000, "product": PRODUCT, "plan": PLAN,
                   "horizon_days": context.horizon_days,
                   "dataset_provenance": replay["dataset_provenance"],
                   "data_end_timestamp": replay["data_end_timestamp"],
                   "data_start_timestamp": (replay["dataset_provenance"] or {}).get("start"),
                   "data_end_day": data_end_day,
                   "parameters": replay["parameters"],
                   "parameter_hash": hashlib.sha256(json.dumps(
                       _jsonable(replay["parameters"]), sort_keys=True,
                       separators=(",", ":")
                   ).encode()).hexdigest(),
                   "best_session": winner.get("best_session"),
                   "strategy_contracts": replay["strategy_contracts"],
                   "backtest_execution_contract": replay["backtest_execution_contract"],
                   "source_commit": source_revision(),
                   "source_snapshot_hash": source_snapshot_hash(winner=winner, replay=replay, context=context)})
    return result


def _epoch_identity(replays: Sequence[Mapping[str, Any]]) -> tuple[str, str, str]:
    """Derive one immutable epoch snapshot from every replay cutoff/hash."""
    if not replays:
        raise ValueError("cannot publish an empty evaluation inventory")
    cutoffs = [str(item.get("data_end_timestamp") or "") for item in replays]
    if any(not value for value in cutoffs):
        raise ValueError("every replay requires its actual data_end_timestamp")
    payload = [{"winner_id": item["winner_id"], "source_snapshot_hash": item["source_snapshot_hash"],
                "data_end_timestamp": item["data_end_timestamp"]} for item in replays]
    digest = hashlib.sha256(json.dumps(_jsonable(sorted(payload, key=lambda x: x["winner_id"])),
                                      sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"evaluation-selection-1926-{digest[:32]}", f"evaluation-selection:{digest}", digest


def _evaluation_key(epoch_key: str, item: Mapping[str, Any]) -> str:
    payload = {"epoch_key": epoch_key, "winner_id": item["winner_id"], "firm": FIRM,
               "product": PRODUCT, "plan": PLAN, "stage": "new_eval_attempt",
               "account_size": 50000, "horizon_days": item["horizon_days"],
               "source_snapshot_hash": item["source_snapshot_hash"]}
    return hashlib.sha256(json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def publish_report(db, report: Mapping[str, Any], context: PurchaseContext) -> int:
    """Atomically create the evaluation epoch, rows, and closed manifest."""
    replays = list(report.get("replays") or [])
    if not replays:
        raise RuntimeError("refusing to publish an empty replay inventory")
    epoch_key, snapshot_id, snapshot_hash = _epoch_identity(replays)
    cutoffs = [str(item["data_end_timestamp"]) for item in replays]
    data_as_of = max(cutoffs)
    metadata = {
        "publication_kind": "evaluation-selection-v1", "firm": FIRM,
        "product": PRODUCT, "plan": PLAN, "account_size": 50000,
        "horizon_days": context.horizon_days, "economic_context": context.economic_context,
        "platform": context.platform, "fee_context": _jsonable(asdict(context)),
        "inventory_count": len(replays), "source_cutoff_policy": "max-replay-data-end-v1",
    }
    epoch = db.execute(text("""
      SELECT public.ralph_create_evaluation_epoch(
        :epoch_key,:objective,:model,:cost,:fill,:rule,:revision,:snapshot_id,
        :snapshot_hash,CAST(:data_as_of AS timestamptz),CAST(:metadata AS jsonb))
    """), {"epoch_key": epoch_key, "objective": OBJECTIVE, "model": MODEL_VERSION,
            "cost": "round-trip-cost/v2", "fill": "explicit-baseline-fill/v3",
            "rule": PRODUCT_RULE_VERSION, "revision": source_revision(),
            "snapshot_id": snapshot_id, "snapshot_hash": snapshot_hash,
            "data_as_of": data_as_of, "metadata": json.dumps(metadata, sort_keys=True)}).scalar()
    manifest: list[dict[str, Any]] = []
    for item in replays:
        key = _evaluation_key(epoch_key, item)
        lifecycle = item["lifecycle_starts"]
        count = int(item["sample_count"])
        censored = int(item["censored_count"])
        # Every row is complete by construction; incomplete starts are retained
        # in lifecycle_result as censored metadata and cannot become evidence.
        completeness = count / (count + censored) if count + censored else 0.0
        status = "valid" if completeness >= 1 and not item.get("cash_censored_count") else "deferred"
        if status != "valid":
            manifest.append({"winner_id": item["winner_id"], "evaluation_key": key,
                             "status": "excluded", "reason": "incomplete_or_cash_censored_replay"})
            continue
        distribution = [float(value) for value in item.get("net_cash_distribution", [])]
        if not distribution:
            manifest.append({"winner_id": item["winner_id"], "evaluation_key": key,
                             "status": "excluded", "reason": "empty_net_cash_distribution"})
            continue
        db.execute(text("""
          INSERT INTO winner_economic_evaluations
            (evaluation_key,winner_id,epoch_id,firm,product,plan,stage,account_size,
             horizon_days,currency,model_version,cost_model_version,fill_model_version,
             rule_version,product_rule_version,source_snapshot_id,source_snapshot_hash,
             source_revision,data_start_at,data_end_at,data_as_of,evaluated_at,available_at,
             evaluation_fees,activation_fees,total_fees,net_received_cash,expected_purchase_outlay,
             sample_count,censored_count,net_cash_p05,net_cash_p50,net_cash_p95,
             integrity_status,source_completeness,lifecycle_result,lifecycle_starts,provenance,
             objective_identity,optimization_mode)
          VALUES (:key,:winner_id,:epoch_id,:firm,:product,:plan,'new_eval_attempt',50000,
             :horizon,'USD',:model,:cost,:fill,:rule,:product_rule,:snapshot_id,:row_hash,
             :revision,NULL,:data_end,:data_as_of,clock_timestamp(),clock_timestamp(),
             :eval_fee,:activation_fee,:total_fee,:net_cash,:outlay,:sample,:censored,
             :p05,:p50,:p95,'valid',1,CAST(:result AS jsonb),CAST(:starts AS jsonb),
             CAST(:provenance AS jsonb),:objective,:mode)
          ON CONFLICT (evaluation_key) DO NOTHING
        """), {"key": key, "winner_id": item["winner_id"], "epoch_id": epoch,
                "firm": FIRM, "product": PRODUCT, "plan": PLAN,
                "horizon": context.horizon_days, "model": MODEL_VERSION,
                "cost": "round-trip-cost/v2", "fill": "explicit-baseline-fill/v3",
                "rule": PRODUCT_RULE_VERSION, "product_rule": PRODUCT_RULE_VERSION,
                "snapshot_id": snapshot_id, "row_hash": snapshot_hash,
                "revision": source_revision(), "data_end": item["data_end_timestamp"],
                "data_as_of": data_as_of, "eval_fee": context.evaluation_fee,
                "activation_fee": context.activation_fee,
                "total_fee": context.evaluation_fee + context.activation_fee,
                "net_cash": item["mean_net_cash"], "outlay": context.evaluation_fee + context.activation_fee,
                "sample": count, "censored": censored,
                "p05": min(distribution), "p50": sorted(distribution)[len(distribution)//2],
                "p95": max(distribution), "result": json.dumps(item, sort_keys=True),
                "starts": json.dumps(lifecycle, sort_keys=True),
                "provenance": json.dumps({"economic_context": context.economic_context,
                    "platform": context.platform, "fee_context": _jsonable(asdict(context)),
                    "dataset_provenance": item["dataset_provenance"],
                    "source_snapshot_hash": item["source_snapshot_hash"]}, sort_keys=True),
                "objective": OBJECTIVE, "mode": item["winner_mode"]})
        manifest.append({"winner_id": item["winner_id"], "evaluation_key": key, "status": "evaluated"})
    manifest.extend({"winner_id": entry["winner_id"],
                     "evaluation_key": hashlib.sha256(
                         f"{epoch_key}:{entry['winner_id']}:excluded".encode()
                     ).hexdigest(),
                     "status": "excluded", "reason": ";".join(entry["reasons"])}
                    for entry in report.get("excluded", []))
    manifest.sort(key=lambda entry: entry["winner_id"])
    manifest_hash = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    publication_id = db.execute(text("""
      SELECT public.ralph_close_evaluation_publication(
        :epoch_id,CAST(:inventory AS jsonb),:inventory_hash,:count,:context,:platform,
        CAST(:fees AS jsonb))
    """), {"epoch_id": epoch, "inventory": json.dumps(manifest, sort_keys=True),
            "inventory_hash": manifest_hash, "count": len(manifest),
            "context": context.economic_context, "platform": context.platform,
            "fees": json.dumps(_jsonable(asdict(context)), sort_keys=True)}).scalar()
    return int(publication_id)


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
    inventory_payload = _jsonable(sorted(rows, key=lambda row: str(row.get("winner_id"))))
    inventory_manifest_hash = hashlib.sha256(json.dumps(
        inventory_payload, sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()
    report: dict[str, Any] = {"phase": "capture", "source_revision": source_revision(),
                              "purchase_context": _jsonable(asdict(context)),
                              "sampling_policy": {
                                  "window": "prior_365_calendar_days",
                                  "cash_horizon_days": context.horizon_days,
                                  "complete_starts_only": True,
                                  "recent_censored_excluded": True,
                              },
                              "inventory_manifest_hash": inventory_manifest_hash,
                              "inventory_count": len(rows), "eligible_count": len(eligible),
                              "excluded_count": len(excluded), "excluded": excluded, "replays": []}
    for winner in eligible:
        report["replays"].append(replay_winner(winner, context))
    Path(args.output).write_text(json.dumps(_jsonable(report), indent=2, sort_keys=True) + "\n")
    if args.publish:
        with get_db() as db:
            publication_id = publish_report(db, report, context)
            db.commit()
        print(json.dumps({"publication_id": publication_id, "published": True}, sort_keys=True))
        return 0
    print(json.dumps({"output": args.output, "inventory": len(rows), "eligible": len(eligible),
                      "excluded": len(excluded), "published": False}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
