#!/usr/bin/env python3
"""Pure monitoring-only coordination for one canonical remediation proposal.

The coordinator records hypothetical authority decisions only. Lease ownership is
provided by an injected capability; it emits no operational execution adapter.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
import uuid

from incident_lease import (
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
    ClaimDisposition,
    ClaimResult,
    Lease,
)
from incident_remediation import (
    ALLOWED_REMEDIATION_BY_ALERT_TYPE,
    CONTRACT_VERSION,
    OrderedStep,
    RemediationClass,
    RemediationProposal,
    RemediationRequest,
    RemediationTarget,
    StepKind,
    dispatch_remediation,
)
from incident_responder_adapter import AdapterIntent, project_monitoring_intent
from incident_responder_authority import (
    AuthorityAction,
    RecordedDurableIntent,
    ResponderActionRequest,
    evaluate_responder_authority,
)
from incident_operational_capability import (
    CapabilityRequest,
    DurableIntentStore,
    ExecutionReceipt,
    RiskGate,
    TypedOperationalExecutor,
    execute_typed_capability,
)


def handoff_authorized_capability(
    request: CapabilityRequest,
    *,
    issuer_secret: bytes | None,
    kill_switch_active: bool,
    intent_store: DurableIntentStore,
    risk_gate: RiskGate | None = None,
    executor: TypedOperationalExecutor | None = None,
    now: datetime | None = None,
) -> ExecutionReceipt:
    """Route the sole operational handoff through the complete validator.

    Monitoring coordination never calls this helper. The operational service
    supplies trusted registry dependencies; the capability validator rechecks
    authority, grants, lease, risk gates, replay state, and receipts.
    """
    return execute_typed_capability(
        request,
        issuer_secret=issuer_secret,
        kill_switch_active=kill_switch_active,
        intent_store=intent_store,
        risk_gate=risk_gate,
        executor=executor,
        now=now,
    )

ACTIVATION_MODE = "monitoring_only"
_MALFORMED_DURABLE_INTENT = object()


class LeaseCapability(Protocol):
    """The sole injected capability used by a responder cycle."""

    def acquire(self, incident_id: str, owner_id: str, ttl_seconds: int) -> ClaimResult:
        """Return ownership evidence for exactly one incident."""


@dataclass(frozen=True)
class ResponderCycleRequest:
    """Caller input detached from mutable step-selection and recovery evidence."""

    proposal: Any
    owner_id: Any
    ttl_seconds: Any
    selected_step_idempotency_keys: Any = None
    completed_step_idempotency_keys: Any = ()
    position_is_open: Any = False
    durable_intent: Any = None
    requested_quantity: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "selected_step_idempotency_keys", _detached_keys(
            self.selected_step_idempotency_keys, allow_none=True,
        ))
        object.__setattr__(self, "completed_step_idempotency_keys", _detached_keys(
            self.completed_step_idempotency_keys, allow_none=False,
        ))
        object.__setattr__(self, "durable_intent", _detached_durable_intent(self.durable_intent))


@dataclass(frozen=True)
class StepCycleEvidence:
    """Immutable monitoring evidence for one selected canonical step."""

    incident_id: str
    proposal_idempotency_key: str
    lease_id: str
    ordinal: int
    step_kind: str
    step_idempotency_key: str
    authority_decision_idempotency_key: str
    would_authorize: bool
    would_execute: bool
    denial_reason: str | None
    affected_scope: tuple[tuple[str, str], ...] | None
    adapter_intent: AdapterIntent | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "proposal_idempotency_key": self.proposal_idempotency_key,
            "lease_id": self.lease_id,
            "ordinal": self.ordinal,
            "step_kind": self.step_kind,
            "step_idempotency_key": self.step_idempotency_key,
            "authority_decision_idempotency_key": self.authority_decision_idempotency_key,
            "would_authorize": self.would_authorize,
            "would_execute": self.would_execute,
            "denial_reason": self.denial_reason,
            "affected_scope": dict(self.affected_scope) if self.affected_scope is not None else None,
            "adapter_intent": self.adapter_intent.as_dict() if self.adapter_intent is not None else None,
        }


@dataclass(frozen=True)
class ResponderCycleEvidence:
    """Immutable, JSON-compatible evidence for a single non-executing cycle."""

    activation_mode: str
    incident_id: str | None
    proposal_idempotency_key: str | None
    remediation_class: str | None
    lease_disposition: str | None
    lease_id: str | None
    lease_expires_at: str | None
    would_execute: bool
    denial_reason: str | None
    steps: tuple[StepCycleEvidence, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "activation_mode": self.activation_mode,
            "incident_id": self.incident_id,
            "proposal_idempotency_key": self.proposal_idempotency_key,
            "remediation_class": self.remediation_class,
            "lease_disposition": self.lease_disposition,
            "lease_id": self.lease_id,
            "lease_expires_at": self.lease_expires_at,
            "would_execute": self.would_execute,
            "denial_reason": self.denial_reason,
            "steps": [step.as_dict() for step in self.steps],
        }


def _detached_keys(value: Any, *, allow_none: bool) -> tuple[Any, ...] | None:
    """Copy only ordinary sequence inputs, leaving malformed values fail-closed."""
    if value is None and allow_none:
        return None
    if type(value) not in (tuple, list):
        return None
    return tuple(value)


def _detached_durable_intent(value: Any) -> Any:
    """Copy recorded intent evidence and replace unrecognized caller objects."""
    if value is None:
        return None
    if not isinstance(value, RecordedDurableIntent):
        return _MALFORMED_DURABLE_INTENT
    try:
        return RecordedDurableIntent(
            value.durable_intent_id,
            value.intended_quantity,
            value.account_id,
            value.instrument,
            value.order_id,
            value.side,
            value.canonical_contract,
            value.source_account,
            value.requested_action,
        )
    except (AttributeError, TypeError, ValueError):
        return _MALFORMED_DURABLE_INTENT


def _valid_owner_and_ttl(owner_id: Any, ttl_seconds: Any) -> bool:
    """Match the public lease boundary before invoking the lease capability."""
    if not isinstance(owner_id, str) or not 1 <= len(owner_id) <= 128:
        return False
    if not owner_id.isascii() or not owner_id[0].isalnum():
        return False
    if not all(character.isalnum() or character in "._:-" for character in owner_id):
        return False
    return (
        not isinstance(ttl_seconds, bool)
        and isinstance(ttl_seconds, int)
        and MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS
    )


def _proposal_identity(proposal: Any) -> tuple[str, str, str] | None:
    """Accept only an exact proposal regenerated by the public dispatcher."""
    if not isinstance(proposal, RemediationProposal):
        return None
    try:
        if proposal.contract_version != CONTRACT_VERSION:
            return None
        if not isinstance(proposal.remediation_class, RemediationClass):
            return None
        if not isinstance(proposal.affected_scope, RemediationTarget):
            return None
        if (
            not isinstance(proposal.affected_scope.kind, str)
            or type(proposal.affected_scope.attributes) is not tuple
            or not all(
                type(pair) is tuple
                and len(pair) == 2
                and type(pair[0]) is str
                and type(pair[1]) is str
                for pair in proposal.affected_scope.attributes
            )
            or not isinstance(proposal.idempotency_key, str)
        ):
            return None
        suffix = (
            f":{CONTRACT_VERSION}:{proposal.remediation_class.value}:"
            f"{proposal.affected_scope.digest}:0:proposal"
        )
        if not proposal.idempotency_key.endswith(suffix):
            return None
        incident_id = proposal.idempotency_key[:-len(suffix)]
        if not incident_id or str(uuid.UUID(incident_id)) != incident_id:
            return None
        alert_type = next(
            alert
            for alert, remediation_class in ALLOWED_REMEDIATION_BY_ALERT_TYPE.items()
            if remediation_class is proposal.remediation_class
        )
        canonical = dispatch_remediation(RemediationRequest(
            incident_id,
            alert_type,
            proposal.remediation_class.value,
            proposal.affected_scope.as_affected_scope(),
        )).proposal
        if canonical is None or proposal != canonical:
            return None
        return incident_id, proposal.idempotency_key, proposal.remediation_class.value
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError, RecursionError):
        return None


def _selected_steps(
    proposal: RemediationProposal,
    selected_keys: tuple[Any, ...] | None,
) -> tuple[OrderedStep, ...] | None:
    """Accept a duplicate-free canonical subsequence in canonical order only."""
    if (
        not isinstance(proposal.steps, tuple)
        or not proposal.steps
        or not all(
            isinstance(step, OrderedStep)
            and not isinstance(step.ordinal, bool)
            and isinstance(step.ordinal, int)
            and isinstance(step.kind, StepKind)
            and type(step.idempotency_key) is str
            and step.idempotency_key
            for step in proposal.steps
        )
    ):
        return None
    if selected_keys is None:
        return proposal.steps
    if not selected_keys or not all(type(key) is str and key for key in selected_keys):
        return None
    canonical_keys = tuple(step.idempotency_key for step in proposal.steps)
    if len(selected_keys) != len(set(selected_keys)):
        return None
    selected_indexes: list[int] = []
    for key in selected_keys:
        try:
            selected_indexes.append(canonical_keys.index(key))
        except ValueError:
            return None
    if selected_indexes != sorted(selected_indexes):
        return None
    return tuple(proposal.steps[index] for index in selected_indexes)


def _valid_completion_history(value: tuple[Any, ...] | None) -> bool:
    return value is not None and all(type(key) is str and key for key in value)


def _invalid_evidence(reason: str, identity: tuple[str, str, str] | None = None) -> ResponderCycleEvidence:
    incident_id, proposal_key, remediation_class = identity or (None, None, None)
    return ResponderCycleEvidence(
        ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
        None, None, None, False, reason, (),
    )


def _is_aware_datetime(value: Any) -> bool:
    """Accept a datetime only when it carries a usable UTC offset."""
    if not isinstance(value, datetime) or value.tzinfo is None:
        return False
    try:
        return value.utcoffset() is not None
    except (AttributeError, TypeError, ValueError):
        return False


def _valid_lease(
    result: Any,
    incident_id: str,
    owner_id: str,
    now: datetime,
) -> tuple[str, str, str] | None:
    """Accept current UUID lease evidence for the canonical incident tuple only."""
    if not isinstance(result, ClaimResult):
        return None
    if result.disposition not in (ClaimDisposition.ACQUIRED, ClaimDisposition.RENEWED):
        return None
    if not isinstance(result.lease, Lease):
        return None
    lease = result.lease
    if type(lease.lease_id) is not uuid.UUID or type(lease.incident_id) is not uuid.UUID:
        return None
    if (
        type(lease.owner_id) is not str
        or lease.owner_id != owner_id
        or str(lease.incident_id) != incident_id
    ):
        return None
    expires_at = lease.expires_at
    if not _is_aware_datetime(expires_at):
        return None
    try:
        if expires_at <= now:
            return None
        expires_at_evidence = expires_at.astimezone(timezone.utc).isoformat()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return result.disposition.value, str(lease.lease_id), expires_at_evidence


class MonitoringOnlyResponderCoordinator:
    """Compose lease evidence and authority evidence without invoking an action."""

    def __init__(
        self,
        lease_capability: LeaseCapability,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self._lease_capability = lease_capability
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def coordinate(self, request: Any) -> ResponderCycleEvidence:
        """Record hypothetical decisions for selected steps after ownership succeeds."""
        if not isinstance(request, ResponderCycleRequest):
            return _invalid_evidence("invalid_cycle_request")
        identity = _proposal_identity(request.proposal)
        if identity is None:
            return _invalid_evidence("invalid_proposal")
        if not _valid_owner_and_ttl(request.owner_id, request.ttl_seconds):
            return _invalid_evidence("invalid_lease_request", identity)
        if not _valid_completion_history(request.completed_step_idempotency_keys):
            return _invalid_evidence("invalid_completion_history", identity)
        steps = _selected_steps(request.proposal, request.selected_step_idempotency_keys)
        if steps is None:
            return _invalid_evidence("invalid_step_selection", identity)

        incident_id, proposal_key, remediation_class = identity
        try:
            now = self._clock()
        except Exception:
            return _invalid_evidence("invalid_coordinator_clock", identity)
        if not _is_aware_datetime(now):
            return _invalid_evidence("invalid_coordinator_clock", identity)
        try:
            claim = self._lease_capability.acquire(incident_id, request.owner_id, request.ttl_seconds)
        except Exception:
            return ResponderCycleEvidence(
                ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                None, None, None, False, "lease_capability_failure", (),
            )
        if not isinstance(claim, ClaimResult) or not isinstance(claim.disposition, ClaimDisposition):
            return ResponderCycleEvidence(
                ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                None, None, None, False, "invalid_lease_result", (),
            )
        if claim.disposition in (ClaimDisposition.BUSY, ClaimDisposition.INELIGIBLE):
            if claim.lease is not None:
                return ResponderCycleEvidence(
                    ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                    None, None, None, False, "invalid_lease_result", (),
                )
            return ResponderCycleEvidence(
                ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                claim.disposition.value, None, None, False, "lease_not_acquired", (),
            )
        lease_identity = _valid_lease(claim, incident_id, request.owner_id, now)
        if lease_identity is None:
            return ResponderCycleEvidence(
                ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                None, None, None, False, "invalid_lease_result", (),
            )
        lease_disposition, lease_id, lease_expires_at = lease_identity
        evidence: list[StepCycleEvidence] = []
        for step in steps:
            is_reuse_existing_recovery = step.kind is StepKind.REUSE_EXISTING_RECOVERY
            authority_request = ResponderActionRequest(
                proposal=request.proposal,
                step=step,
                affected_scope=request.proposal.affected_scope.as_affected_scope(),
                proposal_idempotency_key=request.proposal.idempotency_key,
                step_idempotency_key=step.idempotency_key,
                action=(
                    AuthorityAction.RESTORE_INTENDED_EXPOSURE
                    if is_reuse_existing_recovery
                    else AuthorityAction.PROPOSED_STEP
                ),
                requested_quantity=(request.requested_quantity if is_reuse_existing_recovery else None),
                durable_intent=(request.durable_intent if is_reuse_existing_recovery else None),
                completed_step_idempotency_keys=request.completed_step_idempotency_keys,
                position_is_open=request.position_is_open,
            )
            decision = evaluate_responder_authority(authority_request)
            adapter_intent = project_monitoring_intent(
                lease_disposition=claim.disposition,
                incident_id=incident_id,
                lease_id=lease_id,
                authority_request=authority_request,
                authority_decision=decision,
            )
            if decision.would_authorize and adapter_intent is None:
                return ResponderCycleEvidence(
                    ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
                    lease_disposition, lease_id, lease_expires_at, False,
                    "adapter_projection_failure", (),
                )
            evidence.append(StepCycleEvidence(
                incident_id=incident_id,
                proposal_idempotency_key=proposal_key,
                lease_id=lease_id,
                ordinal=step.ordinal,
                step_kind=step.kind.value,
                step_idempotency_key=step.idempotency_key,
                authority_decision_idempotency_key=decision.decision_idempotency_key,
                would_authorize=decision.would_authorize,
                would_execute=False,
                denial_reason=decision.denial_reason.value if decision.denial_reason is not None else None,
                affected_scope=decision.affected_scope,
                adapter_intent=adapter_intent,
            ))
        return ResponderCycleEvidence(
            ACTIVATION_MODE, incident_id, proposal_key, remediation_class,
            lease_disposition, lease_id, lease_expires_at, False, None, tuple(evidence),
        )


def coordinate_monitoring_cycle(
    lease_capability: LeaseCapability,
    request: Any,
    *,
    clock: Callable[[], datetime] | None = None,
) -> ResponderCycleEvidence:
    """Convenience entry point for one monitoring-only responder cycle."""
    return MonitoringOnlyResponderCoordinator(lease_capability, clock=clock).coordinate(request)
