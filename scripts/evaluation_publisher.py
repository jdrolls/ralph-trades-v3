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
import re
import subprocess
import sys
from dataclasses import asdict, replace
from dataclasses import dataclass
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(ROOT / "scripts"))

from sqlalchemy import text

from src.core.apex import (
    _bounded_start_indices, _equity_paths_for_simulation,
    _transaction_costs_for_eval,
)
from src.core.apex_evaluation_product import purchased_apex_50k_contracts, RULE_SOURCES
from src.core.evaluation_lifecycle import evaluate_fresh_attempt_batch
from src.core.firm_configs import (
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
    purchase_date: str | None = None
    evaluation_days_remaining: int = 30

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "PurchaseContext":
        required = ("platform", "economic_context", "fee_plan", "evaluation_fee", "activation_fee", "purchase_date")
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
        try:
            if not isinstance(raw["purchase_date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw["purchase_date"]):
                raise ValueError("invalid date format")
            purchase_day = date.fromisoformat(raw["purchase_date"])
        except (TypeError, ValueError) as exc:
            raise ValueError("purchase_date must be an ISO calendar date") from exc
        decision_day = datetime.now(ZoneInfo("America/New_York")).date()
        elapsed = (decision_day - purchase_day).days
        if elapsed < 0 or elapsed >= 30:
            raise ValueError("purchase_date is future-dated or the evaluation has expired")
        remaining = 30 - elapsed
        return cls(platform, context, fee_plan, fee, activation, horizon,
                   purchase_day.isoformat(), remaining)


class CandidateExclusion(Exception):
    """A known, candidate-local reason a replay cannot be published."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(self.__str__())

    def __str__(self) -> str:
        return f"{self.reason}: {self.detail}" if self.detail else self.reason


CHECKPOINT_VERSION = "replay-checkpoint/v1"
CHECKPOINT_INTERVAL = 25


class ReplayCheckpointError(RuntimeError):
    """A checkpoint belongs to a different immutable replay inventory."""


def load_replay_checkpoint(path: Path, *, source_revision: str,
                           inventory_manifest_hash: str, inventory_count: int,
                           replay_context_hash: str) -> dict[str, Any]:
    """Load a resumable local checkpoint and verify its replay identity."""
    if not path.exists():
        return {"completed": {}}
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ReplayCheckpointError(f"cannot read checkpoint {path}") from exc
    if (not isinstance(payload, dict)
            or payload.get("checkpoint_version") != CHECKPOINT_VERSION
            or payload.get("source_revision") != source_revision
            or payload.get("inventory_manifest_hash") != inventory_manifest_hash
            or payload.get("inventory_count") != inventory_count
            or payload.get("replay_context_hash") != replay_context_hash
            or not isinstance(payload.get("completed"), dict)):
        raise ReplayCheckpointError(
            "checkpoint identity does not match the current source revision or inventory"
        )
    return payload


def save_replay_checkpoint(path: Path, *, source_revision: str,
                           inventory_manifest_hash: str, inventory_count: int,
                           replay_context_hash: str,
                           completed: Mapping[str, Any]) -> None:
    """Persist completed replay outcomes with an atomic replace."""
    payload = {
        "checkpoint_version": CHECKPOINT_VERSION,
        "source_revision": source_revision,
        "inventory_manifest_hash": inventory_manifest_hash,
        "inventory_count": inventory_count,
        "replay_context_hash": replay_context_hash,
        "completed": _jsonable(dict(completed)),
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True,
                                    allow_nan=False) + "\n")
    os.replace(temporary, path)


def source_revision() -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True, check=False, timeout=10)
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                           capture_output=True, text=True, check=False, timeout=10)
    if dirty.returncode or dirty.stdout.strip():
        raise RuntimeError("replay/publication requires a clean tracked source checkout")
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "engine", "scripts"],
        cwd=ROOT, capture_output=True, text=True, check=False, timeout=10,
    )
    importable_suffixes = {".py", ".pyc", ".pyo", ".so", ".pyd", ".pth"}
    if untracked.returncode or any(
        Path(name).suffix.lower() in importable_suffixes
        for name in untracked.stdout.split("\0") if name
    ):
        raise RuntimeError("replay/publication requires no untracked importable source in engine/scripts")
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("cannot establish immutable source revision")
    return result.stdout.strip()


def inventory_query() -> str:
    """Full inventory query.  Mode is joined and filtered explicitly."""
    return """
      SELECT w.id::text AS winner_id, w.run_id::text AS run_id,
             w.strategy_type_id, w.instrument_id, w.parameters,
             w.winner_mode, w.status, w.edge_status, w.edge_validated_at,
             w.assignment_eligible, w.assignment_ineligible_reason,
             w.sl_floor_status, i.active AS instrument_active,
             w.edge_gate_version, w.edge_fill_model, w.edge_oos_start,
             w.edge_oos_end, w.best_session, w.apex_potential_score,
             r.optimization_mode, r.dataset_hash,
             r.dataset_manifest, r.provenance, r.code_revision, r.parameter_hash,
             r.fill_model_version, r.rule_version, r.parameters AS run_parameters
        FROM winners w
        LEFT JOIN runs r ON r.id = w.run_id
                         AND r.optimization_mode = w.winner_mode
        LEFT JOIN instruments i ON i.id = w.instrument_id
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
        if mode not in {"eval", "pa"}: reasons.append("missing_or_invalid_winner_mode")
        if row.get("optimization_mode") != mode: reasons.append("run_mode_mismatch_or_missing")
        if not _mapping(row.get("parameters")):
            reasons.append("missing_or_invalid_winner_parameters")
        if not row.get("instrument_id") or not row.get("strategy_type_id"):
            reasons.append("missing_strategy_or_instrument")
        if "instrument_active" in row and row.get("instrument_active") is False:
            reasons.append("inactive_instrument")
        if "instrument_active" in row and row.get("instrument_active") is None:
            reasons.append("unsupported_instrument")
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
        "evaluated_session": "GLOBEX",
    }
    return hashlib.sha256(json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _trade_paths(trades_df, expected_contract: Mapping[str, Any], calendar_id: str, *, data_end_timestamp, horizon_days: int) -> tuple[tuple[TradePath, ...], Any, Any, Any, int, int]:
    """Convert only independently verified backtest paths to lifecycle rows."""
    import numpy as np
    import pandas as pd
    frame = trades_df.copy()
    frame["CloseTime"] = pd.to_datetime(frame["CloseTime"], utc=True)
    frame = frame.sort_values("CloseTime", kind="stable")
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
    end_day = int(trading_session_ordinals(pd.DatetimeIndex([pd.to_datetime(data_end_timestamp, utc=True)]), calendar_id=calendar_id)[0])
    candidate_dates = np.unique(dates)
    candidate_dates = candidate_dates[candidate_dates >= end_day - 364]
    starts, censored, mask = _bounded_start_indices(
        dates, candidate_dates, end_day, horizon_days
    )
    if not np.any(mask):
        raise CandidateExclusion(
            "no_complete_cash_horizon_starts",
            "declared 365-day window contains no complete cash horizon",
        )
    return paths, starts[mask], np.ones(int(np.sum(mask)), dtype=bool), dates, end_day, int(censored)


def _utc_timestamp(value):
    import pandas as pd
    # The canonical loader stores its bars in UTC, including naive export indices.
    return pd.to_datetime(value, utc=True).isoformat()


def _cash_attempt(attempt):
    """Retain cash audit events without repeating every historical trade event.

    The source hash, parameters and execution contract reconstruct the trade
    replay. Cash publication needs costs, withdrawals and receipts, not a second
    copy of every trade's path in every overlapping start.
    """
    value = _jsonable(asdict(attempt))
    value['ledger'] = [event for event in value['ledger']
                       if event['kind'].startswith('cost_') or any(event[key] != 0
                           for key in ('gross_withdrawal', 'trader_cash_delta',
                                       'transfer_cost_delta', 'prop_cost_delta'))]
    if value['lifecycle'] is not None:
        value['lifecycle'] = {key: entry for key, entry in value['lifecycle'].items()
                              if key not in {'ledger', 'starting_state', 'ending_state'}}
    return value


def replay_winner(winner: Mapping[str, Any], context: PurchaseContext) -> dict[str, Any]:
    pairs = [(FIRM, 50000)]
    # Validate the persisted sizing against the actual product contract before
    # loading data or generating signals.  A bad size is a candidate exclusion;
    # data/feed/backtest failures remain hard errors below.
    try:
        strategy_contracts = float(winner["parameters"].get("contract_size", 1.0))
        evaluation_config, funded_contract = purchased_apex_50k_contracts(
            strategy_contracts, platform=context.platform
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CandidateExclusion("incompatible_contract_size", str(exc)) from exc
    row = (winner["strategy_type_id"], winner["instrument_id"], winner["parameters"],
           winner.get("apex_potential_score", 0), winner["winner_mode"])
    result = score_winner_all_firms_batched(winner["winner_id"], pairs, row, backtest_only=True)
    replay = result.get("__backtest__")
    if not replay:
        meta = result.get("__meta__") or {}
        if meta.get("trade_count") == 0:
            raise CandidateExclusion("no_backtest_trades", "corrected backtest produced zero trades")
        pair_error = result.get((FIRM, 50000), {}).get("error")
        if isinstance(pair_error, str) and (
            pair_error.startswith("No instrument config")
            or pair_error.startswith("Unknown strategy")
            or pair_error.startswith("Strategy not found")
        ):
            reason = "missing_instrument_config" if pair_error.startswith("No instrument config") else "unsupported_strategy"
            raise CandidateExclusion(reason, pair_error)
        raise RuntimeError(
            f"corrected backtest failed for winner {winner['winner_id']}: {pair_error or 'missing __backtest__'}"
        )
    # The producer's immutable result must agree with the preflight sizing.
    if float(replay.get("strategy_contracts")) != strategy_contracts:
        raise RuntimeError("corrected backtest contract size disagrees with winner parameters")
    funded_config = replace(
        evaluation_config,
        daily_loss_limit=funded_contract.daily_loss_limit,
        eval_max_contracts=evaluation_config.pa_max_contracts,
    )
    # The standalone publisher uses one verified trade path for both stages;
    # evaluation_lifecycle owns the explicit purchase/activation cash ledger.
    paths, starts, mask, dates, data_end_day, censored_count = _trade_paths(
        replay["trades"], replay["equity_path_contract"], evaluation_config.session_calendar_id,
        data_end_timestamp=replay["data_end_timestamp"], horizon_days=context.horizon_days
    )
    batch = evaluate_fresh_attempt_batch(
        paths, starts, mask, evaluation_config, paths, funded_contract,
        evaluation_fee=context.evaluation_fee, activation_fee=context.activation_fee,
        evaluation_rule_version=PRODUCT_RULE_VERSION,
        evidence=tuple(RULE_SOURCES), horizon_days=context.evaluation_days_remaining,
        cash_horizon_days=context.horizon_days, economic_context=context.economic_context,
        strategy_identity=f"winner:{winner['winner_id']};contracts:{replay['strategy_contracts']}",
        funded_config=funded_config, data_end_day=data_end_day,
    )
    result = batch.to_dict()
    result["evaluation_days_remaining"] = context.evaluation_days_remaining
    complete = [attempt for attempt in batch.attempts if attempt is not None]
    if len(complete) != len(starts):
        raise ValueError("complete replay attempts must align with every declared start")
    receipt_times = []
    for attempt, index in zip(complete, starts):
        if attempt.lifecycle and attempt.lifecycle.first_receipt_day is not None:
            receipt_times.append(attempt.lifecycle.first_receipt_day - paths[int(index)].session_day + 1)
    result.update(
        first_payout_probability=sum(bool(a.lifecycle and a.lifecycle.payout_count >= 1) for a in complete) / len(complete),
        repeat_payout_probability=sum(bool(a.lifecycle and a.lifecycle.payout_count >= 2) for a in complete) / len(complete),
        mean_payout_count=sum(a.lifecycle.payout_count if a.lifecycle else 0 for a in complete) / len(complete),
        failure_probability=sum(not a.evaluation_passed or bool(a.lifecycle and a.lifecycle.terminal_outcome == "failure") for a in complete) / len(complete),
        time_to_first_receipt_days=receipt_times, observation_unit="calendar_days",
    )
    result["lifecycle_starts"] = [_cash_attempt(item) for item in complete]
    result["recent_censored_count"] = censored_count
    result["fee_context"] = _jsonable(asdict(context))
    result.update({"winner_id": winner["winner_id"], "run_id": winner["run_id"],
                   "winner_mode": winner["winner_mode"], "firm": FIRM,
                   "account_size": 50000, "product": PRODUCT, "plan": PLAN,
                   "horizon_days": context.horizon_days,
                   "dataset_provenance": replay["dataset_provenance"],
                   "data_end_timestamp": _utc_timestamp(replay["data_end_timestamp"]),
                   "data_start_timestamp": _utc_timestamp(replay["dataset_provenance"]["start"]),
                   "data_end_day": data_end_day,
                   "parameters": replay["parameters"],
                   "parameter_hash": hashlib.sha256(json.dumps(
                       _jsonable(replay["parameters"]), sort_keys=True,
                       separators=(",", ":")
                   ).encode()).hexdigest(),
                   # The corrected replay is full-session (Globex) and does not
                   # apply the research-only session-grid annotation. Keep the
                   # annotation for auditability, but publish the session that
                   # was actually evaluated as the consumer-facing identity.
                   "evaluated_session": "GLOBEX",
                   "research_session_diagnostic": winner.get("best_session"),
                   # Historical admission state is retained for audit and is
                   # intentionally independent of corrected replay economics.
                   "legacy_selection": {
                       "status": winner.get("status"),
                       "edge_status": winner.get("edge_status"),
                       "edge_validated_at": winner.get("edge_validated_at"),
                       "edge_gate_version": winner.get("edge_gate_version"),
                       "edge_fill_model": winner.get("edge_fill_model"),
                       "edge_oos_start": winner.get("edge_oos_start"),
                       "edge_oos_end": winner.get("edge_oos_end"),
                       "assignment_eligible": winner.get("assignment_eligible"),
                       "assignment_ineligible_reason": winner.get("assignment_ineligible_reason"),
                       "sl_floor_status": winner.get("sl_floor_status"),
                   },
                   "strategy_contracts": replay["strategy_contracts"],
                   "backtest_execution_contract": replay["backtest_execution_contract"],
                   "historical_run_provenance_available": bool(winner.get("dataset_hash") and winner.get("provenance")),
                   "source_commit": source_revision(),
                   "source_snapshot_hash": source_snapshot_hash(winner=winner, replay=replay, context=context)})
    return result


def publish_report(db, report: Mapping[str, Any], context: PurchaseContext) -> int:
    from evaluation_publication_store import publish_report as store_report
    return store_report(db, _jsonable(report), context, source_revision())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context-json", required=True, help="Purchased product context JSON file")
    parser.add_argument("--output", default="evaluation-publisher-review.json")
    parser.add_argument("--checkpoint", help="Local replay checkpoint (defaults to <output>.checkpoint.json)")
    parser.add_argument("--publish-report", help="Publish a reviewed replay artifact without recomputing")
    parser.add_argument("--publish", action="store_true", help="Explicitly write append-only evidence")
    args = parser.parse_args()
    context = PurchaseContext.from_mapping(json.loads(Path(args.context_json).read_text()))
    if args.publish_report:
        report = json.loads(Path(args.publish_report).read_text())
        with get_db() as db:
            publication_id = publish_report(db, report, context)
            db.commit()
        print(json.dumps({"publication_id": publication_id, "published": True}))
        return 0
    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        rows = [dict(row._mapping) for row in db.execute(text(inventory_query())).fetchall()]
    eligible, excluded = classify_inventory(rows)
    inventory_payload = _jsonable(sorted(rows, key=lambda row: str(row.get("winner_id"))))
    inventory_manifest_hash = hashlib.sha256(json.dumps(
        inventory_payload, sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()
    replay_context_hash = hashlib.sha256(json.dumps(
        _jsonable(asdict(context)), sort_keys=True, separators=(",", ":")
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
    checkpoint_path = Path(args.checkpoint) if args.checkpoint else Path(f"{args.output}.checkpoint.json")
    checkpoint = load_replay_checkpoint(
        checkpoint_path, source_revision=report["source_revision"],
        inventory_manifest_hash=inventory_manifest_hash, inventory_count=len(rows),
        replay_context_hash=replay_context_hash,
    )
    completed = dict(checkpoint.get("completed", {}))
    replayed = []
    for index, winner in enumerate(eligible):
        print(json.dumps({"progress": index + 1, "eligible": len(eligible), "winner_id": winner["winner_id"]}), flush=True)
        prior = completed.get(str(winner["winner_id"]))
        if isinstance(prior, dict) and prior.get("status") == "replayed" and isinstance(prior.get("value"), dict):
            replayed.append(prior["value"])
            continue
        if isinstance(prior, dict) and prior.get("status") == "excluded":
            excluded.append({"winner_id": winner["winner_id"], "reasons": prior.get("reasons", []), "detail": prior.get("detail", "")})
            continue
        try:
            value = replay_winner(winner, context)
            replayed.append(value)
            completed[str(winner["winner_id"])] = {"status": "replayed", "value": value}
        except CandidateExclusion as exc:
            excluded.append({"winner_id": winner["winner_id"], "reasons": [exc.reason], "detail": str(exc)})
            completed[str(winner["winner_id"])] = {"status": "excluded", "reasons": [exc.reason], "detail": str(exc)}
        if (index + 1) % CHECKPOINT_INTERVAL == 0:
            save_replay_checkpoint(
                checkpoint_path, source_revision=report["source_revision"],
                inventory_manifest_hash=inventory_manifest_hash, inventory_count=len(rows),
                replay_context_hash=replay_context_hash,
                completed=completed,
            )
    save_replay_checkpoint(
        checkpoint_path, source_revision=report["source_revision"],
        inventory_manifest_hash=inventory_manifest_hash, inventory_count=len(rows),
        replay_context_hash=replay_context_hash, completed=completed,
    )
    report["replays"] = replayed
    report["excluded"] = excluded
    report["eligible_count"] = len(replayed)
    report["excluded_count"] = len(excluded)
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
