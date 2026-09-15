"""Pure, deterministic replay of an account-purchase policy.

Only a sealed JSON bundle is accepted. This module intentionally imports no
database, HTTP, broker, or scheduler code; exporting evidence is separate.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any

SCHEMA_VERSION = "rolling-purchase-input/v1"
RESULT_VERSION = "rolling-purchase-replay/v1"
CANONICAL_RANKING_POLICY_VERSION = "net-received-cash/v1"
CANONICAL_LIFECYCLE_VERSION = "pa-cash-lifecycle-v1"
CANONICAL_COST_MODEL_VERSION = "round-trip-cost/v2"
SUPPORTED_FILL_MODEL_VERSIONS = {"explicit-baseline-fill/v3", "explicit-stress-fill/v3"}
EVIDENCE_CLASSES = {"reconstructible_historical", "synthetic_counterfactual", "prospective_shadow"}
TERMINAL_KINDS = {"failure", "expired", "closed"}
COST_KINDS = {"activation_fee", "renewal_fee", "reset_fee", "other_prop_fee"}
KNOWN_KINDS = TERMINAL_KINDS | COST_KINDS | {
    "external_contribution", "payout_requested", "payout_refused", "payout_settled",
    "activation", "obligation_released", "technical_failure",
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def content_hash(value: Any) -> str:
    try:
        encoded = _canonical(value)
    except ValueError as exc:
        raise ValueError("input contains a non-finite numeric value") from exc
    return hashlib.sha256(encoded).hexdigest()


def seal(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy checksummed over every other input field."""
    result = deepcopy(payload)
    result.pop("input_hash", None)
    result["input_hash"] = content_hash(result)
    return result


