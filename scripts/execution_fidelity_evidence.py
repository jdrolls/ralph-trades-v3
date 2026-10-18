#!/usr/bin/env python3
"""Immutable evidence bundles for existing post-market fidelity findings (#1097).

This module deliberately has no classifier.  It canonicalizes the evidence that
``post_market_audit.py`` already produced, pins it to the deployed source
revision plus the existing archetype execution-fingerprint semantics, and
performs one append-only database insert per content-addressed bundle.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from sqlalchemy import text


BUNDLE_SCHEMA_VERSION = "execution-fidelity-evidence/v1"
FINGERPRINT_SCHEMA_VERSION = "execution-fingerprint/v1"
CANDIDATE_CATEGORIES = frozenset({
    "F_COPY_TRADE_PNL_DIVERGENCE",
    "F_BUG_PHANTOM_TRADES",
    "F_BUG_DIRECTION_MISMATCH",
    "F_BUG_EXTRA_TRADES",
    "F_BUG_PHANTOM_DB_FILL",
    "F_BUG_RACE_FILL_MISS",
    "F_BUG_ACCOUNT_COLLISION",
    "I_SUPPRESSION_DIVERGENCE",
})
REQUIRED_BUNDLE_KEYS = frozenset({
    "schema_version", "audit_date", "audit_run_ids", "archetype_key",
    "execution_fingerprint", "fingerprint_schema_version", "category",
    "confidence", "evidence_gap_flags", "identity", "counterfactual",
    "live_timeline", "referenced_rows", "source_versions", "history",
    "expected_vs_observed",
})


def _load_catalog():
    path = Path(__file__).with_name("archetype_catalog.py")
    spec = importlib.util.spec_from_file_location("archetype_catalog_for_evidence", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load canonical archetype catalog fingerprint helper")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_catalog = _load_catalog()


def canonical_json(value: Any) -> str:
    """Canonical, data-only encoding used for a stable content address."""
    return json.dumps(_json_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def content_hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_value(val) for key, val in value.items()}
    if isinstance(value, (set, frozenset)):
        return [_json_value(item) for item in sorted(value, key=lambda item: str(item))]
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if hasattr(value, "item"):
        try:
            return _json_value(value.item())
        except (TypeError, ValueError):
            pass
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _git_value(repo_root: Path, expression: str) -> str:
    try:
        value = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", expression],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"cannot pin evidence source version {expression!r}") from exc
    if not value:
        raise RuntimeError(f"empty pinned evidence source version for {expression!r}")
    return value


def pinned_source_versions(repo_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Capture exact deployed-source receipts without folding repo-wide churn into the semantic fingerprint."""
    root = Path(repo_root).resolve()
    executor_commit = os.getenv("RALPH_EXECUTOR_GIT_SHA", "").strip() or _git_value(root, "HEAD")
    if len(executor_commit) < 7:
        raise ValueError("RALPH_EXECUTOR_GIT_SHA must be a non-empty git revision")
    module_paths = (
        "engine/src/live/executor.py",
        "scripts/post_market_audit.py",
        "scripts/archetype_verify.py",
    )
    module_blobs = {path: _git_value(root, f"{executor_commit}:{path}") for path in module_paths}
    receipt = {
        "executor_git_sha": executor_commit,
        "module_blob_shas": module_blobs,
        "semantic_components": dict(sorted(_catalog.SEMANTIC_COMPONENTS.items())),
        "fingerprint_schema_version": _catalog.FINGERPRINT_SCHEMA_VERSION,
    }
    if _catalog.SCOPED_COMPONENT_OVERRIDES:
        # #2182: only when present, so receipts without overrides stay byte-identical.
        receipt["semantic_scoped_overrides"] = {
            name: dict(sorted(scopes.items()))
            for name, scopes in sorted(_catalog.SCOPED_COMPONENT_OVERRIDES.items())
        }
    return receipt


def build_archetype_key(strategy: dict[str, Any]) -> str:
    required = ("instrument_id", "contract_size", "strategy_type_id", "slippage_tier", "sl_ticks")
    missing = [key for key in required if strategy.get(key) is None]
    if missing:
        raise ValueError(f"cannot pin evidence fingerprint; strategy missing {', '.join(missing)}")
    return _catalog.derive_key(strategy)


def _validate_bundle(bundle: dict[str, Any]) -> None:
    missing = REQUIRED_BUNDLE_KEYS - set(bundle)
    if missing:
        raise ValueError(f"evidence bundle missing required keys: {', '.join(sorted(missing))}")
    if bundle["schema_version"] != BUNDLE_SCHEMA_VERSION:
        raise ValueError("unknown evidence bundle schema version")
    if bundle["fingerprint_schema_version"] != FINGERPRINT_SCHEMA_VERSION:
        raise ValueError("unknown execution fingerprint schema version")
    if bundle["category"] not in CANDIDATE_CATEGORIES:
        raise ValueError(f"unsupported execution-fidelity evidence category: {bundle['category']}")
    if not isinstance(bundle["audit_run_ids"], dict) or not bundle["audit_run_ids"]:
        raise ValueError("evidence bundle requires non-empty audit_run_ids")
    if not isinstance(bundle["evidence_gap_flags"], list):
        raise ValueError("evidence_gap_flags must be a list")
    identity = bundle["identity"]
    for key in ("seat_id", "winner_id", "instrument_id", "session", "account_id"):
        if identity.get(key) in (None, ""):
            raise ValueError(f"evidence bundle identity missing {key}")
    source = bundle["source_versions"]
    if not source.get("executor_git_sha") or not source.get("module_blob_shas"):
        raise ValueError("evidence bundle provenance lacks executor git SHA or module versions")
    if not isinstance(bundle["counterfactual"], dict) or not isinstance(bundle["live_timeline"], dict):
        raise ValueError("evidence bundle requires structured counterfactual and live timeline")
    if not isinstance(bundle["referenced_rows"], dict):
        raise ValueError("evidence bundle requires structured referenced DB rows")


