"""Version and age policy for edge verdict consumers (#1936).

This module is deliberately pure.  It classifies a persisted winner for one
consumer stage; it does not write verdicts, rescore rows, or promote seats.
The edge gate, recommendation policy, and execution verification remain
independent evidence axes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from enum import Enum
from typing import Mapping


EDGE_FRESHNESS_POLICY_VERSION = "edge-freshness/1"


class ConsumerStage(str, Enum):
    RESEARCH_ADMISSION = "research_admission"
    RECOMMENDATION = "recommendation"
    EXECUTION_APPROVAL = "execution_approval"


class Decision(str, Enum):
    CURRENT_EDGE_PREREQUISITE = "current_edge_prerequisite"
    RESCORE = "rescore"
    RETAIN_REJECTION = "retain_rejection"
    BLOCK = "block"
    UNKNOWN_LEGACY = "unknown_legacy"


@dataclass(frozen=True)
class FreshnessPolicy:
    """Expected semantic versions and bounded age windows, in days.

    The windows are consumer SLAs, not edge-gate thresholds.  A caller may
    construct a policy for an explicitly registered validation experiment, but
    weakening a window must be reviewed with that experiment's receipt.
    """

    edge_gate_version: str
    fill_model_version: str
    semantic_code_version: str
    effective_config_fingerprint: str
    appeal_gate_version: str | None = None
    research_max_age_days: int = 30
    recommendation_max_age_days: int = 7
    execution_max_age_days: int = 1

    def __post_init__(self) -> None:
        for name in ("edge_gate_version", "fill_model_version", "semantic_code_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or value.endswith("?"):
                raise ValueError(f"{name} is required")
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (
            self.research_max_age_days, self.recommendation_max_age_days,
            self.execution_max_age_days,
        )):
            raise ValueError("freshness windows must be non-negative integers")
        if not (self.execution_max_age_days <= self.recommendation_max_age_days <= self.research_max_age_days):
            raise ValueError("freshness windows must be monotonic execution <= recommendation <= research")
        if (not isinstance(self.effective_config_fingerprint, str)
                or not self.effective_config_fingerprint.strip()
                or self.effective_config_fingerprint.endswith("?")):
            raise ValueError("effective_config_fingerprint must be concrete when supplied")
        if self.appeal_gate_version is not None and (
            not isinstance(self.appeal_gate_version, str)
            or not self.appeal_gate_version.strip()
            or self.appeal_gate_version.endswith("?")
        ):
            raise ValueError("appeal_gate_version must be concrete when supplied")


@dataclass(frozen=True)
class FreshnessResult:
    stage: ConsumerStage
    decision: Decision
    reasons: tuple[str, ...]
    age_days: float | None
    version_current: bool

    @property
    def usable(self) -> bool:
        # This is only a prerequisite result.  Stage-specific callers must
        # apply their own research/recommendation/execution evidence gates.
        return self.decision is Decision.CURRENT_EDGE_PREREQUISITE


def _timestamp(row: Mapping[str, object]) -> datetime | None:
    value = row.get("edge_scored_at") or row.get("edge_validated_at")
    if not isinstance(value, datetime):
        if not isinstance(value, str):
            return None
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _age_days(row: Mapping[str, object], now: datetime) -> float | None:
    stamp = _timestamp(row)
    if stamp is None:
        return None
    return (now.astimezone(timezone.utc) - stamp).total_seconds() / 86400


def _version_state(row: Mapping[str, object], policy: FreshnessPolicy) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    values = {
        "edge_gate_version": tuple(v for v in (policy.edge_gate_version, policy.appeal_gate_version) if v),
        "edge_fill_model": policy.fill_model_version,
        "semantic_code_version": policy.semantic_code_version,
    }
    values["effective_config_fingerprint"] = policy.effective_config_fingerprint
    actual_code = row.get("scoring_fingerprint")
    for field, expected in values.items():
        actual = row.get(field) if field != "semantic_code_version" else actual_code
        if not isinstance(actual, str) or not actual:
            reasons.append("legacy_version_unknown")
        elif actual.endswith("?"):
            reasons.append("inferred_version_unknown")
        elif isinstance(expected, tuple) and actual not in expected:
            reasons.append(f"{field}_mismatch")
        elif not isinstance(expected, tuple) and actual != expected:
            reasons.append(f"{field}_mismatch")
    return not reasons, list(dict.fromkeys(reasons))


def evaluate_freshness(
    row: Mapping[str, object],
    stage: ConsumerStage | str,
    policy: FreshnessPolicy,
    *,
    now: datetime | None = None,
) -> FreshnessResult:
    """Evaluate one winner without conflating research, endorsement, or execution."""
    try:
        stage = ConsumerStage(stage)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unknown consumer stage: {stage!r}") from exc
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    status = row.get("edge_status")
    age = _age_days(row, now)
    versions_ok, reasons = _version_state(row, policy)
    limits = {
        ConsumerStage.RESEARCH_ADMISSION: policy.research_max_age_days,
        ConsumerStage.RECOMMENDATION: policy.recommendation_max_age_days,
        ConsumerStage.EXECUTION_APPROVAL: policy.execution_max_age_days,
    }
    if age is None:
        reasons.append("edge_verdict_timestamp_unknown")
    elif age < 0:
        reasons.append("edge_verdict_timestamp_future")

    if status == "edge_rejected_final":
        # Terminal rejection is not silently overturned by a freshness check.
        return FreshnessResult(stage, Decision.RETAIN_REJECTION, ("terminal_rejection",), age, versions_ok)
    if status == "edge_rejected":
        if not versions_ok or age is None or age < 0 or age > limits[stage]:
            if age is not None and age > limits[stage]:
                reasons.append("edge_verdict_age_exceeded")
            reasons.append("rejection_stale_or_unknown")
            return FreshnessResult(stage, Decision.RESCORE, tuple(dict.fromkeys(reasons)), age, versions_ok)
        return FreshnessResult(stage, Decision.RETAIN_REJECTION, ("current_rejection",), age, True)
    if status != "edge_validated":
        return FreshnessResult(stage, Decision.BLOCK, ("edge_not_validated",), age, versions_ok)

    if not versions_ok or age is None or age < 0 or age > limits[stage]:
        if age is not None and age > limits[stage]:
            reasons.append("edge_verdict_age_exceeded")
        return FreshnessResult(stage, Decision.RESCORE, tuple(dict.fromkeys(reasons)), age, versions_ok)

    return FreshnessResult(stage, Decision.CURRENT_EDGE_PREREQUISITE, ("current_edge_prerequisite",), age, True)


def from_receipt(receipt: Mapping[str, object]) -> dict[str, object]:
    """Adapt one governing verdict receipt; deferred appeal attempts are not verdicts."""
    if receipt.get("attempt_kind") == "appeal" and receipt.get("appeal_consumed") is not True:
        raise ValueError("non-consuming appeal receipt cannot govern a winner")
    if receipt.get("attempt_kind") not in {"validation", "appeal", "rescore"}:
        raise ValueError("unknown receipt attempt kind")
    required = ("verdict_status", "gate_version", "fill_model", "scoring_fingerprint")
    if any(not isinstance(receipt.get(key), str) or not receipt[key] for key in required):
        raise ValueError("incomplete governing verdict receipt")
    if not isinstance(receipt.get("attempted_at"), (str, datetime)):
        raise ValueError("missing receipt timestamp")
    config = receipt.get("gate_config")
    if not isinstance(config, Mapping) or not config:
        raise ValueError("missing effective gate configuration")
    return {
        "edge_status": receipt["verdict_status"],
        "edge_scored_at": receipt["attempted_at"],
        "edge_gate_version": receipt["gate_version"],
        "edge_fill_model": receipt["fill_model"],
        "scoring_fingerprint": receipt["scoring_fingerprint"],
        "effective_config_fingerprint": gate_config_fingerprint(config),
    }


def gate_config_fingerprint(config: Mapping[str, object]) -> str:
    """Return a stable identity for effective scoring configuration."""
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


__all__ = ["ConsumerStage", "Decision", "FreshnessPolicy", "FreshnessResult", "evaluate_freshness", "from_receipt", "gate_config_fingerprint"]