def _time(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO-8601 string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _money(value: Any, field: str, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number) or number < 0 or (positive and number == 0):
        adjective = "positive" if positive else "non-negative"
        raise ValueError(f"{field} must be finite and {adjective}")
    return number


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _required(row: dict[str, Any], field: str) -> Any:
    if field not in row:
        raise ValueError(f"missing required field: {field}")
    return row[field]


def _digest(value: Any, field: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is None:
        raise ValueError(f"{field} must be a 40- or 64-character lowercase hex digest")


def _validate(payload: dict[str, Any]) -> tuple[datetime, datetime]:
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION}")
    supplied_hash = _required(payload, "input_hash")
    unhashed = deepcopy(payload)
    unhashed.pop("input_hash")
    if supplied_hash != content_hash(unhashed):
        raise ValueError("input hash mismatch: bundle is incomplete or tampered")
    manifest = _required(payload, "manifest")
    fields = (
        "experiment_id", "policy_id", "ranking_policy_version", "lifecycle_version",
        "cost_model_version", "fill_model_version", "currency", "evidence_class", "study_start", "study_end",
        "code_hash", "data_hash", "random_seed", "initial_cash", "max_concurrent_accounts",
    )
    for field in fields:
        _required(manifest, field)
    if manifest["evidence_class"] not in EVIDENCE_CLASSES:
        raise ValueError("invalid evidence_class")
    if manifest["ranking_policy_version"] != CANONICAL_RANKING_POLICY_VERSION:
        raise ValueError("unsupported canonical ranking policy version")
    if manifest["lifecycle_version"] != CANONICAL_LIFECYCLE_VERSION:
        raise ValueError("unsupported lifecycle version")
    if manifest["cost_model_version"] != CANONICAL_COST_MODEL_VERSION:
        raise ValueError("unsupported cost model version")
    if manifest["fill_model_version"] not in SUPPORTED_FILL_MODEL_VERSIONS:
        raise ValueError("unsupported fill model version")
    for field in fields[:7] + ("code_hash", "data_hash"):
        if not isinstance(manifest[field], str) or not manifest[field].strip():
            raise ValueError(f"manifest.{field} must be non-empty")
    _digest(manifest["code_hash"], "manifest.code_hash")
    _digest(manifest["data_hash"], "manifest.data_hash")
    start = _time(manifest["study_start"], "study_start")
    end = _time(manifest["study_end"], "study_end")
    if start >= end:
        raise ValueError("study_start must precede study_end")
    _money(manifest["initial_cash"], "initial_cash")
    slots = manifest["max_concurrent_accounts"]
    if isinstance(slots, bool) or not isinstance(slots, int) or slots <= 0:
        raise ValueError("max_concurrent_accounts must be a positive integer")
    if isinstance(manifest["random_seed"], bool) or not isinstance(manifest["random_seed"], int):
        raise ValueError("random_seed must be an integer")
    availability = _required(payload, "availability_matrix")
    if not isinstance(availability, list) or not availability:
        raise ValueError("availability_matrix must be non-empty")
    for row in availability:
        for field in ("source", "available", "coverage", "as_of"):
            _required(row, field)
        _time(row["as_of"], "availability_matrix.as_of")
        if row["coverage"] not in {"complete", "partial", "missing", "unknown"}:
            raise ValueError("invalid availability coverage")

    decisions = _required(payload, "decisions")
    events = payload.get("events", [])
    if not isinstance(decisions, list) or not isinstance(events, list):
        raise ValueError("decisions and events must be lists")
    decision_ids: set[str] = set()
    previous: datetime | None = None
    for decision in decisions:
        decision_id = str(_required(decision, "decision_id"))
        if not decision_id or decision_id in decision_ids:
            raise ValueError("decision_id values must be non-empty and unique")
        decision_ids.add(decision_id)
        at = _time(_required(decision, "decision_at"), "decision_at")
        if at < start or at > end or (previous is not None and at < previous):
            raise ValueError("decisions must be chronological and within the study")
        previous = at
        candidates = _required(decision, "candidates")
        if not isinstance(candidates, list):
            raise ValueError("candidates must be a list")
        candidate_ids: set[str] = set()
        for candidate in candidates:
            candidate_id = str(_required(candidate, "candidate_id"))
            if not candidate_id or candidate_id in candidate_ids:
                raise ValueError("candidate IDs must be non-empty and unique per decision")
            candidate_ids.add(candidate_id)
            required = ("available_at", "discovered_at", "data_end", "snapshot_id", "snapshot_hash",
                        "ranking_policy_version", "eligible", "exclusion_reasons", "rank", "net_received_cash")
            for field in required:
                _required(candidate, field)
            for field in ("available_at", "discovered_at", "data_end"):
                _time(candidate[field], f"candidate.{field}")
            _digest(candidate["snapshot_hash"], "candidate.snapshot_hash")
            if not isinstance(candidate["eligible"], bool) or not isinstance(candidate["exclusion_reasons"], list):
                raise ValueError("candidate eligibility/reasons types are invalid")
            if not isinstance(candidate.get("failure_observation_ids", []), list):
                raise ValueError("candidate.failure_observation_ids must be a list")
            if candidate["ranking_policy_version"] != manifest["ranking_policy_version"]:
                raise ValueError("candidate ranking policy version mismatch")
            if candidate["eligible"]:
                # Negative economic estimates remain visible and rankable; the
                # canonical opportunity contract, not replay, owns eligibility.
                _finite(candidate["net_received_cash"], "candidate.net_received_cash")
                rank = candidate["rank"]
                if isinstance(rank, bool) or not isinstance(rank, int) or rank <= 0:
                    raise ValueError("eligible candidate rank must be a positive integer")
            _money(candidate.get("purchase_fee", 0), "candidate.purchase_fee")
            _money(candidate.get("reserved_obligations", 0), "candidate.reserved_obligations")
    event_ids: set[str] = set()
    for event in events:
        event_id = str(_required(event, "event_id"))
        if not event_id or event_id in event_ids:
            raise ValueError("event_id values must be non-empty and unique")
        event_ids.add(event_id)
        event_at = _time(_required(event, "event_at"), "event_at")
        observed_at = _time(_required(event, "observed_at"), "observed_at")
        if observed_at < event_at or observed_at > end:
            raise ValueError("event observation must not precede event or exceed study_end")
        kind = _required(event, "kind")
        if kind not in KNOWN_KINDS:
            raise ValueError(f"unsupported event kind: {kind}")
        if ("pending_survives_failure" in event
                and not isinstance(event["pending_survives_failure"], bool)):
            raise ValueError("pending_survives_failure must be boolean")
        monetary_kinds = COST_KINDS | {
            "external_contribution", "payout_requested", "payout_settled", "obligation_released"
        }
        if kind in monetary_kinds:
            _money(_required(event, "amount"), "event.amount", positive=True)
        elif "amount" in event:
            raise ValueError(f"event amount is invalid for non-cash kind: {kind}")
        if kind != "external_contribution":
            _required(event, "account_id")
    return start, end


def replay(payload: dict[str, Any]) -> dict[str, Any]:
    """Replay decisions and first-known events, returning auditable ledgers."""
    _, study_end = _validate(payload)
    source = deepcopy(payload)
    manifest = source["manifest"]
    opening_cash = _money(manifest["initial_cash"], "initial_cash")
    cash, reserved_cash = opening_cash, 0.0
    accounts: dict[str, dict[str, Any]] = {}
    attempts: set[str] = set()
    ledger: list[dict[str, Any]] = []
    decisions_out: list[dict[str, Any]] = []
    receipt_total = contribution_total = cost_total = 0.0
    events = sorted(source.get("events", []), key=lambda e: (_time(e["observed_at"], "observed_at"), e["event_id"]))
    events_by_id = {event["event_id"]: event for event in events}
    event_index = 0
    historically_identifiable = (
        manifest["evidence_class"] != "reconstructible_historical"
        or all(row["available"] is True and row["coverage"] == "complete"
               and _time(row["as_of"], "availability_matrix.as_of")
               < min((_time(decision["decision_at"], "decision_at")
                      for decision in source["decisions"]), default=study_end)
               for row in source["availability_matrix"])
    )
    if not historically_identifiable:
        decisions_out = [{
            "decision_id": row["decision_id"], "decision_at": row["decision_at"],
            "selected_candidate_id": None,
            "considered_candidate_ids": [candidate["candidate_id"] for candidate in row["candidates"]],
            "exclusions": {}, "reason": "unidentifiable_historical_evidence",
            "cash_after": round(opening_cash, 2), "available_cash_after": round(opening_cash, 2),
        } for row in source["decisions"]]
        return {
            "schema_version": RESULT_VERSION, "evidence_kind": manifest["evidence_class"],
            "research_conclusion": "unidentifiable_history", "input_hash": source["input_hash"],
            "manifest": manifest, "availability_matrix": source["availability_matrix"],
            "decisions": decisions_out, "accounts": [], "ledger": [],
            "summary": {"opening_cash": round(opening_cash, 2), "external_contributions": 0.0,
                        "cash_received": 0.0, "prop_fees_paid": 0.0,
                        "closing_cash": round(opening_cash, 2), "reserved_obligations": 0.0,
                        "available_cash": round(opening_cash, 2), "accounts_purchased": 0,
                        "terminal_accounts": 0, "censored_accounts": 0},
        }

    def add_ledger(event: dict[str, Any], kind: str, amount: float, account_id: str | None) -> None:
        ledger.append({"at": event["observed_at"], "event_at": event["event_at"], "kind": kind,
                       "amount": round(amount, 2), "account_id": account_id,
                       "cash_after": round(cash, 2), "reserved_after": round(reserved_cash, 2)})

    def apply_events(until: datetime, *, inclusive: bool) -> None:
        nonlocal cash, reserved_cash, event_index, receipt_total, contribution_total, cost_total
        while event_index < len(events):
            observed = _time(events[event_index]["observed_at"], "observed_at")
            if observed > until or (observed == until and not inclusive):
                break
            event = events[event_index]
            kind, account_id = event["kind"], event.get("account_id")
            account = accounts.get(account_id) if account_id else None
            if account_id and account is None:
                raise ValueError(f"event references unknown account: {account_id}")
            if account and event.get("strategy_id") not in (None, account["strategy_id"]):
                raise ValueError("continuing account strategy mutation is forbidden")
            amount = _money(event.get("amount", 0), "event.amount")
            if kind == "external_contribution":
                cash += amount
                contribution_total += amount
                add_ledger(event, kind, amount, None)
            elif kind == "payout_settled":
                if not account["pending_payout_amounts"]:
                    raise ValueError("settled payout has no pending request")
                if account["status"] == "terminal" and not account["pending_survives_failure"]:
                    raise ValueError("terminal account has no contract-authorized pending payout")
                requested = account["pending_payout_amounts"].pop(0)
                if not math.isclose(amount, requested, abs_tol=1e-8):
                    raise ValueError("settled payout does not match pending requested amount")
                cash += amount
                receipt_total += amount
                add_ledger(event, kind, amount, account_id)
            elif kind in COST_KINDS:
                release = min(amount, account["reserved_obligations"] if account else 0)
                if cash - reserved_cash + release + 1e-9 < amount:
                    raise ValueError(f"reserved or negative cash forbidden while applying {kind}")
                cash -= amount
                cost_total += amount
                if account:
                    account["reserved_obligations"] -= release
                reserved_cash -= release
                add_ledger(event, kind, -amount, account_id)
            elif kind == "obligation_released":
                release = min(amount, account["reserved_obligations"] if account else 0)
                if account:
                    account["reserved_obligations"] -= release
                reserved_cash -= release
                add_ledger(event, kind, 0, account_id)
            elif kind in TERMINAL_KINDS:
                if account["status"] == "terminal":
                    raise ValueError("account cannot receive repeated terminal events")
                account["pending_survives_failure"] = event.get("pending_survives_failure", False)
                if not account["pending_survives_failure"]:
                    account["pending_payout_amounts"] = []
                reserved_cash -= account["reserved_obligations"]
                account["reserved_obligations"] = 0.0
                account["status"] = "terminal"
                account["terminal_reason"] = kind
                account["terminal_observed_at"] = event["observed_at"]
                add_ledger(event, kind, 0, account_id)
            elif kind == "activation":
                if account["status"] == "terminal":
                    raise ValueError("terminal account cannot activate")
                identity = event.get("identity_contract", "continuing_account")
                if identity not in {"continuing_account", "new_funded_account"}:
                    raise ValueError("invalid activation identity contract")
                funded_strategy = event.get("funded_strategy_id")
                if identity == "continuing_account" and funded_strategy not in (None, account["strategy_id"]):
                    raise ValueError("continuing-account activation must preserve strategy")
                if identity == "new_funded_account" and funded_strategy:
                    available = _time(_required(event, "funded_strategy_available_at"), "funded_strategy_available_at")
                    if available >= observed:
                        raise ValueError("funded strategy was not available before activation observation")
                    fingerprint = _required(event, "funded_strategy_fingerprint")
                    parameters = _required(event, "funded_strategy_parameters")
                    if not isinstance(fingerprint, str) or not fingerprint or not isinstance(parameters, dict):
                        raise ValueError("new funded strategy requires parameters and fingerprint")
                    if event.get("ranking_policy_version") != CANONICAL_RANKING_POLICY_VERSION:
                        raise ValueError("new funded strategy requires canonical ranking provenance")
                    _digest(_required(event, "funded_snapshot_hash"), "funded_snapshot_hash")
                    _required(event, "funded_snapshot_id")
                    funded_account_id = str(_required(event, "funded_account_id"))
                    if funded_account_id in accounts:
                        raise ValueError("funded_account_id must be unique")
                    accounts[funded_account_id] = {
                        "account_id": funded_account_id, "attempt_id": account["attempt_id"],
                        "seat_id": account["seat_id"], "lineage_id": account["lineage_id"],
                        "predecessor_account_id": account_id, "strategy_id": funded_strategy,
                        "strategy_parameters": deepcopy(parameters),
                        "strategy_fingerprint": fingerprint,
                        "phase": "funded", "status": "open", "purchased_at": event["event_at"],
                        "reserved_obligations": account["reserved_obligations"],
                        "pending_payout_amounts": [], "pending_survives_failure": False,
                    }
                    account["reserved_obligations"] = 0.0
                    account["status"] = "terminal"
                    account["terminal_reason"] = "activated_to_new_funded_account"
                    account["terminal_observed_at"] = event["observed_at"]
                    account["successor_account_id"] = funded_account_id
                elif identity == "new_funded_account":
                    raise ValueError("new funded account requires an as-of funded strategy")
                else:
                    account["phase"] = "funded"
                add_ledger(event, kind, 0, account_id)
            elif kind == "payout_requested":
                if account["phase"] != "funded" or account["status"] == "terminal":
                    raise ValueError("payout request requires an open funded account")
                account["pending_payout_amounts"].append(amount)
                add_ledger(event, kind, 0, account_id)
            elif kind == "payout_refused":
                if not account["pending_payout_amounts"]:
                    raise ValueError("refused payout has no pending request")
                account["pending_payout_amounts"].pop(0)
                add_ledger(event, kind, 0, account_id)
            else:  # technical failures are non-cash audit events
                add_ledger(event, kind, 0, account_id)
            event_index += 1

    for decision in source["decisions"]:
        at = _time(decision["decision_at"], "decision_at")
        # Evidence first-known at exactly T is unavailable to the decision at T.
        apply_events(at, inclusive=False)
        exclusions: dict[str, list[str]] = {}
        eligible: list[dict[str, Any]] = []
        for candidate in decision["candidates"]:
            reasons = list(candidate["exclusion_reasons"])
            if _time(candidate["available_at"], "available_at") >= at:
                reasons.append("not_available_before_decision")
            if _time(candidate["discovered_at"], "discovered_at") >= at:
                reasons.append("discovered_after_cutoff")
            if _time(candidate["data_end"], "data_end") >= at:
                reasons.append("data_not_closed_before_decision")
            if not candidate["eligible"]:
                reasons.append("canonical_ineligible")
            # The canonical ranking contract owns how related failures affect
            # eligibility/rank. Replay only proves every cited observation was
            # actually knowable; it never invents a second statistical gate.
            for event_id in candidate.get("failure_observation_ids", []):
                evidence = events_by_id.get(event_id)
                if evidence is None or _time(evidence["observed_at"], "observed_at") >= at:
                    reasons.append("failure_evidence_not_available")
            reasons = sorted(set(reasons))
            if reasons:
                exclusions[candidate["candidate_id"]] = reasons
            else:
                eligible.append(candidate)
        eligible.sort(key=lambda c: (c["rank"], c["candidate_id"]))
        selected = None
        reason = "no_eligible_candidate"
        active_count = sum(a["status"] != "terminal" for a in accounts.values())
        if active_count >= manifest["max_concurrent_accounts"]:
            reason = "slot_budget_exhausted"
        elif eligible:
            candidate = eligible[0]
            purchase_fee = _money(candidate.get("purchase_fee", 0), "purchase_fee")
            reserve = _money(candidate.get("reserved_obligations", 0), "reserved_obligations")
            if cash - reserved_cash + 1e-9 < purchase_fee + reserve:
                reason = "insufficient_available_cash"
            else:
                account_id = str(decision.get("account_id") or f"account-{len(accounts) + 1}")
                attempt_id = str(decision.get("attempt_id") or f"attempt-{len(attempts) + 1}")
                if account_id in accounts or attempt_id in attempts:
                    raise ValueError("account_id and attempt_id must be unique")
                attempts.add(attempt_id)
                selected = candidate
                cash -= purchase_fee
                cost_total += purchase_fee
                reserved_cash += reserve
                accounts[account_id] = {
                    "account_id": account_id, "attempt_id": attempt_id, "seat_id": decision.get("seat_id"),
                    "lineage_id": decision.get("lineage_id", attempt_id), "strategy_id": candidate["candidate_id"],
                    "strategy_parameters": deepcopy(candidate.get("parameters")),
                    "strategy_fingerprint": candidate.get("strategy_fingerprint"), "phase": "evaluation",
                    "status": "open", "purchased_at": decision["decision_at"], "reserved_obligations": reserve,
                    "pending_payout_amounts": [],
                    "pending_survives_failure": False,
                }
                synthetic = {"observed_at": decision["decision_at"], "event_at": decision["decision_at"]}
                add_ledger(synthetic, "evaluation_purchase_fee", -purchase_fee, account_id)
                reason = "selected_canonical_rank"
        decisions_out.append({
            "decision_id": decision["decision_id"], "decision_at": decision["decision_at"],
            "selected_candidate_id": selected["candidate_id"] if selected else None,
            "considered_candidate_ids": [c["candidate_id"] for c in decision["candidates"]],
            "exclusions": exclusions, "reason": reason, "cash_after": round(cash, 2),
            "available_cash_after": round(cash - reserved_cash, 2),
        })
    apply_events(study_end, inclusive=True)
    expected_cash = opening_cash + contribution_total + receipt_total - cost_total
    if not math.isclose(cash, expected_cash, abs_tol=1e-8):
        raise RuntimeError("cash conservation failure")
    account_rows = list(accounts.values())
    for account in account_rows:
        if account["status"] == "open":
            account["status"] = "censored"
            account["terminal_reason"] = None
    return {
        "schema_version": RESULT_VERSION, "evidence_kind": manifest["evidence_class"],
        "research_conclusion": (
            "identified_historical" if manifest["evidence_class"] == "reconstructible_historical"
            else "counterfactual_only" if manifest["evidence_class"] == "synthetic_counterfactual"
            else "prospective_shadow_only"
        ),
        "input_hash": source["input_hash"], "manifest": manifest,
        "availability_matrix": source["availability_matrix"], "decisions": decisions_out,
        "accounts": account_rows, "ledger": ledger,
        "summary": {
            "opening_cash": round(opening_cash, 2), "external_contributions": round(contribution_total, 2),
            "cash_received": round(receipt_total, 2), "prop_fees_paid": round(cost_total, 2),
            "closing_cash": round(cash, 2), "reserved_obligations": round(reserved_cash, 2),
            "available_cash": round(cash - reserved_cash, 2), "accounts_purchased": len(accounts),
            "terminal_accounts": sum(a["status"] == "terminal" for a in account_rows),
            "censored_accounts": sum(a["status"] == "censored" for a in account_rows),
        },
    }
