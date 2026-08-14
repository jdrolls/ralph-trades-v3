#!/usr/bin/env python3
"""Pure monitoring-only remediation planning contracts.

This module models proposals as durable evidence.  It deliberately contains no
clients, commands, callbacks, or execution entry points.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

CONTRACT_VERSION = "remediation-contract-v1"


class RemediationClass(str, Enum):
    NINJATRADER_RECOVERY = "ninjatrader_recovery"
    STALE_TICK_RECOVERY = "stale_tick_recovery"
    COPIER_REPAIR = "copier_repair"
    FAILED_ORDER_CLOSE_RECOVERY = "failed_order_close_recovery"


# Remediation authority is code-owned: producers cannot grant it through
# envelope prose, severity, details, or a scope that happens to look valid.
# Keep this matrix exact and deliberately limited to dedicated alert types.
ALLOWED_REMEDIATION_BY_ALERT_TYPE: dict[str, RemediationClass] = {
    "ninjatrader_unhealthy": RemediationClass.NINJATRADER_RECOVERY,
    "stale_tick_detected": RemediationClass.STALE_TICK_RECOVERY,
    "copier_follower_unarmed": RemediationClass.COPIER_REPAIR,
    "failed_order": RemediationClass.FAILED_ORDER_CLOSE_RECOVERY,
    "failed_close": RemediationClass.FAILED_ORDER_CLOSE_RECOVERY,
}


class Disposition(str, Enum):
    PROPOSED = "proposed"
    SUPPRESSED = "suppressed"


class StepKind(str, Enum):
    VISIBLE_CLOSE = "visible_close"
    BOUNDED_FORCED_TERMINATION = "bounded_forced_termination"
    NORMAL_LAUNCH = "normal_launch"
    SCOPED_CONTAINMENT = "scoped_containment"
    FEED_RESTORATION = "feed_restoration"
    STABILITY_WINDOW = "stability_window"
    SCOPED_RESUME = "scoped_resume"
    DERIVE_DESIRED_STATE = "derive_desired_state"
    COMPARE_OBSERVED_STATE = "compare_observed_state"
    BOUNDED_REPAIR = "bounded_repair"
    INSPECT_BROKER_TRUTH = "inspect_broker_truth"
    REUSE_EXISTING_RECOVERY = "reuse_existing_recovery"
    RECONCILE_DATABASE = "reconcile_database"


@dataclass(frozen=True)
class RemediationRequest:
    incident_id: str
    alert_type: str
    remediation_class: str
    affected_scope: dict[str, Any]


@dataclass(frozen=True)
class OrderedStep:
    ordinal: int
    kind: StepKind
    idempotency_key: str
    intention: str
    safety_constraints: tuple[str, ...]


@dataclass(frozen=True)
class VerificationRequirement:
    name: str
    requirement: str


@dataclass(frozen=True)
class RemediationProposal:
    contract_version: str
    remediation_class: RemediationClass
    idempotency_key: str
    intention: str
    prerequisites: tuple[str, ...]
    safety_constraints: tuple[str, ...]
    steps: tuple[OrderedStep, ...]
    verification_requirements: tuple[VerificationRequirement, ...]


@dataclass(frozen=True)
class RemediationResult:
    contract_version: str
    source_remediation_class: str
    incident_id: str
    disposition: Disposition
    proposal: RemediationProposal | None
    suppression_reason: str | None

    @property
    def attempt_state(self) -> str:
        return "proposed" if self.disposition is Disposition.PROPOSED else "suppressed"

    def as_details(self) -> dict[str, Any]:
        """Return JSON-compatible complete planning evidence for JSONB storage."""
        return asdict(self)


def _scope_value(scope: dict[str, Any], key: str) -> str | None:
    value = scope.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _valid_scope(remediation_class: RemediationClass, scope: dict[str, Any]) -> bool:
    if remediation_class is RemediationClass.NINJATRADER_RECOVERY:
        return scope.get("kind") == "ninjatrader" and _scope_value(scope, "host") is not None
    if remediation_class is RemediationClass.STALE_TICK_RECOVERY:
        return (
            scope.get("kind") == "contract"
            and _scope_value(scope, "contract") is not None
            and _scope_value(scope, "feed") is not None
        )
    if remediation_class is RemediationClass.COPIER_REPAIR:
        return scope.get("kind") == "copier" and _scope_value(scope, "copier_id") is not None
    return (
        scope.get("kind") == "order"
        and _scope_value(scope, "account_id") is not None
        and _scope_value(scope, "order_id") is not None
        and _scope_value(scope, "durable_intent_id") is not None
    )


def _key(incident_id: str, remediation_class: RemediationClass, ordinal: int, kind: StepKind | str) -> str:
    kind_value = kind.value if isinstance(kind, StepKind) else kind
    return f"{incident_id}:{CONTRACT_VERSION}:{remediation_class.value}:{ordinal}:{kind_value}"


def _steps(
    incident_id: str, remediation_class: RemediationClass, definitions: tuple[tuple[StepKind, str, tuple[str, ...]], ...]
) -> tuple[OrderedStep, ...]:
    return tuple(
        OrderedStep(ordinal, kind, _key(incident_id, remediation_class, ordinal, kind), intention, constraints)
        for ordinal, (kind, intention, constraints) in enumerate(definitions, start=1)
    )


def _proposal(request: RemediationRequest, remediation_class: RemediationClass) -> RemediationProposal:
    common = ("monitoring_only: no step authorizes execution",)
    if remediation_class is RemediationClass.NINJATRADER_RECOVERY:
        steps = _steps(request.incident_id, remediation_class, (
            (StepKind.VISIBLE_CLOSE, "Request a visible NinjaTrader close", common),
            (StepKind.BOUNDED_FORCED_TERMINATION, "Document a bounded forced-termination fallback", common + ("bounded fallback only",)),
            (StepKind.NORMAL_LAUNCH, "Document normal NinjaTrader launch", common + ("Windows reboot prohibited",)),
        ))
        return RemediationProposal(CONTRACT_VERSION, remediation_class, _key(request.incident_id, remediation_class, 0, "proposal"), "Restore NinjaTrader readiness", ("target host is explicitly scoped",), ("Windows reboot prohibited", "process existence does not verify readiness"), steps, (
            VerificationRequirement("control_center", "Control Center is responsive"),
            VerificationRequirement("broker_connections", "broker connections are established"),
            VerificationRequirement("addon", "required addon is loaded"),
            VerificationRequirement("fresh_feed", "fresh market feed is observed"),
            VerificationRequirement("copier_readiness", "copier reports ready"),
        ))
    if remediation_class is RemediationClass.STALE_TICK_RECOVERY:
        steps = _steps(request.incident_id, remediation_class, (
            (StepKind.SCOPED_CONTAINMENT, "Contain only the exact contract scope", common),
            (StepKind.FEED_RESTORATION, "Restore the scoped feed", common),
            (StepKind.STABILITY_WINDOW, "Observe the required stability window", common),
            (StepKind.SCOPED_RESUME, "Resume only the exact contract scope", common),
        ))
        return RemediationProposal(CONTRACT_VERSION, remediation_class, _key(request.incident_id, remediation_class, 0, "proposal"), "Restore exact-contract tick freshness", ("contract and feed are explicitly scoped",), ("restart alone cannot prove feed recovery",), steps, (
            VerificationRequirement("exact_contract_heartbeat", "fresh heartbeat matches the exact contract and feed"),
            VerificationRequirement("stability_window", "freshness remains stable for the required window before resume"),
        ))
    if remediation_class is RemediationClass.COPIER_REPAIR:
        steps = _steps(request.incident_id, remediation_class, (
            (StepKind.DERIVE_DESIRED_STATE, "Derive desired copier state", common),
            (StepKind.COMPARE_OBSERVED_STATE, "Compare observed copier state", common),
            (StepKind.BOUNDED_REPAIR, "Document bounded copier repair", common + ("repair is bounded",)),
        ))
        return RemediationProposal(CONTRACT_VERSION, remediation_class, _key(request.incident_id, remediation_class, 0, "proposal"), "Repair copier topology", ("copier identity is explicitly scoped",), ("never invoke a potentially real-follower canary",), steps, (
            VerificationRequirement("topology", "topology matches desired state"),
            VerificationRequirement("simulation_canary", "simulation-only mirrored-fill canary succeeds"),
        ))
    steps = _steps(request.incident_id, remediation_class, (
        (StepKind.INSPECT_BROKER_TRUTH, "Inspect broker truth before any retry", common),
        (StepKind.REUSE_EXISTING_RECOVERY, "Reuse existing recovery when available in the future", common),
        (StepKind.RECONCILE_DATABASE, "Reconcile database state after broker-flat verification", common),
    ))
    return RemediationProposal(CONTRACT_VERSION, remediation_class, _key(request.incident_id, remediation_class, 0, "proposal"), "Recover a failed order close without new exposure", ("account and order are explicitly scoped", "durable intent is available"), ("blind resend prohibited", "new or increased exposure prohibited", "global cancel_all_orders is not scoped"), steps, (
        VerificationRequirement("broker_flat", "broker confirms the scoped order/account is flat"),
        VerificationRequirement("database_reconciled", "durable database state reconciles to broker truth"),
    ))


def dispatch_remediation(request: RemediationRequest) -> RemediationResult:
    """Authorize an exact type/class pair before validating its class-specific scope."""
    try:
        remediation_class = RemediationClass(request.remediation_class)
    except ValueError:
        return RemediationResult(CONTRACT_VERSION, request.remediation_class, request.incident_id, Disposition.SUPPRESSED, None, "unsupported_remediation_class")
    if ALLOWED_REMEDIATION_BY_ALERT_TYPE.get(request.alert_type) is not remediation_class:
        return RemediationResult(CONTRACT_VERSION, request.remediation_class, request.incident_id, Disposition.SUPPRESSED, None, "alert_type_remediation_mismatch")
    if not _valid_scope(remediation_class, request.affected_scope):
        return RemediationResult(CONTRACT_VERSION, request.remediation_class, request.incident_id, Disposition.SUPPRESSED, None, "invalid_class_specific_scope")
    return RemediationResult(CONTRACT_VERSION, request.remediation_class, request.incident_id, Disposition.PROPOSED, _proposal(request, remediation_class), None)