def build_bundle(
    *,
    audit_date: date | str,
    audit_run_ids: dict[str, str],
    category: str,
    strategy: dict[str, Any],
    counterfactual: dict[str, Any],
    live_timeline: dict[str, Any],
    referenced_rows: dict[str, Any],
    source_versions: dict[str, Any],
    expected_vs_observed: dict[str, Any],
    confidence: str = "high",
    evidence_gap_flags: list[str] | None = None,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and validate one deterministic, machine-readable candidate receipt."""
    archetype_key = build_archetype_key(strategy)
    # This is intentionally the existing #1098 derivation and component taxonomy.
    fingerprint = _catalog.execution_fingerprint(archetype_key)
    bundle = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "audit_date": str(audit_date),
        "audit_run_ids": dict(sorted(audit_run_ids.items())),
        "archetype_key": archetype_key,
        "execution_fingerprint": fingerprint,
        "fingerprint_schema_version": _catalog.FINGERPRINT_SCHEMA_VERSION,
        "category": category,
        "confidence": confidence,
        "evidence_gap_flags": sorted(set(evidence_gap_flags or [])),
        "identity": {
            "seat_id": str(strategy["seat_id"]),
            "winner_id": str(strategy["winner_id"]),
            "instrument_id": str(strategy["instrument_id"]),
            "session": str(strategy["session"]),
            "account_id": str(strategy["account_id"]),
            "effective_account": str(strategy.get("effective_account") or strategy["account_id"]),
        },
        "counterfactual": counterfactual,
        "live_timeline": live_timeline,
        "referenced_rows": referenced_rows,
        "source_versions": source_versions,
        "history": history or {
            "prior_occurrences": [],
            "linked_issue_numbers": [],
            "repair_attempts": [],
            "deploy_versions": [source_versions["executor_git_sha"]],
        },
        "expected_vs_observed": expected_vs_observed,
    }
    bundle = _json_value(bundle)
    _validate_bundle(bundle)
    return bundle


def persist_bundle(db, bundle: dict[str, Any]) -> tuple[str, bool]:
    """Append a content-addressed receipt in one transaction; never mutates an old receipt."""
    _validate_bundle(bundle)
    bundle_hash = content_hash(bundle)
    identity = bundle["identity"]
    params = {
        "bundle_hash": bundle_hash,
        "schema_version": bundle["schema_version"],
        "audit_date": bundle["audit_date"],
        "audit_run_ids": canonical_json(bundle["audit_run_ids"]),
        "archetype_key": bundle["archetype_key"],
        "execution_fingerprint": bundle["execution_fingerprint"],
        "fingerprint_schema_version": bundle["fingerprint_schema_version"],
        "category": bundle["category"],
        "confidence": bundle["confidence"],
        "evidence_gap_flags": canonical_json(bundle["evidence_gap_flags"]),
        "seat_id": int(identity["seat_id"]),
        "winner_id": identity["winner_id"],
        "instrument_id": identity["instrument_id"],
        "session_semantics": identity["session"],
        "account_id": identity["account_id"],
        "source_versions": canonical_json(bundle["source_versions"]),
        "bundle": canonical_json(bundle),
    }
    statement = text("""
            INSERT INTO execution_fidelity_evidence_bundles (
                bundle_hash, bundle_schema_version, audit_date, audit_run_ids,
                archetype_key, execution_fingerprint, fingerprint_schema_version,
                category, confidence, evidence_gap_flags, live_strategy_id, winner_id,
                instrument_id, session_semantics, account_id, source_versions, bundle
            ) VALUES (
                :bundle_hash, :schema_version, :audit_date, CAST(:audit_run_ids AS jsonb),
                :archetype_key, :execution_fingerprint, :fingerprint_schema_version,
                :category, :confidence, CAST(:evidence_gap_flags AS jsonb), :seat_id, :winner_id,
                :instrument_id, :session_semantics, :account_id, CAST(:source_versions AS jsonb),
                CAST(:bundle AS jsonb)
            ) ON CONFLICT (bundle_hash) DO NOTHING
        """)
    if db.in_transaction():
        result = db.execute(statement, params)
    else:
        with db.begin():
            result = db.execute(statement, params)
    return bundle_hash, bool(result.rowcount)


def prior_occurrences(db, execution_fingerprint: str, category: str) -> list[dict[str, Any]]:
    """Read only prior immutable receipts for the exact fingerprint/category pair."""
    rows = db.execute(text("""
        SELECT bundle_hash, audit_date, audit_run_ids, source_versions
        FROM execution_fidelity_evidence_bundles
        WHERE execution_fingerprint = :execution_fingerprint
          AND category = :category
        ORDER BY audit_date DESC, id DESC
        LIMIT 20
    """), {
        "execution_fingerprint": execution_fingerprint,
        "category": category,
    }).fetchall()
    return [
        {
            "bundle_hash": row[0],
            "audit_date": row[1],
            "audit_run_ids": row[2],
            "source_versions": row[3],
        }
        for row in rows
    ]
