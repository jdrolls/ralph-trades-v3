#!/usr/bin/env python3
"""Prepare and verify the corrected-economics inventory cutover (#1899).

This utility deliberately has a narrow authority boundary.  It reads a candidate
snapshot (JSON, or a caller supplied reader), writes only local manifest/checkpoint
files, and never updates ``live_strategies`` or ``prop_farm_accounts``.  The score
worker is represented in the work plan so an operator can run the existing,
reviewed worker with the exact target epoch; this script does not silently start a
production writer.

The immutable manifest contains candidate and assignment identities plus hashes,
but no account names, credentials, tokens, or connection strings.  Progress lives
in a separate checkpoint so an interrupted backfill can resume without changing
the evidence that was selected for the cutover.

Input format (the ``--input`` file is intentionally simple and fixture-friendly)::

    {"source_hashes": {"code": "...", "data": "..."},
     "rows": [{"winner_id": "w1", "firm": "apex", "account_size": 50000,
               "active_assignment": true, "edge_status": "edge_validated",
               "strategy_identity": {"instrument": "NQ"},
               "assignment_identity": {"sim_account_id": "sim-1"},
               "artifact_available": true}]}

``--publish`` is required to create files.  ``activate`` refuses to succeed unless
all active assignments and edge-validated shortlist rows are complete for the
same exact target epoch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = "inventory-cutover-v1"
DEFAULT_WORKER = "scripts/firm_score_worker.py"
CORRECTED_EPOCH_IDENTITY = {
    "objective_identity": "firm-score:eval-pass-plus-pa-net-cash:v1",
    "model_version": "firm-economic-evaluation-v2",
    "cost_model_version": "round-trip-cost/v2",
    "fill_model_version": "explicit-baseline-fill/v3",
    "rule_version": "firm-simulation-v3-declared-equity-path",
}
ACTIVE_ASSIGNMENT_STATES = frozenset({"active", "eval", "eval_passed", "funded", "pa"})
RAW_MODES = ("eval", "pa")
RAW_UNRECONCILABLE_MODE = "unknown_or_legacy"
CANONICAL_TRADING_DAY_SETS = {
    ("Mon", "Tue", "Wed", "Thu", "Fri"),
    ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri"),
    ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"),
}
_EPOCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_SECRET_KEY_RE = re.compile(
    r"(?:pass(word)?|secret|token|api[_-]?key|credential|dsn|database[_-]?url|private[_-]?key)",
    re.IGNORECASE,
)


class InventoryError(ValueError):
    """A fail-closed inventory or checkpoint error."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def validate_epoch(epoch: str) -> str:
    if not isinstance(epoch, str) or not _EPOCH_RE.fullmatch(epoch):
        raise InventoryError(
            "target epoch must be an exact non-empty identifier (letters, digits, .:_/- only)"
        )
    return epoch


