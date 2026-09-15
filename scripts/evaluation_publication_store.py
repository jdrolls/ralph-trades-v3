"""Attended publication of complete evaluation replay artifacts.

The immutable epoch binds the complete captured inventory, exclusions, replay
results, purchase context and source commit. No trading-state tables are written.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any, Mapping

import numpy as np
from sqlalchemy import text

from src.core.apex_evaluation_product import (
    EVALUATION_MODEL_VERSION, EVALUATION_OBJECTIVE, EVALUATION_PLAN,
    EVALUATION_PRODUCT, EVALUATION_RULE_VERSION,
)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def timestamp(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("source timestamps require a timezone")
    return parsed.astimezone(timezone.utc)


def finite(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean is not cash evidence")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("cash evidence must be finite")
    return number


def cash_columns(item: Mapping[str, Any]) -> dict[str, Any]:
    """Reconcile per-attempt ledgers; publish empirical percentiles, not extrema."""
    attempts = item["lifecycle_starts"]
    distribution = [finite(value) for value in item["net_cash_distribution"]]
    count = item["sample_count"]
    if (isinstance(count, bool) or not isinstance(count, int) or count <= 0
            or count != len(attempts) or count != len(distribution)
            or item["censored_count"] != 0 or item["cash_censored_count"] != 0):
        raise ValueError("publication requires nonempty complete attempt evidence")
    totals = dict(gross_cash_received=0.0, trader_cash_received=0.0,
                  account_withdrawal_debits=0.0, evaluation_fees=0.0,
                  activation_fees=0.0, renewal_fees=0.0, payout_fees=0.0,
                  total_fees=0.0, net_received_cash=0.0)
    for attempt, net in zip(attempts, distribution):
        if attempt["data_censored"]:
            raise ValueError("censored attempt cannot be published as complete")
        ledger = attempt["ledger"]
        for event in ledger:
            if any(finite(event[key]) < 0 for key in ("trader_cash_delta", "transfer_cost_delta", "gross_withdrawal", "prop_cost_delta")):
                raise ValueError("cash receipts and fee amounts must be nonnegative")
        trader = sum(finite(event["trader_cash_delta"]) for event in ledger)
        transfer = sum(finite(event["transfer_cost_delta"]) for event in ledger)
        debits = sum(finite(event["gross_withdrawal"]) for event in ledger)
        fees = {kind: sum(finite(event["prop_cost_delta"]) for event in ledger
                         if event["kind"] == f"cost_{kind}" and event["detail"] == "incremental")
                for kind in ("evaluation", "activation", "renewal", "payout", "reset", "other")}
        incremental = sum(fees.values())
        for actual, expected in ((trader, attempt["trader_cash_received"]),
                                 (incremental, attempt["incremental_prop_costs"]),
                                 (trader - incremental, attempt["net_cash"]),
                                 (net, attempt["net_cash"])):
            if not math.isclose(actual, finite(expected), rel_tol=0, abs_tol=1e-6):
                raise ValueError("attempt cash does not reconcile with its ledger")
        if fees["reset"] or fees["other"]:
            raise ValueError("unmodeled reset or other fee decomposition")
        totals["gross_cash_received"] += trader + transfer  # Apex's verified 100% split
        totals["trader_cash_received"] += trader
        totals["account_withdrawal_debits"] += debits
        for kind in ("evaluation", "activation", "renewal", "payout"):
            totals[f"{kind}_fees"] += fees[kind]
        totals["payout_fees"] += transfer
        # Transfers have already reduced trader receipts. Do not subtract again.
        totals["total_fees"] += incremental
        totals["net_received_cash"] += net
    values = {key: value / count for key, value in totals.items()}
    if not math.isclose(values["net_received_cash"], finite(item["mean_net_cash"]), rel_tol=0, abs_tol=1e-6):
        raise ValueError("aggregate mean does not reconcile")
    values.update(
        expected_purchase_outlay=values["evaluation_fees"] + values["activation_fees"],
        # Trade costs already reduce each path. NULL explicitly avoids inventing
        # a counterfactual fee aggregate across scaled and terminated paths.
        transaction_fees=None,
        sample_count=count, censored_count=0,
        uncertainty_method="empirical-overlapping-calendar-starts/v1",
        effective_sample_size=None,  # dependence has not been estimated
        net_cash_stddev=float(np.std(distribution, ddof=0)),
        net_cash_p05=float(np.quantile(distribution, .05)),
        net_cash_p50=float(np.quantile(distribution, .5)),
        net_cash_p95=float(np.quantile(distribution, .95)),
    )
    return values


def prepare_publication(report: Mapping[str, Any], context, revision: str) -> dict[str, Any]:
    """Validate the full artifact before issuing the first database write."""
    canonical_json(report)
    if report["source_revision"] != revision:
        raise ValueError("replay source commit does not match publisher code")
    if report.get("purchase_context") != asdict(context):
        raise ValueError("replay purchase context differs from requested publication")
    replays = report["replays"]
    excluded = report["excluded"]
    ids = [row["winner_id"] for row in (*replays, *excluded)]
    if not replays or len(ids) != report["inventory_count"] or len(set(ids)) != len(ids):
        raise ValueError("inventory must reconcile all candidates exactly once")
    versions = {(item["backtest_execution_contract"]["cost"]["version"],
                 item["backtest_execution_contract"]["fill"]["version"]) for item in replays}
    if len(versions) != 1:
        raise ValueError("one publication requires one cost and fill version")
    cost_version, fill_version = versions.pop()
    if not cost_version or not fill_version:
        raise ValueError("execution versions are required")
    snapshot_hash = digest(report)
    epoch_key = f"evaluation-selection:{snapshot_hash}"
    snapshot_id = epoch_key
    manifest = []
    rows = []
    for item in replays:
        if item.get("source_commit") != revision:
            raise ValueError("individual replay source commit does not match publisher code")
        cutoff = timestamp(item["data_end_timestamp"])
        start = timestamp(item["data_start_timestamp"])
        if start > cutoff or cutoff > datetime.now(timezone.utc):
            raise ValueError("invalid replay source interval")
        if item["horizon_days"] != context.horizon_days or item["fee_context"] != asdict(context):
            raise ValueError("replay product context mismatch")
        if item["winner_mode"] not in {"eval", "pa"}:
            raise ValueError("invalid optimization mode")
        params = item["parameters"]
        if not params or not item["parameter_hash"] or not item["strategy_contracts"]:
            raise ValueError("immutable strategy identity is incomplete")
        if item.get("evaluated_session") != "GLOBEX":
            raise ValueError("evaluation publication requires evaluated_session=GLOBEX")
        key = digest({"epoch": epoch_key, "winner_id": item["winner_id"]})
        row = dict(evaluation_key=key, winner_id=item["winner_id"], firm="apex",
                   product=EVALUATION_PRODUCT, plan=EVALUATION_PLAN,
                   stage="new_eval_attempt", account_size=50000,
                   horizon_days=context.horizon_days, currency="USD",
                   model_version=EVALUATION_MODEL_VERSION, cost_model_version=cost_version,
                   fill_model_version=fill_version, rule_version=EVALUATION_RULE_VERSION,
                   product_rule_version=EVALUATION_RULE_VERSION,
                   source_snapshot_id=snapshot_id, source_snapshot_hash=snapshot_hash,
                   source_revision=revision, data_start_at=start, data_end_at=cutoff,
                   data_as_of=cutoff, integrity_status="valid", source_completeness=1,
                   objective_identity=EVALUATION_OBJECTIVE, optimization_mode=item["winner_mode"],
                   **cash_columns(item))
        row.update(lifecycle_result=canonical_json({key: value for key, value in item.items() if key != "lifecycle_starts"}),
                   lifecycle_starts=canonical_json(item["lifecycle_starts"]),
                   provenance=canonical_json(dict(economic_context=context.economic_context,
                       platform=context.platform, fee_context=asdict(context),
                       parameters=params, parameter_hash=item["parameter_hash"],
                       evaluated_session=item["evaluated_session"],
                       research_session_diagnostic=item.get("research_session_diagnostic"),
                       strategy_contracts=item["strategy_contracts"],
                       execution_contract=item["backtest_execution_contract"],
                       dataset_provenance=item["dataset_provenance"],
                       replay_hash=item["source_snapshot_hash"],
                       transaction_fee_policy="already_net_in_trade_paths; aggregate_not_estimated",
                       uncertainty_policy="overlapping starts; effective independence not estimated")))
        rows.append(row)
        manifest.append(dict(winner_id=item["winner_id"], evaluation_key=key, status="evaluated"))
    for entry in excluded:
        if not entry["reasons"] or any(not str(reason).strip() for reason in entry["reasons"]):
            raise ValueError("excluded candidates require explicit reasons")
        manifest.append(dict(winner_id=entry["winner_id"],
                             evaluation_key=digest({"epoch": epoch_key, "excluded": entry["winner_id"]}),
                             status="excluded", reason=";".join(entry["reasons"])))
    manifest.sort(key=lambda item: item["winner_id"])
    metadata = dict(publication_kind="evaluation-selection-v1", firm="apex",
                    product=EVALUATION_PRODUCT, plan=EVALUATION_PLAN, account_size=50000,
                    horizon_days=context.horizon_days, economic_context=context.economic_context,
                    platform=context.platform, fee_context=asdict(context),
                    inventory_count=len(ids), source_cutoff_policy="per-row-actual-source-end/v1")
    return dict(rows=rows, manifest=manifest, metadata=metadata, epoch_key=epoch_key,
                snapshot_id=snapshot_id, snapshot_hash=snapshot_hash,
                cost_version=cost_version, fill_version=fill_version,
                data_as_of=max(row["data_as_of"] for row in rows))


def publish_report(db, report, context, revision: str) -> int:
    prepared = prepare_publication(report, context, revision)
    manifest_json = canonical_json(prepared["manifest"])
    manifest_hash = db.execute(text("SELECT encode(digest(convert_to(CAST(:manifest AS jsonb)::text, 'UTF8'), 'sha256'), 'hex')"),
                               {"manifest": manifest_json}).scalar_one()
    args = dict(epoch_key=prepared["epoch_key"], objective=EVALUATION_OBJECTIVE,
                model=EVALUATION_MODEL_VERSION, cost=prepared["cost_version"],
                fill=prepared["fill_version"], rule=EVALUATION_RULE_VERSION,
                revision=revision, snapshot_id=prepared["snapshot_id"],
                snapshot_hash=prepared["snapshot_hash"], data_as_of=prepared["data_as_of"],
                metadata=canonical_json(prepared["metadata"]))
    epoch = db.execute(text("""SELECT public.ralph_create_evaluation_epoch(
        :epoch_key,:objective,:model,:cost,:fill,:rule,:revision,:snapshot_id,
        :snapshot_hash,:data_as_of,CAST(:metadata AS jsonb))"""), args).scalar_one()
    # create helper holds the same advisory transaction lock as closure/inserts.
    # Never attempt an INSERT retry after closure; the append-only fence rejects it.
    prior = db.execute(text("SELECT id, inventory_hash FROM evaluation_publications WHERE epoch_id=:epoch"),
                       {"epoch": epoch}).mappings().first()
    if prior:
        if prior["inventory_hash"] != manifest_hash:
            raise ValueError("closed publication manifest mismatch")
        return int(prior["id"])
    for row in prepared["rows"]:
        row = dict(row, epoch_id=epoch)
        columns = list(row)
        placeholders = [f"CAST(:{key} AS jsonb)" if key in {"lifecycle_result", "lifecycle_starts", "provenance"}
                        else f":{key}" for key in columns]
        # Column names come exclusively from prepare_publication, never input JSON.
        sql = "INSERT INTO winner_economic_evaluations (" + ",".join(columns) + ",evaluated_at,available_at) VALUES (" + ",".join(placeholders) + ",clock_timestamp(),clock_timestamp())"
        db.execute(text(sql), row)
    return int(db.execute(text("""SELECT public.ralph_close_evaluation_publication(
        :epoch,CAST(:inventory AS jsonb),:hash,:count,:context,:platform,CAST(:fees AS jsonb))"""),
        dict(epoch=epoch, inventory=manifest_json, hash=manifest_hash,
             count=len(prepared["manifest"]), context=context.economic_context,
             platform=context.platform, fees=canonical_json(asdict(context)))).scalar_one())
