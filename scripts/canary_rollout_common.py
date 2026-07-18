#!/usr/bin/env python3.11
"""Shared, deterministic receipts for the #1097 canary actuator surfaces."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import text


COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
FEATURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


def json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [json_value(item) for item in sorted(value, key=str)]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def canonical_json(value: Any) -> str:
    return json.dumps(
        json_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def content_hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def validate_commit(value: object, *, field: str) -> str:
    if not isinstance(value, str) or COMMIT_RE.fullmatch(value) is None:
        raise ValueError(f"{field} must be a 7-64 character lowercase hexadecimal git SHA")
    return value


def validate_feature_name(value: object) -> str:
    if not isinstance(value, str) or FEATURE_RE.fullmatch(value) is None:
        raise ValueError("feature_name contains unsupported characters")
    return value


def validate_affected_path(value: object) -> str:
    if not isinstance(value, str) or not value or PATH_RE.fullmatch(value) is None:
        raise ValueError("affected_path must be a repository-relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError("affected_path must not be absolute or contain dot traversal")
    return str(path)


def rollout_event_receipt(
    *,
    feature_name: str,
    action: str,
    from_phase: str | None,
    to_phase: str | None,
    target_commit: str,
    rollback_to_commit: str,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    feature_name = validate_feature_name(feature_name)
    target_commit = validate_commit(target_commit, field="target_commit")
    rollback_to_commit = validate_commit(
        rollback_to_commit, field="rollback_to_commit"
    )
    if action not in {
        "slo_pass",
        "slo_fail",
        "promote_stable",
        "rollback",
        "closure_blocked",
        "closure_ready",
    }:
        raise ValueError("unsupported canary rollout action")
    known_phases = {None, "disabled", "canary", "stable"}
    if from_phase not in known_phases or to_phase not in known_phases:
        raise ValueError("unsupported rollout phase")
    if not isinstance(evidence, dict):
        raise ValueError("rollout evidence must be an object")
    receipt = {
        "feature_name": feature_name,
        "action": action,
        "from_phase": from_phase,
        "to_phase": to_phase,
        "target_commit": target_commit,
        "rollback_to_commit": rollback_to_commit,
        "evidence": json_value(evidence),
    }
    return {"event_hash": content_hash(receipt), **receipt}


def insert_rollout_event(db: Any, receipt: dict[str, Any]) -> tuple[str, bool]:
    statement = text("""
        INSERT INTO canary_rollout_events (
          event_hash, feature_name, action, from_phase, to_phase,
          target_commit, rollback_to_commit, evidence
        ) VALUES (
          :event_hash, :feature_name, :action, :from_phase, :to_phase,
          :target_commit, :rollback_to_commit, CAST(:evidence AS jsonb)
        ) ON CONFLICT (event_hash) DO NOTHING
    """)
    params = {**receipt, "evidence": canonical_json(receipt["evidence"])}
    result = db.execute(statement, params)
    return receipt["event_hash"], bool(result.rowcount)


def executor_event_receipt(
    *,
    feature_name: str,
    phase: str,
    live_strategy_id: int | None,
    executor_revision: str | None,
    detail: dict[str, Any],
) -> dict[str, Any]:
    feature_name = validate_feature_name(feature_name)
    if phase not in {"disabled", "canary", "stable"}:
        raise ValueError("unsupported executor event phase")
    if live_strategy_id is not None and (
        isinstance(live_strategy_id, bool) or live_strategy_id <= 0
    ):
        raise ValueError("live_strategy_id must be positive when provided")
    if executor_revision not in {None, "stable", "canary"}:
        raise ValueError("unsupported executor revision")
    body = {
        "feature_name": feature_name,
        "phase": phase,
        "live_strategy_id": live_strategy_id,
        "executor_revision": executor_revision,
        "detail": json_value(detail),
    }
    return {"event_hash": content_hash(body), **body}


def insert_executor_event(db: Any, receipt: dict[str, Any]) -> tuple[str, bool]:
    statement = text("""
        INSERT INTO executor_canary_events (
          event_hash, feature_name, phase, live_strategy_id,
          executor_revision, detail
        ) VALUES (
          :event_hash, :feature_name, :phase, :live_strategy_id,
          :executor_revision, CAST(:detail AS jsonb)
        ) ON CONFLICT (event_hash) DO NOTHING
    """)
    params = {**receipt, "detail": canonical_json(receipt["detail"])}
    result = db.execute(statement, params)
    return receipt["event_hash"], bool(result.rowcount)


__all__ = [
    "canonical_json",
    "content_hash",
    "executor_event_receipt",
    "insert_executor_event",
    "insert_rollout_event",
    "json_value",
    "rollout_event_receipt",
    "validate_affected_path",
    "validate_commit",
    "validate_feature_name",
]