def _safe_identity(value: Any) -> Any:
    """Keep identities useful while refusing secret-shaped keys recursively."""
    if isinstance(value, Mapping):
        return {
            str(k): _safe_identity(v)
            for k, v in sorted(value.items(), key=lambda pair: str(pair[0]))
            if not _SECRET_KEY_RE.search(str(k))
        }
    if isinstance(value, (list, tuple)):
        return [_safe_identity(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _require_public(value: Any) -> None:
    encoded = _canonical(value).lower()
    if any(word in encoded for word in ("password", "secret", "token", "api_key", "private_key")):
        raise InventoryError("manifest identity contains a secret-shaped value")


@dataclass(frozen=True)
class Candidate:
    key: str
    winner_id: str
    firm: str
    account_size: int
    priority: int
    cohort: str
    strategy_identity: dict[str, Any]
    assignment_identity: dict[str, Any]
    execution_identity: dict[str, Any]
    evidence_identity: dict[str, Any]
    assignment_issues: tuple[str, ...]
    worker_args: tuple[str, ...]


def _is_active_assignment(row: Mapping[str, Any]) -> bool:
    return bool(row.get("active_assignment")) or row.get("assignment_status") in ACTIVE_ASSIGNMENT_STATES


def _allows_incomplete_identity(row: Mapping[str, Any]) -> bool:
    """Return whether a source view may be retained as a deferred placeholder.

    The DB capture intentionally keeps every active seat and every shortlisted
    winner, even when a join cannot reconstruct its complete identity.  Such
    rows are useful for denominator/accounting purposes but must never produce
    worker arguments or become activation-complete.
    """
    return _is_active_assignment(row) or bool(row.get("shortlist")) or row.get("edge_status") == "edge_validated"


def _assignment_value(row: Mapping[str, Any], assignment: Mapping[str, Any], *names: str) -> Any:
    """Read canonical assignment fields from a nested identity or DB-shaped row."""
    for name in names:
        value = assignment.get(name)
        if value is None and name in row:
            value = row.get(name)
        if value is not None and value != "":
            return value
    return None


def _canonical_trading_days(value: Any) -> tuple[str, ...] | None:
    if isinstance(value, str):
        value = tuple(part.strip() for part in value.split(",") if part.strip())
    elif isinstance(value, (list, tuple)):
        value = tuple(str(part).strip() for part in value if str(part).strip())
    else:
        return None
    return value if value in CANONICAL_TRADING_DAY_SETS else None


def _normalized_assignment(row: Mapping[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return public seat identity and fail-closed validation issues.

    The inventory is intentionally stricter than the legacy leaderboard shape:
    an active seat must be a single, completely addressable assignment.  A
    missing field is deferred later, rather than silently becoming a winner-wide
    identity or being allowed to activate.
    """
    supplied = _safe_identity(row.get("assignment_identity", {}))
    assignment = dict(supplied) if isinstance(supplied, Mapping) else {}
    fields = {
        "winner_id": row.get("winner_id"),
        "firm": row.get("firm"),
        "account_size": row.get("account_size"),
        "assigned_contract_size": _assignment_value(
            row, assignment, "assigned_contract_size", "contract_size", "contracts"
        ),
        "session_start": _assignment_value(row, assignment, "session_start"),
        "session_end": _assignment_value(row, assignment, "session_end"),
        "trading_days": _assignment_value(row, assignment, "trading_days"),
        "is_enabled": _assignment_value(row, assignment, "is_enabled", "enabled"),
        "sim_account_active": _assignment_value(
            row, assignment, "sim_account_active", "sim_active", "liveness"
        ),
        "sim_account_id": _assignment_value(row, assignment, "sim_account_id"),
        "prop_account_id": _assignment_value(row, assignment, "prop_account_id"),
        "prop_winner_id": _assignment_value(row, assignment, "prop_winner_id"),
        "live_strategy_id": _assignment_value(
            row, assignment, "live_strategy_id", "strategy_id", "strategy_lineage_id"
        ),
        "live_strategy_count": _assignment_value(row, assignment, "live_strategy_count"),
        "strategy_type_id": _assignment_value(row, assignment, "strategy_type_id"),
    }
    for name, value in fields.items():
        if value is not None:
            assignment[name] = _safe_identity(value)

    issues: list[str] = []
    required = (
        "winner_id", "firm", "account_size", "assigned_contract_size", "session_start",
        "session_end", "trading_days", "is_enabled", "sim_account_active", "sim_account_id",
        "prop_account_id", "prop_winner_id", "live_strategy_id", "strategy_type_id",
    )
    for name in required:
        value = fields[name]
        if value is None or value == "" or (name == "trading_days" and _canonical_trading_days(value) is None):
            issues.append(f"missing_{name}")
    if fields["trading_days"] is not None and _canonical_trading_days(fields["trading_days"]) is None:
        issues.append("unknown_or_custom_trading_days")
    if fields["prop_winner_id"] is not None and str(fields["prop_winner_id"]) != str(row.get("winner_id")):
        issues.append("prop_winner_mismatch")
    if isinstance(fields["live_strategy_id"], (list, tuple, set)):
        issues.append("multiple_live_strategy_ids")
    if isinstance(fields["strategy_type_id"], (list, tuple, set)):
        issues.append("multiple_strategy_type_ids")
    if fields["live_strategy_count"] is not None:
        try:
            if int(fields["live_strategy_count"]) != 1:
                issues.append("multiple_or_missing_live_strategy_mapping")
        except (TypeError, ValueError):
            issues.append("invalid_live_strategy_count")
    if fields["is_enabled"] is not None and not isinstance(fields["is_enabled"], bool):
        issues.append("is_enabled_not_boolean")
    if fields["sim_account_active"] is not None and not isinstance(fields["sim_account_active"], bool):
        issues.append("sim_account_active_not_boolean")
    return assignment, tuple(sorted(set(issues)))


def _assignment_key_identity(row: Mapping[str, Any], ambiguous_hint: str | None = None) -> Any:
    assignment, _ = _normalized_assignment(row)
    if not any(name in assignment for name in ("sim_account_id", "prop_account_id", "live_strategy_id")):
        if ambiguous_hint is not None:
            return {"unidentified_row": ambiguous_hint}
    if assignment:
        return assignment
    # Keep an unidentifiable seat as its own deterministic row.  This is only a
    # dedupe key; validation below still defers it and never permits activation.
    return _safe_identity({str(k): v for k, v in row.items() if str(k) != "coverage_status"})


def _row_key(row: Mapping[str, Any], *, ambiguous_hint: str | None = None) -> str:
    winner = str(row.get("winner_id") or "").strip()
    firm = str(row.get("firm") or "").strip()
    try:
        size = int(row.get("account_size"))
    except (TypeError, ValueError) as exc:
        if _allows_incomplete_identity(row):
            size = 0
        else:
            raise InventoryError("each row needs an integer account_size") from exc
    if _is_active_assignment(row):
        # Active prop rows are seat records even when their winner/live mapping
        # is absent.  Placeholder fields are never sent to a worker and status
        # validation below marks the row deferred.
        base = f"{winner or '<unassigned>'}|{firm or '<unknown-firm>'}|{size if size > 0 else '<unknown-size>'}"
        return f"{base}|seat:{sha256_json(_assignment_key_identity(row, ambiguous_hint))[:16]}"
    if _allows_incomplete_identity(row) and (not winner or not firm or size <= 0):
        base = f"{winner or '<unassigned>'}|{firm or '<unknown-firm>'}|{size if size > 0 else '<unknown-size>'}"
        return f"{base}|candidate:{sha256_json(_safe_identity(dict(row)))[:16]}"
    if not winner or not firm or size <= 0:
        raise InventoryError("each row needs winner_id, firm, and positive account_size")
    base = f"{winner}|{firm}|{size}"
    return base


def _priority(row: Mapping[str, Any]) -> tuple[int, str]:
    if _is_active_assignment(row):
        return 0, "active_assignment"
    if bool(row.get("shortlist")) or row.get("edge_status") == "edge_validated":
        return 1, "edge_validated_shortlist"
    if row.get("archived") or row.get("status") == "archived":
        return 3, "archived"
    return 2, "nonarchived"


def _worker_args(row: Mapping[str, Any], target_epoch: str, worker: str) -> tuple[str, ...]:
    try:
        firm = str(row["firm"]).strip()
        account_size = int(row["account_size"])
        winner_id = str(row["winner_id"]).strip()
    except (KeyError, TypeError, ValueError):
        return ()
    if not firm or not winner_id or account_size <= 0:
        return ()
    args = [worker, "--run-mode", "backfill", "--firm", firm,
            "--account-sizes", str(account_size),
            "--target-epoch", target_epoch,
            "--winner-id", winner_id,
            "--include-honest-floor-failures"]
    if row.get("archived") or row.get("status") == "archived":
        args.append("--include-archived")
    return tuple(args)


def normalize_rows(rows: Iterable[Mapping[str, Any]], target_epoch: str, worker: str = DEFAULT_WORKER) -> list[Candidate]:
    """Normalize and stably deduplicate inventory rows.

    If a candidate appears in multiple source views, the highest-priority view wins;
    active assignment identity is never replaced by a leaderboard copy.
    """
    validate_epoch(target_epoch)
    result: dict[str, Candidate] = {}
    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping):
            raise InventoryError("inventory rows must be objects")
        key = _row_key(raw, ambiguous_hint=str(index))
        priority, cohort = _priority(raw)
        winner = str(raw.get("winner_id") or "<unassigned>").strip()
        firm = str(raw.get("firm") or "<unknown-firm>").strip()
        try:
            size = int(raw.get("account_size"))
        except (TypeError, ValueError):
            size = 0
        if not _allows_incomplete_identity(raw) and (not winner or not firm or size <= 0):
            raise InventoryError("each row needs winner_id, firm, and positive account_size")
        supplied_strategy = raw.get("strategy_identity")
        strategy = _safe_identity(supplied_strategy if isinstance(supplied_strategy, Mapping) else {
            "strategy_type_id": raw.get("strategy_type_id"),
            "instrument_id": raw.get("instrument_id"),
            "parameters": raw.get("strategy_parameters"),
            "parameters_hash": raw.get("parameters_hash"),
            "winner_mode": raw.get("winner_mode"),
        })
        assignment, assignment_issues = _normalized_assignment(raw) if _is_active_assignment(raw) else (
            _safe_identity(raw.get("assignment_identity", {})), ()
        )
        if not isinstance(assignment, Mapping):
            assignment = {}
        supplied_execution = raw.get("execution_identity")
        execution = _safe_identity(supplied_execution if isinstance(supplied_execution, Mapping) else {
            "source_contract_policy": raw.get("source_contract_policy"),
            "fill_model_version": raw.get("fill_model_version"),
            "calendar_version": raw.get("calendar_version"),
            "rule_version": raw.get("rule_version"),
            "metric_version": raw.get("metric_version"),
        })
        evidence = _safe_identity({
            "edge_status": raw.get("edge_status"),
            "edge_reason": raw.get("edge_reason"),
            "source_run_id": raw.get("source_run_id"),
            "source_optimization_mode": raw.get("source_optimization_mode"),
            "source_code_revision": raw.get("source_code_revision"),
            "source_dataset_hash": raw.get("source_dataset_hash"),
            "source_objective_identity": raw.get("source_objective_identity"),
            "source_data_start": raw.get("source_data_start"),
            "source_data_end": raw.get("source_data_end"),
            "existing_scored_at": raw.get("existing_scored_at"),
            "existing_score_data_end": raw.get("existing_score_data_end"),
            "existing_score_error": raw.get("existing_score_error"),
            "existing_publication_status": raw.get("existing_publication_status"),
            "artifact_hash": raw.get("artifact_hash"),
            "score_epoch": raw.get("score_epoch"),
            "score_version": raw.get("score_version"),
            "economic_evaluation_key": raw.get("economic_evaluation_key"),
            "source_snapshot_hash": raw.get("source_snapshot_hash"),
            "source_revision": raw.get("source_revision"),
        })
        for value in (strategy, assignment, execution, evidence):
            _require_public(value)
        candidate = Candidate(
            key=key, winner_id=winner, firm=firm, account_size=size,
            priority=priority, cohort=cohort,
            strategy_identity=dict(strategy), assignment_identity=dict(assignment),
            execution_identity=dict(execution),
            evidence_identity=dict(evidence), worker_args=_worker_args(raw, target_epoch, worker),
            assignment_issues=assignment_issues,
        )
        old = result.get(key)
        if old is None or (
            candidate.priority, candidate.cohort, len(candidate.assignment_issues)
        ) < (old.priority, old.cohort, len(old.assignment_issues)):
            result[key] = candidate
    return sorted(result.values(), key=lambda item: (item.priority, item.cohort, item.key))


def _complete_evidence_valid(value: Mapping[str, Any], target_epoch: str, *, require_score_epoch: bool = False) -> bool:
    required = (
        value.get("economic_evaluation_key"),
        value.get("source_snapshot_hash"),
        value.get("source_revision"),
    )
    if not all(isinstance(item, str) and item.strip() for item in required):
        return False
    score_epoch = value.get("score_epoch")
    if require_score_epoch and score_epoch != target_epoch:
        return False
    return score_epoch in (None, target_epoch)


def _initial_status(raw: Mapping[str, Any], target_epoch: str) -> tuple[str, str | None]:
    if _is_active_assignment(raw):
        _, assignment_issues = _normalized_assignment(raw)
        if assignment_issues:
            return "deferred", "ambiguous_or_incomplete_active_assignment:" + ",".join(assignment_issues)
    if bool(raw.get("shortlist")) or raw.get("edge_status") == "edge_validated":
        missing = [name for name in ("winner_id", "firm", "account_size")
                   if raw.get(name) in (None, "")]
        try:
            if raw.get("account_size") is not None and int(raw.get("account_size")) <= 0:
                missing.append("account_size")
        except (TypeError, ValueError):
            missing.append("account_size")
        if missing:
            return "deferred", "incomplete_prioritized_identity:" + ",".join(sorted(set(missing)))
    supplied = str(raw.get("coverage_status", raw.get("status", ""))).lower()
    if supplied == "complete":
        if _complete_evidence_valid(raw, target_epoch, require_score_epoch=True):
            return "complete", "existing_immutable_evaluation_at_target_epoch"
        return "error", "complete_claim_missing_or_mismatched_immutable_evidence_identity"
    if supplied in {"pending", "deferred", "error"}:
        reason = raw.get("coverage_reason") or raw.get("reason")
        return supplied, str(reason) if reason is not None else None
    if raw.get("score_epoch") == target_epoch:
        if _complete_evidence_valid(raw, target_epoch, require_score_epoch=True):
            return "complete", "existing_immutable_evaluation_at_target_epoch"
        return "error", "target_epoch_claim_missing_immutable_evidence_identity"
    if raw.get("error_reason"):
        return "error", str(raw["error_reason"])
    if raw.get("deferred_reason"):
        return "deferred", str(raw["deferred_reason"])
    if raw.get("artifact_available") is False:
        return "deferred", "missing_input_artifact"
    return "pending", None


def build_manifest(
    snapshot: Mapping[str, Any], target_epoch: str, *, worker: str = DEFAULT_WORKER,
    generated_at: str | None = None, batch_size: int = 100,
) -> dict[str, Any]:
    """Build the immutable portion and initial coverage of a manifest."""
    validate_epoch(target_epoch)
    if snapshot.get("schema_version") == SCHEMA_VERSION + "-db-capture":
        if snapshot.get("target_epoch") != target_epoch:
            raise InventoryError("DB capture target epoch does not match requested manifest epoch")
        snapshot = capture_to_snapshot(snapshot)
    if not isinstance(batch_size, int) or batch_size < 1:
        raise InventoryError("batch_size must be a positive integer")
    raw_rows = snapshot.get("rows", [])
    if not isinstance(raw_rows, list):
        raise InventoryError("snapshot.rows must be a list")
    candidates = normalize_rows(raw_rows, target_epoch, worker)
    source_hashes = _safe_identity(snapshot.get("source_hashes", {}))
    config_hashes = _safe_identity(snapshot.get("config_hashes", {}))
    data_hashes = _safe_identity(snapshot.get("data_hashes", {}))
    for value in (source_hashes, config_hashes, data_hashes):
        _require_public(value)
    rows_by_key: dict[str, Mapping[str, Any]] = {}
    for index, raw in enumerate(raw_rows):
        key = _row_key(raw, ambiguous_hint=str(index))
        old = rows_by_key.get(key)
        # Status comes from the same highest-priority source as the identity.  A
        # lower-priority leaderboard copy must not downgrade an active seat.
        raw_rank = (_priority(raw)[0], len(_normalized_assignment(raw)[1]) if _is_active_assignment(raw) else 0)
        old_rank = (
            (_priority(old)[0], len(_normalized_assignment(old)[1]) if _is_active_assignment(old) else 0)
            if old is not None else None
        )
        if old is None or raw_rank < old_rank:
            rows_by_key[key] = raw
    coverage: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        status, reason = _initial_status(rows_by_key.get(candidate.key, {}), target_epoch)
        coverage[candidate.key] = {"status": status, "reason": reason}
    immutable = {
        "schema_version": SCHEMA_VERSION,
        "target_epoch": target_epoch,
        "source_hashes": source_hashes,
        "config_hashes": config_hashes,
        "data_hashes": data_hashes,
        "worker": worker,
        "batch_size": batch_size,
        "candidates": [asdict(candidate) for candidate in candidates],
    }
    if "capture_identity" in snapshot:
        immutable["capture_identity"] = _safe_identity(snapshot["capture_identity"])
    # worker_args are tuples in Python but lists in JSON; canonicalize before hashing.
    immutable_hash = sha256_json(immutable)
    manifest = {
        **immutable,
        "manifest_hash": immutable_hash,
        "created_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "coverage": coverage,
    }
    return manifest


def coverage_summary(manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None = None) -> dict[str, Any]:
    entries = dict(manifest.get("coverage", {}))
    if checkpoint:
        entries.update(checkpoint.get("coverage", {}))
    counts = {name: 0 for name in ("complete", "pending", "deferred", "error")}
    priority_counts = {"complete": 0, "pending": 0, "deferred": 0, "error": 0}
    priorities = {str(row["key"]): int(row["priority"]) for row in manifest.get("candidates", [])}
    for key, entry in entries.items():
        status = entry.get("status")
        if status not in counts:
            raise InventoryError(f"invalid coverage status for {key}: {status!r}")
        counts[status] += 1
        if priorities.get(key, 99) <= 1:
            priority_counts[status] += 1
    required = sum(1 for priority in priorities.values() if priority <= 1)
    priority_resolved = not any(
        priorities.get(key, 99) <= 1
        and (
            entry.get("status") in {"pending", "error"}
            or (entry.get("status") == "deferred" and not entry.get("reason"))
        )
        for key, entry in entries.items()
    )
    return {
        "total": len(priorities), "counts": counts,
        "priority_required": required, "priority_counts": priority_counts,
        "priority_complete": priority_counts["complete"] == required
        and not any(priority_counts[s] for s in ("pending", "deferred", "error")),
        "priority_resolved": priority_resolved,
    }


def checkpoint_for(manifest: Mapping[str, Any], updates: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Create a checkpoint bound to the immutable manifest hash and exact epoch."""
    allowed = {"complete", "pending", "deferred", "error"}
    known = {str(row["key"]) for row in manifest.get("candidates", [])}
    coverage: dict[str, dict[str, Any]] = {}
    for key, entry in updates.items():
        if key not in known:
            raise InventoryError(f"checkpoint contains unknown candidate {key}")
        status = entry.get("status")
        if status not in allowed:
            raise InventoryError(f"invalid checkpoint status for {key}: {status!r}")
        if status in {"deferred", "error"} and not str(entry.get("reason") or "").strip():
            raise InventoryError(f"{status} checkpoint for {key} needs a specific reason")
        evidence = _safe_identity(entry.get("evidence", {}))
        if status == "complete":
            required = (
                evidence.get("score_epoch") if isinstance(evidence, Mapping) else None,
                evidence.get("economic_evaluation_key") if isinstance(evidence, Mapping) else None,
                evidence.get("source_snapshot_hash") if isinstance(evidence, Mapping) else None,
                evidence.get("source_revision") if isinstance(evidence, Mapping) else None,
            )
            if not all(isinstance(value, str) and value.strip() for value in required) or required[0] != manifest["target_epoch"]:
                raise InventoryError(
                    f"complete checkpoint for {key} needs exact target-epoch immutable economic evidence identity"
                )
        coverage[key] = {
            "status": status,
            "reason": entry.get("reason"),
            "evidence": evidence,
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "manifest_hash": manifest["manifest_hash"],
        "target_epoch": manifest["target_epoch"],
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "coverage": coverage,
        "summary": coverage_summary(manifest, {"coverage": coverage}),
    }


def _validate_manifest_binding(
    manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None = None,
) -> None:
    """Validate immutable manifest/checkpoint identity without requiring completion."""
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise InventoryError("unsupported manifest schema")
    validate_epoch(str(manifest.get("target_epoch", "")))
    immutable = {key: manifest.get(key) for key in (
        "schema_version", "target_epoch", "source_hashes", "config_hashes", "data_hashes", "worker", "batch_size", "candidates"
    )}
    if "capture_identity" in manifest:
        immutable["capture_identity"] = manifest["capture_identity"]
    if sha256_json(immutable) != manifest.get("manifest_hash"):
        raise InventoryError("manifest hash mismatch; immutable inventory was changed")
    if checkpoint is not None:
        if checkpoint.get("manifest_hash") != manifest.get("manifest_hash"):
            raise InventoryError("checkpoint is for a different manifest")
        if checkpoint.get("target_epoch") != manifest.get("target_epoch"):
            raise InventoryError("checkpoint target epoch mismatch")


def verify_activation(manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None = None) -> dict[str, Any]:
    _validate_manifest_binding(manifest, checkpoint)
    entries = dict(manifest.get("coverage", {}))
    if checkpoint:
        entries.update(checkpoint.get("coverage", {}))
    candidate_by_key = {str(item["key"]): item for item in manifest.get("candidates", [])}
    for key, entry in entries.items():
        if entry.get("status") != "complete":
            continue
        evidence = entry.get("evidence") or candidate_by_key.get(key, {}).get("evidence_identity", {})
        if not isinstance(evidence, Mapping) or not _complete_evidence_valid(
            evidence, str(manifest["target_epoch"]), require_score_epoch=True
        ):
            raise InventoryError(f"complete coverage for {key} lacks immutable evaluation evidence")
    summary = coverage_summary(manifest, checkpoint)
    if not summary["priority_resolved"]:
        raise InventoryError(
            "activation refused: priority coverage still has pending, unexplained, or errored rows"
        )
    return summary


def reconcile_checkpoint(
    db: Any, manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Rebuild resumable coverage from the epoch-keyed database evidence.

    This is a read-only reconciliation.  It binds the database epoch to the
    immutable manifest source identity, maps one score result to every matching
    active seat, and never trusts a published cache row without its immutable
    evaluation identity.
    """
    _validate_manifest_binding(manifest, checkpoint)
    target_epoch = str(manifest["target_epoch"])
    source = _manifest_source_identity(manifest)
    epoch_rows = _db_rows(_db_execute(db, """
        SELECT id, epoch_key, state, objective_identity, model_version,
               cost_model_version, fill_model_version, rule_version, source_revision,
               source_snapshot_id, source_snapshot_hash
          FROM public.economic_model_epoch_current_state
         WHERE epoch_key = :target_epoch
           AND state IN ('prepared', 'activated')
    """, {"target_epoch": target_epoch}))
    if len(epoch_rows) != 1:
        raise InventoryError(f"expected one prepared/active DB epoch for {target_epoch}")
    epoch = epoch_rows[0]
    for field in ("source_revision", "source_snapshot_id", "source_snapshot_hash"):
        if str(epoch.get(field) or "") != source[field]:
            raise InventoryError(f"DB epoch {target_epoch} {field} does not match manifest")
    for field, expected in CORRECTED_EPOCH_IDENTITY.items():
        if str(epoch.get(field) or "") != expected:
            raise InventoryError(
                f"DB epoch {target_epoch} {field} is not corrected identity {expected!r}"
            )

    result_rows = _db_rows(_db_execute(db, """
        SELECT s.winner_id::text AS winner_id, s.firm::text AS firm,
               s.account_size::bigint AS account_size,
               s.economic_publication_status::text AS publication_status,
               s.error_message::text AS error_message,
               e.evaluation_key::text AS economic_evaluation_key,
               e.source_snapshot_hash::text AS source_snapshot_hash,
               e.source_revision::text AS source_revision
          FROM public.winner_firm_score_epoch_results s
          LEFT JOIN public.winner_economic_evaluations e
            ON e.id = s.economic_evaluation_id
         WHERE s.economic_epoch_id = :epoch_id
    """, {"epoch_id": epoch["id"]}))
    by_identity = {
        (str(row.get("winner_id") or ""), str(row.get("firm") or ""), int(row.get("account_size") or 0)): row
        for row in result_rows
    }
    updates: dict[str, Mapping[str, Any]] = dict(
        checkpoint.get("coverage", {}) if checkpoint else {}
    )
    for candidate in manifest.get("candidates", []):
        identity = (
            str(candidate.get("winner_id") or ""), str(candidate.get("firm") or ""),
            int(candidate.get("account_size") or 0),
        )
        row = by_identity.get(identity)
        if row is None:
            continue
        publication_status = str(row.get("publication_status") or "")
        if publication_status == "published":
            updates[str(candidate["key"])] = {
                "status": "complete",
                "reason": "database_epoch_result_published",
                "evidence": {
                    "score_epoch": target_epoch,
                    "economic_evaluation_key": row.get("economic_evaluation_key"),
                    "source_snapshot_hash": row.get("source_snapshot_hash"),
                    "source_revision": row.get("source_revision"),
                },
            }
        elif publication_status in {"deferred", "error"}:
            updates[str(candidate["key"])] = {
                "status": publication_status,
                "reason": str(row.get("error_message") or f"database_{publication_status}"),
            }
        else:
            updates[str(candidate["key"])] = {
                "status": "pending",
                "reason": f"database_publication_status:{publication_status or 'missing'}",
            }
    return checkpoint_for(manifest, updates)


def _result_map(value: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    if isinstance(value, Mapping):
        # Accept either {candidate_key: result} or {results: [...]} for a
        # fixture-friendly report interface.
        value = value.get("results", value)
        if isinstance(value, Mapping):
            return {str(key): item for key, item in value.items() if isinstance(item, Mapping)}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        output = {}
        for item in value:
            if not isinstance(item, Mapping):
                raise InventoryError("evaluation report rows must be objects")
            key = item.get("candidate_key", item.get("key"))
            if not isinstance(key, str) or not key:
                raise InventoryError("evaluation report row needs candidate_key")
            output[key] = item
        return output
    raise InventoryError("evaluation report must be an object or list")


def _validate_report_result(result: Mapping[str, Any], key: str, target_epoch: str, role: str) -> None:
    result_key = result.get("candidate_key", result.get("key"))
    if result_key != key:
        raise InventoryError(f"{role} result key mismatch for {key}")
    if role in {"new", "fresh"} and result.get("target_epoch") != target_epoch:
        raise InventoryError(f"{role} result for {key} is for a different target epoch")
    if role == "old" and not isinstance(result.get("target_epoch"), str):
        raise InventoryError(f"old result for {key} needs its source target epoch")
    if "window" not in result:
        raise InventoryError(f"{role} result for {key} needs an evaluation window")


def build_attribution_report(
    manifest: Mapping[str, Any], old_results: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    new_results: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    fresh_results: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a same-window paired and fresh-window attribution report.

    Results are references/metrics only; the report does not copy raw trades.
    A row is paired only when both old and new evidence names the same candidate
    and exact window.  Missing or mismatched rows remain visible in the
    denominator and cannot be mistaken for a zero effect.
    """
    validate_epoch(str(manifest.get("target_epoch", "")))
    candidates = {str(item["key"]): item for item in manifest.get("candidates", [])}
    old = _result_map(old_results)
    new = _result_map(new_results)
    fresh = _result_map(fresh_results) if fresh_results is not None else {}
    rows: list[dict[str, Any]] = []
    for key, candidate in sorted(candidates.items(), key=lambda pair: (pair[1]["priority"], pair[0])):
        old_item, new_item, fresh_item = old.get(key), new.get(key), fresh.get(key)
        if old_item:
            _validate_report_result(old_item, key, str(manifest["target_epoch"]), "old")
        if new_item:
            _validate_report_result(new_item, key, str(manifest["target_epoch"]), "new")
        if fresh_item:
            _validate_report_result(fresh_item, key, str(manifest["target_epoch"]), "fresh")
        paired = bool(old_item and new_item and old_item["window"] == new_item["window"])
        fresh_paired = bool(new_item and fresh_item and new_item["window"] != fresh_item["window"])
        row = {
            "candidate_key": key,
            "winner_id": candidate["winner_id"],
            "cohort": candidate["cohort"],
            "priority": candidate["priority"],
            "old": old_item,
            "new": new_item,
            "fresh": fresh_item,
            "paired_same_window": paired,
            "fresh_window_paired": fresh_paired,
        }
        if paired:
            row["same_window"] = old_item["window"]
            row["attribution"] = _metric_delta(old_item, new_item)
        if fresh_paired:
            row["fresh_window"] = fresh_item["window"]
            row["fresh_attribution"] = _metric_delta(new_item, fresh_item)
        rows.append(row)
    return {
        "schema_version": SCHEMA_VERSION + "-attribution",
        "manifest_hash": manifest.get("manifest_hash"),
        "target_epoch": manifest["target_epoch"],
        "denominator": len(candidates),
        "paired_same_window": sum(1 for item in rows if item["paired_same_window"]),
        "fresh_window_paired": sum(1 for item in rows if item["fresh_window_paired"]),
        "unpaired": sum(1 for item in rows if not item["paired_same_window"]),
        "by_cohort": {
            cohort: {
                "denominator": sum(1 for item in rows if item["cohort"] == cohort),
                "paired_same_window": sum(1 for item in rows if item["cohort"] == cohort and item["paired_same_window"]),
            }
            for cohort in sorted({str(item["cohort"]) for item in rows})
        },
        "rows": rows,
    }


def _metric_delta(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, float]:
    delta: dict[str, float] = {}
    old_metrics = old.get("metrics", {})
    new_metrics = new.get("metrics", {})
    if not isinstance(old_metrics, Mapping) or not isinstance(new_metrics, Mapping):
        return delta
    for name in sorted(set(old_metrics) & set(new_metrics)):
        left, right = old_metrics[name], new_metrics[name]
        if isinstance(left, (int, float)) and not isinstance(left, bool) and isinstance(right, (int, float)) and not isinstance(right, bool):
            delta[str(name)] = float(right) - float(left)
    return delta


# These queries deliberately return aggregate count/digest rows for unbounded
# populations.  They never json_aggregate raw runs/trials.  Every runs query is
# mode-scoped so eval and PA workers cannot consume each other's population.
RAW_RUNS_DIGEST_SQL = """
SELECT COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', r.id::text, r.strategy_type_id::text,
           r.instrument_id::text, r.parameter_hash::text, r.dataset_hash::text,
           r.code_revision::text)), '' ORDER BY r.id), '')) AS digest
FROM runs r
WHERE r.optimization_mode = :mode
"""
RAW_RUNS_UNRECONCILABLE_SQL = """
SELECT COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', r.id::text, r.strategy_type_id::text,
           r.instrument_id::text, r.parameter_hash::text, r.dataset_hash::text,
           r.code_revision::text, r.optimization_mode::text)), '' ORDER BY r.id), '')) AS digest
FROM runs r
WHERE r.optimization_mode IS NULL OR r.optimization_mode NOT IN ('eval', 'pa')
"""
RUN_PROVENANCE_DIGEST_SQL = """
SELECT COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', r.code_revision::text,
           r.dataset_hash::text, md5(COALESCE(r.dataset_manifest::text, '')),
           r.objective_identity::text, r.source_contract_policy::text,
           r.fill_model_version::text, r.calendar_version::text, r.rule_version::text,
           r.metric_version::text)), '' ORDER BY r.id), '')) AS digest
FROM runs r
WHERE r.optimization_mode = :mode
"""
RUN_PROVENANCE_DISTRIBUTION_SQL = """
SELECT r.code_revision::text AS code_revision, r.dataset_hash::text AS dataset_hash,
       r.objective_identity::text AS objective_identity,
       r.source_contract_policy::text AS source_contract_policy,
       r.fill_model_version::text AS fill_model_version,
       r.calendar_version::text AS calendar_version,
       r.rule_version::text AS rule_version,
       r.metric_version::text AS metric_version, COUNT(*)::bigint AS row_count
FROM runs r
WHERE r.optimization_mode = :mode
GROUP BY r.code_revision, r.dataset_hash, r.objective_identity,
         r.source_contract_policy, r.fill_model_version, r.calendar_version,
         r.rule_version, r.metric_version
ORDER BY r.code_revision, r.dataset_hash, r.objective_identity
"""
ACTIVE_ASSIGNMENTS_SQL = """
SELECT ls.live_strategy_id::text AS live_strategy_id,
       ls.live_strategy_count::int AS live_strategy_count,
       pfa.winner_id::text AS winner_id, pfa.firm::text AS firm,
       pfa.account_size::bigint AS account_size,
       ls.contract_size::numeric AS assigned_contract_size,
       ls.session_start::text AS session_start, ls.session_end::text AS session_end,
       ls.trading_days AS trading_days, ls.is_enabled AS is_enabled,
       sa.id::text AS sim_account_id, sa.is_active AS sim_account_active,
       pfa.id::text AS prop_account_id, pfa.winner_id::text AS prop_winner_id,
       w.strategy_type_id::text AS strategy_type_id,
       w.instrument_id::text AS instrument_id,
       w.parameters AS strategy_parameters,
       md5(COALESCE(w.parameters::text, '')) AS parameters_hash,
       w.winner_mode::text AS winner_mode,
       w.run_id::text AS source_run_id,
       r.optimization_mode::text AS source_optimization_mode,
       r.code_revision::text AS source_code_revision,
       r.dataset_hash::text AS source_dataset_hash,
       r.objective_identity::text AS source_objective_identity,
       r.source_contract_policy::text AS source_contract_policy,
       r.fill_model_version::text AS fill_model_version,
       r.calendar_version::text AS calendar_version,
       r.rule_version::text AS rule_version,
       r.metric_version::text AS metric_version,
       r.evaluated_start::text AS source_data_start,
       r.evaluated_end::text AS source_data_end,
       wfs.score_version::int AS score_version,
       wfs.scored_at::text AS existing_scored_at,
       wfs.data_end_timestamp::text AS existing_score_data_end,
       wfs.error_message::text AS existing_score_error,
       wfs.economic_publication_status::text AS existing_publication_status,
       we.evaluation_key::text AS economic_evaluation_key,
       we.source_snapshot_hash::text AS source_snapshot_hash,
       we.source_revision::text AS source_revision,
       pfa.status::text AS prop_status
FROM prop_farm_accounts pfa
LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
LEFT JOIN LATERAL (
    SELECT MIN(ls0.id) AS live_strategy_id, COUNT(ls0.id) AS live_strategy_count,
           BOOL_OR(ls0.is_enabled) AS is_enabled,
           MAX(ls0.contract_size) AS contract_size,
           MIN(ls0.session_start)::text AS session_start,
           MAX(ls0.session_end)::text AS session_end,
           MIN(ls0.trading_days) AS trading_days
    FROM live_strategies ls0
    WHERE ls0.sim_account_id = pfa.sim_account_id
      AND ls0.winner_id = pfa.winner_id
) ls ON TRUE
LEFT JOIN winners w ON w.id = pfa.winner_id
LEFT JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
LEFT JOIN winner_firm_scores wfs
  ON wfs.winner_id = pfa.winner_id
 AND wfs.firm = pfa.firm
 AND wfs.account_size = pfa.account_size
LEFT JOIN winner_economic_evaluations we ON we.id = wfs.economic_evaluation_id
WHERE pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded')
ORDER BY pfa.id
"""
PRIORITIZED_WINNERS_SQL = """
SELECT w.id::text AS winner_id, fs.firm::text AS firm,
       fs.account_size::bigint AS account_size,
       w.strategy_type_id::text AS strategy_type_id,
       w.instrument_id::text AS instrument_id, w.run_id::text AS source_run_id,
       w.parameters AS strategy_parameters,
       md5(COALESCE(w.parameters::text, '')) AS parameters_hash,
       w.status::text AS status, w.winner_mode::text AS winner_mode,
       w.live_enabled AS live_enabled, w.created_at::text AS created_at,
       r.optimization_mode::text AS source_optimization_mode,
       r.code_revision::text AS source_code_revision,
       r.dataset_hash::text AS source_dataset_hash,
       r.objective_identity::text AS source_objective_identity,
       r.source_contract_policy::text AS source_contract_policy,
       r.fill_model_version::text AS fill_model_version,
       r.calendar_version::text AS calendar_version,
       r.rule_version::text AS rule_version,
       r.metric_version::text AS metric_version,
       r.evaluated_start::text AS source_data_start,
       r.evaluated_end::text AS source_data_end,
       wfs.score_version::int AS score_version,
       wfs.scored_at::text AS existing_scored_at,
       wfs.data_end_timestamp::text AS existing_score_data_end,
       wfs.error_message::text AS existing_score_error,
       wfs.economic_publication_status::text AS existing_publication_status,
       we.evaluation_key::text AS economic_evaluation_key,
       we.source_snapshot_hash::text AS source_snapshot_hash,
       we.source_revision::text AS source_revision,
       TRUE AS shortlist
FROM winners w
LEFT JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
CROSS JOIN (
    SELECT s.firm::text AS firm, s.account_size::bigint AS account_size
      FROM winner_firm_scores s
     WHERE NULLIF(BTRIM(s.firm), '') IS NOT NULL AND s.account_size > 0
     GROUP BY s.firm, s.account_size
    UNION SELECT 'apex'::text, 50000::bigint
    UNION SELECT 'apex'::text, 100000::bigint
) fs
LEFT JOIN winner_firm_scores wfs
  ON wfs.winner_id = w.id AND wfs.firm = fs.firm
 AND wfs.account_size = fs.account_size
LEFT JOIN winner_economic_evaluations we ON we.id = wfs.economic_evaluation_id
WHERE (w.edge_status = 'edge_validated' OR w.live_enabled IS TRUE)
  AND w.winner_mode IN ('eval', 'pa')
ORDER BY w.id, fs.firm, fs.account_size
"""
WINNERS_POPULATION_SQL = """
SELECT COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', w.id::text, w.status::text,
           w.winner_mode::text, w.live_enabled::text, w.strategy_type_id::text,
           w.instrument_id::text)), '' ORDER BY w.id), '')) AS digest
FROM winners w
"""
WINNER_COHORTS_SQL = """
SELECT CASE WHEN w.status = 'archived' THEN 'archived' ELSE 'nonarchived' END AS cohort,
       COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', w.id::text, w.status::text,
           w.winner_mode::text, w.live_enabled::text)), '' ORDER BY w.id), '')) AS digest
FROM winners w
GROUP BY CASE WHEN w.status = 'archived' THEN 'archived' ELSE 'nonarchived' END
ORDER BY 1
"""
BANDIT_SNAPSHOT_SQL = """
SELECT bw.mode::text AS mode, COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', bw.id::text, bw.strategy_type_id::text,
           bw.instrument_id::text, bw.regime_id::text)), '' ORDER BY bw.id), '')) AS digest
FROM bandit_weights bw
WHERE bw.mode = :mode
GROUP BY bw.mode
"""
OPTIMIZER_SNAPSHOT_SQL = """
SELECT os.mode::text AS mode, COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', os.id::text, os.strategy_type_id::text,
           os.instrument_id::text, os.regime_id::text,
           md5(COALESCE(encode(os.model_pickle, 'hex'), '')))), '' ORDER BY os.id), '')) AS digest
FROM optimizer_state os
WHERE os.mode = :mode
GROUP BY os.mode
"""
SCORE_SNAPSHOT_SQL = """
SELECT COUNT(*)::bigint AS row_count,
       md5(COALESCE(string_agg(md5(concat_ws('|', s.id::text, s.winner_id::text,
           s.score_version::text, s.error_message::text)), '' ORDER BY s.id), '')) AS digest
FROM winner_firm_scores s
"""


def _db_execute(db: Any, statement: str, params: Mapping[str, Any] | None = None) -> Any:
    try:
        from sqlalchemy import text  # type: ignore
        statement = text(statement)
    except ImportError:
        pass
    return db.execute(statement, params or {})


def _db_rows(result: Any) -> list[dict[str, Any]]:
    if hasattr(result, "mappings"):
        return [dict(row) for row in result.mappings().all()]
    rows = result.fetchall() if hasattr(result, "fetchall") else list(result)
    return [dict(row) if isinstance(row, Mapping) else dict(zip(result.keys(), row)) for row in rows]


def _aggregate(db: Any, sql: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    rows = _db_rows(_db_execute(db, sql, params))
    if not rows:
        return {"row_count": 0, "digest": sha256_json([])}
    row = rows[0]
    return {"row_count": int(row.get("row_count", 0)), "digest": str(row.get("digest", ""))}


def _resolve_source_revision(source_revision: str | None = None) -> str:
    """Resolve the deployed code identity without reading shell/environment secrets."""
    supplied = str(source_revision or "").strip()
    if supplied:
        _require_public(supplied)
        return supplied
    repo_root = Path(__file__).resolve().parents[1]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True,
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InventoryError(
            "capture requires --source-revision when local git HEAD is unavailable"
        ) from exc
    resolved = result.stdout.strip()
    if not resolved:
        raise InventoryError("capture requires a non-empty deployed source revision")
    _require_public(resolved)
    return resolved


def capture_to_snapshot(capture: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a DB capture into the input shape accepted by ``build_manifest``.

    Active seats are emitted first and retained one-for-one; prioritized rows
    are then appended and stably deduplicated.  Missing joins are intentionally
    retained as deferred placeholders rather than being silently dropped.
    """
    expected_schema = SCHEMA_VERSION + "-db-capture"
    if capture.get("schema_version") != expected_schema:
        raise InventoryError(f"unsupported DB capture schema: {capture.get('schema_version')!r}")
    target_epoch = validate_epoch(str(capture.get("target_epoch") or ""))
    transaction = capture.get("transaction")
    populations = capture.get("populations")
    if not isinstance(transaction, Mapping) or transaction.get("isolation") != "repeatable_read":
        raise InventoryError("DB capture needs a repeatable-read transaction identity")
    if not str(transaction.get("snapshot_id") or "").strip():
        raise InventoryError("DB capture needs a non-empty snapshot_id")
    if not isinstance(populations, Mapping):
        raise InventoryError("DB capture populations are required")
    active_population = populations.get("active_assignments", {})
    prioritized_population = populations.get("prioritized_winners", {})
    active_rows = active_population.get("rows") if isinstance(active_population, Mapping) else None
    prioritized_rows = prioritized_population.get("rows") if isinstance(prioritized_population, Mapping) else None
    if not isinstance(active_rows, list) or not isinstance(prioritized_rows, list):
        raise InventoryError("DB capture needs active_assignments.rows and prioritized_winners.rows")

    combined: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source_rows, active in ((active_rows, True), (prioritized_rows, False)):
        for index, source_row in enumerate(source_rows):
            if not isinstance(source_row, Mapping):
                raise InventoryError("DB capture population rows must be objects")
            row = dict(source_row)
            if active:
                row["active_assignment"] = True
            else:
                # The query is a shortlist view even if a future schema omits
                # its explicit marker.  This allows incomplete joins to remain
                # visible and deferred in the manifest denominator.
                row["shortlist"] = True
            key = _row_key(row, ambiguous_hint=f"{'active' if active else 'prioritized'}-{index}")
            if key in seen:
                continue
            seen.add(key)
            combined.append(row)

    source_hashes = _safe_identity(capture.get("source_hashes", {}))
    _manifest_source_identity({"source_hashes": source_hashes})
    return {
        "rows": combined,
        "source_hashes": source_hashes,
        "config_hashes": _safe_identity(capture.get("config_hashes", {})),
        "data_hashes": _safe_identity(capture.get("data_hashes", {})),
        "capture_identity": {
            "schema_version": expected_schema,
            "target_epoch": target_epoch,
            "transaction": _safe_identity(transaction),
            "population_digests": _safe_identity({
                key: {
                    "row_count": value.get("row_count"),
                    "digest": value.get("digest"),
                }
                for key, value in populations.items()
                if isinstance(value, Mapping)
            }),
            "populations": _safe_identity({
                key: value for key, value in populations.items() if key not in {
                    "active_assignments", "prioritized_winners"
                }
            }),
            "learning_snapshots": _safe_identity(capture.get("learning_snapshots", {})),
        },
    }


def capture_database(
    db: Any, target_epoch: str, *, source_revision: str | None = None,
) -> dict[str, Any]:
    """Capture a repeatable-read, read-only population fence without raw JSON.

    ``db`` is an already-open DB-API/SQLAlchemy connection.  This function only
    issues SET/SELECT statements and intentionally never commits.  The caller
    should close or roll back the connection after serializing the result.
    """
    validate_epoch(target_epoch)
    resolved_source_revision = _resolve_source_revision(source_revision)
    _db_execute(db, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    snapshot_rows = _db_rows(_db_execute(db, "SELECT txid_current_snapshot()::text AS snapshot_id"))
    snapshot_id = str(snapshot_rows[0].get("snapshot_id", "")) if snapshot_rows else ""
    if not snapshot_id.strip():
        raise InventoryError("capture requires a non-empty repeatable-read snapshot_id")
    active_result = _db_rows(_db_execute(db, ACTIVE_ASSIGNMENTS_SQL))
    winner_result = _db_rows(_db_execute(db, PRIORITIZED_WINNERS_SQL))
    raw_by_mode = {mode: _aggregate(db, RAW_RUNS_DIGEST_SQL, {"mode": mode}) for mode in RAW_MODES}
    raw_unreconcilable = _aggregate(db, RAW_RUNS_UNRECONCILABLE_SQL)
    provenance_by_mode = {
        mode: _aggregate(db, RUN_PROVENANCE_DIGEST_SQL, {"mode": mode}) for mode in RAW_MODES
    }
    provenance_distribution = {
        mode: [_safe_identity(row) for row in _db_rows(
            _db_execute(db, RUN_PROVENANCE_DISTRIBUTION_SQL, {"mode": mode})
        )]
        for mode in RAW_MODES
    }
    bandit = {mode: _aggregate(db, BANDIT_SNAPSHOT_SQL, {"mode": mode}) for mode in RAW_MODES}
    optimizer = {mode: _aggregate(db, OPTIMIZER_SNAPSHOT_SQL, {"mode": mode}) for mode in RAW_MODES}
    winners = _aggregate(db, WINNERS_POPULATION_SQL)
    winner_cohort_rows = _db_rows(_db_execute(db, WINNER_COHORTS_SQL))
    winner_cohorts = {
        str(row.get("cohort")): {"row_count": int(row.get("row_count", 0)), "digest": str(row.get("digest", ""))}
        for row in winner_cohort_rows
    }
    scores = _aggregate(db, SCORE_SNAPSHOT_SQL)
    active_public = [{**_safe_identity(row), "active_assignment": True} for row in active_result]
    winner_public = [_safe_identity(row) for row in winner_result]
    for value in (active_public, winner_public):
        _require_public(value)
    raw_count = sum(item["row_count"] for item in raw_by_mode.values()) + raw_unreconcilable["row_count"]
    raw_digest = sha256_json({"reconstructible": raw_by_mode, "unreconcilable": raw_unreconcilable})
    learning = {"bandit_weights": bandit, "optimizer_state": optimizer}
    immutable_capture = {
        "schema_version": SCHEMA_VERSION + "-db-capture",
        "target_epoch": target_epoch,
        "transaction": {"isolation": "repeatable_read", "snapshot_id": snapshot_id},
        "populations": {
            "active_assignments": {"row_count": len(active_public), "rows": active_public,
                                   "digest": sha256_json(active_public)},
            "prioritized_winners": {"row_count": len(winner_public), "rows": winner_public,
                                     "digest": sha256_json(winner_public)},
            "winners": winners,
            "winner_cohorts": winner_cohorts,
            "raw_trials": {"row_count": raw_count, "digest": raw_digest, "by_mode": {
                **raw_by_mode, RAW_UNRECONCILABLE_MODE: raw_unreconcilable,
            }},
            "winner_firm_scores": scores,
        },
        "learning_snapshots": learning,
        "run_provenance": provenance_distribution,
    }
    source_snapshot_hash = sha256_json(immutable_capture)
    return {
        "schema_version": SCHEMA_VERSION + "-db-capture",
        "target_epoch": target_epoch,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "transaction": {"isolation": "repeatable_read", "snapshot_id": snapshot_id},
        "populations": {
            "active_assignments": {"row_count": len(active_public), "rows": active_public,
                                   "digest": sha256_json(active_public)},
            "prioritized_winners": {"row_count": len(winner_public), "rows": winner_public,
                                     "digest": sha256_json(winner_public)},
            "winners": winners,
            "winner_cohorts": winner_cohorts,
            "raw_trials": {"row_count": raw_count, "digest": raw_digest, "by_mode": {
                **raw_by_mode, RAW_UNRECONCILABLE_MODE: raw_unreconcilable,
            }},
            "winner_firm_scores": scores,
        },
        "learning_snapshots": learning,
        "source_hashes": {"source_revision": resolved_source_revision,
                          "source_snapshot_id": snapshot_id,
                          "source_snapshot_hash": source_snapshot_hash,
                          "run_provenance": provenance_distribution,
                          "run_provenance_digest": provenance_by_mode,
                          "winner_population": winners["digest"]},
        "config_hashes": {"run_provenance": sha256_json(provenance_distribution),
                           "capture_sql": sha256_json({"raw": RAW_RUNS_DIGEST_SQL, "active": ACTIVE_ASSIGNMENTS_SQL})},
        "data_hashes": {"raw_trials": raw_digest, "scores": scores["digest"],
                        "snapshot_id": sha256_json(snapshot_id)},
    }


def _manifest_source_identity(manifest: Mapping[str, Any]) -> dict[str, str]:
    source = manifest.get("source_hashes")
    if not isinstance(source, Mapping):
        raise InventoryError("manifest source_hashes are required for DB activation")
    aliases = {
        "source_revision": ("source_revision", "revision", "code_revision"),
        "source_snapshot_id": ("source_snapshot_id", "snapshot_id"),
        "source_snapshot_hash": ("source_snapshot_hash", "snapshot_hash", "data_hash"),
    }
    identity: dict[str, str] = {}
    for canonical, names in aliases.items():
        value = next((source.get(name) for name in names if source.get(name)), None)
        if not isinstance(value, str) or not value.strip():
            raise InventoryError(f"manifest source_hashes missing {canonical}")
        identity[canonical] = value.strip()
    return identity


def activate_database(
    db: Any, manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None,
    *, epoch_key: str, actor: str = "inventory-cutover", reason: str | None = None,
) -> dict[str, Any]:
    """Atomically activate a prepared epoch after manifest/DB identity matching."""
    summary = verify_activation(manifest, checkpoint)
    target_epoch = str(manifest["target_epoch"])
    validate_epoch(epoch_key)
    if epoch_key != target_epoch:
        raise InventoryError("DB epoch key must equal the manifest target epoch")
    source = _manifest_source_identity(manifest)
    rows = _db_rows(_db_execute(db, """
        SELECT id, epoch_key, objective_identity, model_version,
               cost_model_version, fill_model_version, rule_version, source_revision,
               source_snapshot_id, source_snapshot_hash, state
        FROM economic_model_epoch_current_state
        WHERE epoch_key = :epoch_key
    """, {"epoch_key": epoch_key}))
    if len(rows) != 1:
        raise InventoryError(f"expected exactly one prepared DB epoch for {epoch_key}")
    epoch = rows[0]
    if epoch.get("state") != "prepared":
        raise InventoryError(f"DB epoch {epoch_key} is not prepared")
    for field in ("source_revision", "source_snapshot_id", "source_snapshot_hash"):
        if str(epoch.get(field) or "") != source[field]:
            raise InventoryError(f"DB epoch {epoch_key} {field} does not match manifest")
    for field, expected in CORRECTED_EPOCH_IDENTITY.items():
        if str(epoch.get(field) or "") != expected:
            raise InventoryError(
                f"DB epoch {epoch_key} {field} is not corrected identity {expected!r}"
            )
    activated_rows = _db_rows(_db_execute(db, """
        SELECT public.ralph_activate_economic_model_epoch(
            :epoch_id, :actor, :reason
        ) AS epoch_id
    """, {"epoch_id": epoch["id"], "actor": actor, "reason": reason}))
    state_rows = _db_rows(_db_execute(db, """
        SELECT id, epoch_key, state, source_revision,
               source_snapshot_id, source_snapshot_hash
        FROM economic_model_epoch_current_state
        WHERE id = :epoch_id
    """, {"epoch_id": epoch["id"]}))
    if len(state_rows) != 1 or state_rows[0].get("state") != "activated":
        raise InventoryError("DB epoch activation did not produce activated state")
    return {
        "summary": summary,
        "db_activation": {
            "epoch_id": activated_rows[0].get("epoch_id") if activated_rows else epoch["id"],
            **_safe_identity(state_rows[0]),
        },
    }


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InventoryError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise InventoryError(f"JSON root must be an object: {path}")
    return value


def _write_json(path: Path, value: Mapping[str, Any], *, refuse_existing: bool = False) -> None:
    if refuse_existing and path.exists():
        old = _load_json(path)
        if old.get("manifest_hash") != value.get("manifest_hash"):
            raise InventoryError(f"refusing to overwrite immutable manifest {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="build a dry-run plan; no files are written by default")
    plan.add_argument("--input", type=Path, required=True, help="read-only inventory JSON snapshot")
    plan.add_argument("--target-epoch", required=True)
    plan.add_argument("--output", type=Path, required=True, help="immutable manifest path")
    plan.add_argument("--checkpoint", type=Path, help="mutable resume checkpoint path")
    plan.add_argument("--worker", default=DEFAULT_WORKER)
    plan.add_argument("--batch-size", type=int, default=100,
                      help="maximum planned work items per resumable batch (default: 100)")
    plan.add_argument("--publish", action="store_true", help="write the manifest and initial checkpoint")
    activate = sub.add_parser("activate", help="verify priority coverage and emit an activation receipt")
    activate.add_argument("--manifest", type=Path, required=True)
    activate.add_argument("--checkpoint", type=Path)
    activate.add_argument("--receipt", type=Path)
    activate.add_argument("--activate-db", action="store_true",
                          help="atomically activate a matching prepared DB epoch")
    activate.add_argument("--dsn-env", default="RALPH_CUTOVER_DATABASE_URL",
                          help="operator/admin environment variable containing the DB URL")
    activate.add_argument("--epoch-key", help="prepared epoch key (must equal manifest target epoch)")
    activate.add_argument("--actor", default="inventory-cutover")
    activate.add_argument("--reason")
    report = sub.add_parser("report", help="pair old/new same-window and fresh-window results")
    report.add_argument("--manifest", type=Path, required=True)
    report.add_argument("--old-results", type=Path, required=True)
    report.add_argument("--new-results", type=Path, required=True)
    report.add_argument("--fresh-results", type=Path)
    report.add_argument("--output", type=Path, required=True)
    capture = sub.add_parser("capture-db", help="read-only repeatable-read population capture")
    capture.add_argument("--target-epoch", required=True)
    capture.add_argument("--output", type=Path, required=True)
    capture.add_argument("--dsn-env", default="RALPH_DATABASE_URL",
                         help="environment variable containing a DB URL (never written to output)")
    capture.add_argument("--source-revision",
                         help="deployed source revision; defaults to local git HEAD")
    reconcile = sub.add_parser(
        "reconcile", help="read epoch evidence from DB and update a local resume checkpoint"
    )
    reconcile.add_argument("--manifest", type=Path, required=True)
    reconcile.add_argument("--checkpoint", type=Path, required=True)
    reconcile.add_argument("--dsn-env", default="RALPH_DATABASE_URL",
                           help="environment variable containing a read-only/app DB URL")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "plan":
            snapshot = _load_json(args.input)
            manifest = build_manifest(snapshot, args.target_epoch, worker=args.worker,
                                      batch_size=args.batch_size)
            batch_size = int(manifest["batch_size"])
            summary = coverage_summary(manifest)
            print(json.dumps({"manifest_hash": manifest["manifest_hash"], "target_epoch": args.target_epoch,
                              "summary": summary,
                              "work_plan": [
                                  {"key": row["key"], "priority": row["priority"],
                                   "cohort": row["cohort"], "target_epoch": args.target_epoch,
                                   "batch": index // batch_size,
                                   "command": list(row["worker_args"])}
                                  for index, row in enumerate(manifest["candidates"])
                              ]}, indent=2, sort_keys=True))
            if args.publish:
                for identity_name in ("source_hashes", "config_hashes", "data_hashes"):
                    if not isinstance(manifest.get(identity_name), Mapping) or not manifest[identity_name]:
                        raise InventoryError(
                            f"published manifest requires non-empty {identity_name}"
                        )
                _write_json(args.output, manifest, refuse_existing=True)
                checkpoint = args.checkpoint or args.output.with_suffix(args.output.suffix + ".checkpoint.json")
                checkpoint_value: dict[str, Any] = {
                    "schema_version": SCHEMA_VERSION, "manifest_hash": manifest["manifest_hash"],
                    "target_epoch": manifest["target_epoch"], "coverage": manifest["coverage"],
                    "summary": summary,
                }
                if checkpoint.exists():
                    prior = _load_json(checkpoint)
                    if prior.get("manifest_hash") != manifest["manifest_hash"]:
                        raise InventoryError("existing checkpoint belongs to a different immutable manifest")
                    # Prior worker outcomes win over the freshly assembled initial
                    # state.  This is the resume fence: repeated plans are idempotent.
                    checkpoint_value["coverage"] = {
                        **manifest["coverage"], **dict(prior.get("coverage", {}))
                    }
                    checkpoint_value["summary"] = coverage_summary(manifest, checkpoint_value)
                _write_json(checkpoint, checkpoint_value)
                print(f"published manifest={args.output} checkpoint={checkpoint}")
            return 0
        if args.command == "report":
            manifest = _load_json(args.manifest)
            report = build_attribution_report(
                manifest, _load_json(args.old_results), _load_json(args.new_results),
                _load_json(args.fresh_results) if args.fresh_results else None,
            )
            _write_json(args.output, report)
            print(json.dumps({key: report[key] for key in (
                "manifest_hash", "target_epoch", "denominator", "paired_same_window",
                "fresh_window_paired", "unpaired",
            )}, indent=2, sort_keys=True))
            return 0
        if args.command == "capture-db":
            dsn = os.environ.get(args.dsn_env)
            if not dsn:
                raise InventoryError(f"database URL environment variable {args.dsn_env} is not set")
            try:
                from sqlalchemy import create_engine  # type: ignore
            except ImportError as exc:
                raise InventoryError("capture-db requires SQLAlchemy in the runtime environment") from exc
            engine = create_engine(dsn)
            try:
                with engine.connect() as db:
                    capture = capture_database(
                        db, args.target_epoch, source_revision=args.source_revision
                    )
                    _write_json(args.output, capture)
                    db.rollback()
            finally:
                engine.dispose()
            print(json.dumps({"target_epoch": capture["target_epoch"],
                              "snapshot_id": capture["transaction"]["snapshot_id"],
                              "output": str(args.output)}, indent=2, sort_keys=True))
            return 0
        if args.command == "reconcile":
            manifest = _load_json(args.manifest)
            checkpoint = _load_json(args.checkpoint) if args.checkpoint.exists() else None
            dsn = os.environ.get(args.dsn_env)
            if not dsn:
                raise InventoryError(f"database URL environment variable {args.dsn_env} is not set")
            try:
                from sqlalchemy import create_engine  # type: ignore
            except ImportError as exc:
                raise InventoryError("reconcile requires SQLAlchemy in the runtime environment") from exc
            engine = create_engine(dsn)
            try:
                with engine.connect() as db:
                    reconciled = reconcile_checkpoint(db, manifest, checkpoint)
                    db.rollback()
            finally:
                engine.dispose()
            _write_json(args.checkpoint, reconciled)
            print(json.dumps({"manifest_hash": reconciled["manifest_hash"],
                              "target_epoch": reconciled["target_epoch"],
                              "summary": reconciled["summary"],
                              "checkpoint": str(args.checkpoint)}, indent=2, sort_keys=True))
            return 0
        manifest = _load_json(args.manifest)
        checkpoint = _load_json(args.checkpoint) if args.checkpoint else None
        summary = verify_activation(manifest, checkpoint)
        receipt = {"manifest_hash": manifest["manifest_hash"], "target_epoch": manifest["target_epoch"],
                   "activated_at": datetime.now(timezone.utc).isoformat(), "summary": summary}
        if args.activate_db:
            if not args.epoch_key:
                raise InventoryError("--activate-db requires --epoch-key")
            dsn = os.environ.get(args.dsn_env)
            if not dsn:
                raise InventoryError(f"database URL environment variable {args.dsn_env} is not set")
            try:
                from sqlalchemy import create_engine  # type: ignore
            except ImportError as exc:
                raise InventoryError("--activate-db requires SQLAlchemy in the runtime environment") from exc
            engine = create_engine(dsn)
            try:
                # The SQL function takes the advisory lock and retires any
                # prior active epoch in the same transaction as activation.
                with engine.begin() as db:
                    receipt["activation"] = activate_database(
                        db, manifest, checkpoint, epoch_key=args.epoch_key,
                        actor=args.actor, reason=args.reason,
                    )
            finally:
                engine.dispose()
        print(json.dumps(receipt, indent=2, sort_keys=True))
        if args.receipt:
            _write_json(args.receipt, receipt)
        return 0
    except InventoryError as exc:
        print(f"inventory-cutover: ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
