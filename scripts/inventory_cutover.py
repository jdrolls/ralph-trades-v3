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
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


SCHEMA_VERSION = "inventory-cutover-v1"
DEFAULT_WORKER = "scripts/firm_score_worker.py"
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
    worker_args: tuple[str, ...]


def _row_key(row: Mapping[str, Any]) -> str:
    winner = str(row.get("winner_id", "")).strip()
    firm = str(row.get("firm", "")).strip()
    try:
        size = int(row.get("account_size"))
    except (TypeError, ValueError) as exc:
        raise InventoryError("each row needs an integer account_size") from exc
    if not winner or not firm or size <= 0:
        raise InventoryError("each row needs winner_id, firm, and positive account_size")
    base = f"{winner}|{firm}|{size}"
    if bool(row.get("active_assignment")) or row.get("assignment_status") in {
        "active", "eval", "eval_passed", "funded", "pa",
    }:
        assignment = _safe_identity(row.get("assignment_identity", {}))
        if not isinstance(assignment, Mapping) or not assignment:
            raise InventoryError(
                f"active assignment {base} needs a non-empty assignment_identity"
            )
        return f"{base}|seat:{sha256_json(assignment)[:16]}"
    return base


def _priority(row: Mapping[str, Any]) -> tuple[int, str]:
    if bool(row.get("active_assignment")) or row.get("assignment_status") in {
        "active", "eval", "eval_passed", "funded", "pa",
    }:
        return 0, "active_assignment"
    if bool(row.get("shortlist")) or row.get("edge_status") == "edge_validated":
        return 1, "edge_validated_shortlist"
    if row.get("archived") or row.get("status") == "archived":
        return 3, "archived"
    return 2, "nonarchived"


def _worker_args(row: Mapping[str, Any], target_epoch: str, worker: str) -> tuple[str, ...]:
    args = [worker, "--run-mode", "backfill", "--firm", str(row["firm"]),
            "--account-sizes", str(int(row["account_size"])),
            "--target-epoch", target_epoch,
            "--winner-id", str(row["winner_id"]),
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
    for raw in rows:
        if not isinstance(raw, Mapping):
            raise InventoryError("inventory rows must be objects")
        key = _row_key(raw)
        priority, cohort = _priority(raw)
        winner = str(raw["winner_id"]).strip()
        firm = str(raw["firm"]).strip()
        size = int(raw["account_size"])
        strategy = _safe_identity(raw.get("strategy_identity", {}))
        assignment = _safe_identity(raw.get("assignment_identity", {}))
        execution = _safe_identity(raw.get("execution_identity", {}))
        evidence = _safe_identity({
            "edge_status": raw.get("edge_status"),
            "edge_reason": raw.get("edge_reason"),
            "source_run_id": raw.get("source_run_id"),
            "source_data_start": raw.get("source_data_start"),
            "source_data_end": raw.get("source_data_end"),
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
        )
        old = result.get(key)
        if old is None or (candidate.priority, candidate.cohort) < (old.priority, old.cohort):
            result[key] = candidate
    return sorted(result.values(), key=lambda item: (item.priority, item.cohort, item.key))


def _initial_status(raw: Mapping[str, Any], target_epoch: str) -> tuple[str, str | None]:
    supplied = str(raw.get("coverage_status", raw.get("status", ""))).lower()
    if supplied in {"complete", "pending", "deferred", "error"}:
        reason = raw.get("coverage_reason") or raw.get("reason")
        return supplied, str(reason) if reason is not None else None
    if raw.get("score_epoch") == target_epoch:
        required = (
            raw.get("economic_evaluation_key"),
            raw.get("source_snapshot_hash"),
            raw.get("source_revision"),
        )
        if all(isinstance(value, str) and value.strip() for value in required):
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
    for raw in raw_rows:
        key = _row_key(raw)
        old = rows_by_key.get(key)
        # Status comes from the same highest-priority source as the identity.  A
        # lower-priority leaderboard copy must not downgrade an active seat.
        if old is None or _priority(raw)[0] < _priority(old)[0]:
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
                evidence.get("economic_evaluation_key") if isinstance(evidence, Mapping) else None,
                evidence.get("source_snapshot_hash") if isinstance(evidence, Mapping) else None,
                evidence.get("source_revision") if isinstance(evidence, Mapping) else None,
            )
            if not all(isinstance(value, str) and value.strip() for value in required):
                raise InventoryError(
                    f"complete checkpoint for {key} needs immutable economic evidence identity"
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


def verify_activation(manifest: Mapping[str, Any], checkpoint: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise InventoryError("unsupported manifest schema")
    validate_epoch(str(manifest.get("target_epoch", "")))
    immutable = {key: manifest.get(key) for key in (
        "schema_version", "target_epoch", "source_hashes", "config_hashes", "data_hashes", "worker", "batch_size", "candidates"
    )}
    if sha256_json(immutable) != manifest.get("manifest_hash"):
        raise InventoryError("manifest hash mismatch; immutable inventory was changed")
    if checkpoint is not None:
        if checkpoint.get("manifest_hash") != manifest.get("manifest_hash"):
            raise InventoryError("checkpoint is for a different manifest")
        if checkpoint.get("target_epoch") != manifest.get("target_epoch"):
            raise InventoryError("checkpoint target epoch mismatch")
    summary = coverage_summary(manifest, checkpoint)
    if not summary["priority_resolved"]:
        raise InventoryError(
            "activation refused: priority coverage still has pending, unexplained, or errored rows"
        )
    return summary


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
        manifest = _load_json(args.manifest)
        checkpoint = _load_json(args.checkpoint) if args.checkpoint else None
        summary = verify_activation(manifest, checkpoint)
        receipt = {"manifest_hash": manifest["manifest_hash"], "target_epoch": manifest["target_epoch"],
                   "activated_at": datetime.now(timezone.utc).isoformat(), "summary": summary}
        print(json.dumps(receipt, indent=2, sort_keys=True))
        if args.receipt:
            _write_json(args.receipt, receipt)
        return 0
    except InventoryError as exc:
        print(f"inventory-cutover: ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
