#!/usr/bin/env python3
"""Pure, inert authority decisions for canonical remediation proposal steps.

This contract is deliberately not an adapter.  It evaluates evidence supplied
by a future adapter and only returns a hypothetical decision.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from incident_remediation import (
    CONTRACT_VERSION,
    OrderedStep,
    RemediationClass,
    RemediationProposal,
    RemediationRequest,
    RemediationTarget,
    StepKind,
    dispatch_remediation,
)

DECISION_NAMESPACE = "ralph:responder-authority:v1"


class AuthorityAction(str, Enum):
    """The closed set of action representations this inert contract recognizes."""

    PROPOSED_STEP = "proposed_step"
    WINDOWS_REBOOT = "windows_reboot"
    WINDOWS_SHUTDOWN = "windows_shutdown"
    WINDOWS_LOGOUT = "windows_logout"
    WINDOWS_SESSION_TRANSFER = "windows_session_transfer"
    PROVIDER_STOP = "provider_stop"
    PROVIDER_START = "provider_start"
    PROVIDER_RECONNECT = "provider_reconnect"
    PROVIDER_RESTART = "provider_restart"
    NINJATRADER_CLOSE = "ninjatrader_close"
    NINJATRADER_LAUNCH = "ninjatrader_launch"
    NINJATRADER_TERMINATE = "ninjatrader_terminate"
    BROKER_PLACE_ORDER = "broker_place_order"
    BROKER_CLOSE_ORDER = "broker_close_order"
    BROKER_FLATTEN = "broker_flatten"
    COPIER_CONTAIN = "copier_contain"
    COPIER_RESUME = "copier_resume"
    COPIER_REPAIR = "copier_repair"
    NEW_EXPOSURE = "new_exposure"
    RESTORE_INTENDED_EXPOSURE = "restore_intended_exposure"
    COMMERCIAL_TRANSACTION = "commercial_transaction"
    EXTERNAL_SUPPORT_SUBMISSION = "external_support_submission"
    GLOBAL_DESTRUCTIVE = "global_destructive"
    DISABLE_MONITORING = "disable_monitoring"


class DenialReason(str, Enum):
    """Stable machine-readable reasons for every denied decision."""

    INVALID_REQUEST = "invalid_request"
    INVALID_PROPOSAL = "invalid_proposal"
    INVALID_STEP = "invalid_step"
    PROPOSAL_IDENTITY_MISMATCH = "proposal_identity_mismatch"
    STEP_IDENTITY_MISMATCH = "step_identity_mismatch"
    SCOPE_MISMATCH = "scope_mismatch"
    MALFORMED_COMPLETION_HISTORY = "malformed_completion_history"
    PREREQUISITE_STEP_INCOMPLETE = "prerequisite_step_incomplete"
    DUPLICATE_DESTRUCTIVE_ACTION = "duplicate_destructive_action"
    WINDOWS_REBOOT_PROHIBITED = "windows_reboot_prohibited"
    WINDOWS_SHUTDOWN_PROHIBITED = "windows_shutdown_prohibited"
    WINDOWS_LOGOUT_PROHIBITED = "windows_logout_prohibited"
    WINDOWS_SESSION_TRANSFER_PROHIBITED = "windows_session_transfer_prohibited"
    PROVIDER_RESTART_PROHIBITED = "provider_restart_prohibited"
    OPERATION_STEP_MISMATCH = "operation_step_mismatch"
    NEW_EXPOSURE_PROHIBITED = "new_exposure_prohibited"
    INTENT_REQUIRED = "intent_required"
    RESTORE_STEP_MISMATCH = "restore_step_mismatch"
    INTENT_MISMATCH = "intent_mismatch"
    INVALID_QUANTITY = "invalid_quantity"
    QUANTITY_INCREASE_PROHIBITED = "quantity_increase_prohibited"
    QUANTITY_NOT_APPLICABLE = "quantity_not_applicable"
    COMMERCIAL_TRANSACTION_PROHIBITED = "commercial_transaction_prohibited"
    EXTERNAL_SUPPORT_SUBMISSION_PROHIBITED = "external_support_submission_prohibited"
    GLOBAL_DESTRUCTIVE_ACTION_PROHIBITED = "global_destructive_action_prohibited"
    OPEN_POSITION_MONITORING_REQUIRED = "open_position_monitoring_required"
    MONITORING_DISABLE_PROHIBITED = "monitoring_disable_prohibited"
    UNKNOWN_ACTION = "unknown_action"


@dataclass(frozen=True)
class RecordedDurableIntent:
    """The exact, already-recorded Ralph intent offered for a close recovery.

    The optional routing fields preserve compatibility with the monitoring-only
    authority contract. A production broker capability must provide all of
    them so the source intent binds the requested account and contract.
    """

    durable_intent_id: str
    intended_quantity: int
    account_id: str | None = None
    instrument: str | None = None
    order_id: str | None = None
    side: str | None = None
    # These fields are the authoritative execution-intents/live-orders routing
    # facts. Legacy callers may omit them, but broker capability validation does
    # not accept an omitted canonical routing record.
    canonical_contract: str | None = None
    source_account: str | None = None
    requested_action: str | None = None


@dataclass(frozen=True)
class ResponderActionRequest:
    """Caller evidence for one proposed step; nested caller data is detached."""

    proposal: Any
    step: Any
    affected_scope: Mapping[str, Any]
    proposal_idempotency_key: Any
    step_idempotency_key: Any
    action: Any
    requested_quantity: Any = None
    durable_intent: Any = None
    completed_step_idempotency_keys: Any = ()
    position_is_open: Any = False
    # Reference only: capability SQL must independently verify the signed proof.
    lifecycle_absence_proof_id: Any = None

    def __post_init__(self) -> None:
        scope = self.affected_scope
        copied_scope = copy.deepcopy(dict(scope)) if isinstance(scope, Mapping) else None
        object.__setattr__(
            self,
            "affected_scope",
            MappingProxyType(copied_scope) if copied_scope is not None else None,
        )
        completed = self.completed_step_idempotency_keys
        if isinstance(completed, (str, bytes)):
            copied_completed: tuple[Any, ...] | None = None
        else:
            try:
                copied_completed = tuple(copy.deepcopy(completed))
            except (TypeError, ValueError, RecursionError):
                copied_completed = None
        object.__setattr__(self, "completed_step_idempotency_keys", copied_completed)


@dataclass(frozen=True)
class AuthorityDecision:
    """An immutable, non-executing answer to one authority request."""

    contract_version: str
    decision_idempotency_key: str
    would_authorize: bool
    denial_reason: DenialReason | None
    remediation_class: RemediationClass | None
    step_kind: StepKind | None
    affected_scope: tuple[tuple[str, str], ...] | None


_REPRESENTATIVE_ALERT_TYPES: Mapping[RemediationClass, str] = MappingProxyType({
    RemediationClass.NINJATRADER_RECOVERY: "ninjatrader_unhealthy",
    RemediationClass.STALE_TICK_RECOVERY: "stale_tick_detected",
    RemediationClass.COPIER_REPAIR: "copier_follower_unarmed",
    RemediationClass.FAILED_ORDER_CLOSE_RECOVERY: "failed_order",
})

_DESTRUCTIVE_STEP_KINDS = frozenset({
    StepKind.VISIBLE_CLOSE,
    StepKind.BOUNDED_FORCED_TERMINATION,
    StepKind.SCOPED_CONTAINMENT,
    StepKind.BOUNDED_REPAIR,
})

# Canonical proposal identity, not caller-supplied action prose, determines
# whether a step is provider lifecycle control.  Keeping this at the authority
# chokepoint prevents a generic PROPOSED_STEP label, command alias, or future
# adapter wrapper from turning a NinjaTrader stop/start sequence into an
# authorized provider restart.
_PROVIDER_LIFECYCLE_STEP_KINDS = frozenset({
    StepKind.VISIBLE_CLOSE,
    StepKind.BOUNDED_FORCED_TERMINATION,
    StepKind.NORMAL_LAUNCH,
})

# The canonical stale-tick feed-restoration step uses the existing provider
# disconnect/reconnect path.  Deny that exact semantic operation even when an
# adapter labels it as the generic proposed step; other stale-tick steps remain
# independently evaluated.
_STALE_TICK_PROVIDER_LIFECYCLE_STEP_KINDS = frozenset({
    StepKind.FEED_RESTORATION,
})

# Typed action names are deliberately paired to canonical proposal semantics.
# The executor performs the additional host/account/order/risk checks; this
# pure authority layer never accepts a command, target alias, or free-form text.
_TYPED_OPERATION_STEPS: Mapping[AuthorityAction, tuple[RemediationClass, StepKind]] = MappingProxyType({
    AuthorityAction.PROVIDER_STOP: (RemediationClass.NINJATRADER_RECOVERY, StepKind.VISIBLE_CLOSE),
    AuthorityAction.NINJATRADER_CLOSE: (RemediationClass.NINJATRADER_RECOVERY, StepKind.VISIBLE_CLOSE),
    AuthorityAction.NINJATRADER_TERMINATE: (RemediationClass.NINJATRADER_RECOVERY, StepKind.BOUNDED_FORCED_TERMINATION),
    AuthorityAction.PROVIDER_START: (RemediationClass.NINJATRADER_RECOVERY, StepKind.NORMAL_LAUNCH),
    AuthorityAction.NINJATRADER_LAUNCH: (RemediationClass.NINJATRADER_RECOVERY, StepKind.NORMAL_LAUNCH),
    AuthorityAction.PROVIDER_RECONNECT: (RemediationClass.STALE_TICK_RECOVERY, StepKind.FEED_RESTORATION),
    AuthorityAction.COPIER_CONTAIN: (RemediationClass.STALE_TICK_RECOVERY, StepKind.SCOPED_CONTAINMENT),
    AuthorityAction.COPIER_RESUME: (RemediationClass.STALE_TICK_RECOVERY, StepKind.SCOPED_RESUME),
    AuthorityAction.COPIER_REPAIR: (RemediationClass.COPIER_REPAIR, StepKind.BOUNDED_REPAIR),
    AuthorityAction.BROKER_PLACE_ORDER: (RemediationClass.FAILED_ORDER_CLOSE_RECOVERY, StepKind.REUSE_EXISTING_RECOVERY),
    AuthorityAction.BROKER_CLOSE_ORDER: (RemediationClass.FAILED_ORDER_CLOSE_RECOVERY, StepKind.REUSE_EXISTING_RECOVERY),
    AuthorityAction.BROKER_FLATTEN: (RemediationClass.FAILED_ORDER_CLOSE_RECOVERY, StepKind.REUSE_EXISTING_RECOVERY),
})


def _integer_identity(value: int) -> list[Any]:
    """Return a bounded, exact-value-derived identity without decimal conversion."""
    negative = value < 0
    magnitude = -value if negative else value
    bit_length = magnitude.bit_length()
    byte_length = (bit_length + 7) // 8
    magnitude_bytes = magnitude.to_bytes(byte_length, "big")
    return [
        "int",
        "negative" if negative else "nonnegative",
        bit_length,
        hashlib.sha256(magnitude_bytes).hexdigest(),
    ]


def _identity_value(value: Any) -> list[Any]:
    """Represent identity inputs without serializing arbitrary caller objects."""
    if value is None:
        return ["none"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return _integer_identity(value)
    if isinstance(value, str):
        return ["str", value]
    return ["invalid", type(value).__module__, type(value).__qualname__]


def _decision_key(request: Any) -> str:
    """Return a bounded deterministic action identity without completion history."""
    if type(request) is not ResponderActionRequest:
        return f"{DECISION_NAMESPACE}:invalid"
    action = request.action
    action_value = action.value if type(action) is AuthorityAction else "invalid"
    intent = request.durable_intent
    intent_identity: list[Any]
    if type(intent) is RecordedDurableIntent:
        intent_identity = [
            "recorded_durable_intent",
            _identity_value(intent.durable_intent_id),
            _identity_value(intent.intended_quantity),
        ]
    else:
        intent_identity = ["other", *_identity_value(intent)]
    payload = {
        "action": action_value,
        "durable_intent": intent_identity,
        "proposal_key": _identity_value(request.proposal_idempotency_key),
        "requested_quantity": _identity_value(request.requested_quantity),
        "step_key": _identity_value(request.step_idempotency_key),
    }
    if request.lifecycle_absence_proof_id is not None:
        payload["lifecycle_absence_proof_id"] = _identity_value(request.lifecycle_absence_proof_id)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{DECISION_NAMESPACE}:{hashlib.sha256(encoded).hexdigest()}"


def _denied(
    request: Any,
    reason: DenialReason,
    remediation_class: RemediationClass | None = None,
    step_kind: StepKind | None = None,
    scope: tuple[tuple[str, str], ...] | None = None,
) -> AuthorityDecision:
    return AuthorityDecision(
        CONTRACT_VERSION,
        _decision_key(request),
        False,
        reason,
        remediation_class,
        step_kind,
        scope,
    )


def _proposal_incident_identity(proposal: RemediationProposal) -> str | None:
    """Recover the opaque incident identity from the proposal-key suffix."""
    suffix = (
        f":{CONTRACT_VERSION}:{proposal.remediation_class.value}:"
        f"{proposal.affected_scope.digest}:0:proposal"
    )
    key = proposal.idempotency_key
    if not isinstance(key, str) or not key.endswith(suffix):
        return None
    incident_identity = key[:-len(suffix)]
    return incident_identity or None


def _canonical_proposal(proposal: RemediationProposal, incident_identity: str) -> RemediationProposal | None:
    """Regenerate the exact public-dispatch proposal for the recovered identity."""
    scope = proposal.affected_scope.as_affected_scope()
    result = dispatch_remediation(RemediationRequest(
        incident_identity,
        _REPRESENTATIVE_ALERT_TYPES[proposal.remediation_class],
        proposal.remediation_class.value,
        scope,
    ))
    return result.proposal


def _validate_proposal(request: ResponderActionRequest) -> tuple[
    RemediationProposal, OrderedStep, tuple[tuple[str, str], ...], str
] | DenialReason:
    proposal = request.proposal
    if type(proposal) is not RemediationProposal:
        return DenialReason.INVALID_PROPOSAL
    if proposal.contract_version != CONTRACT_VERSION:
        return DenialReason.INVALID_PROPOSAL
    if type(proposal.remediation_class) is not RemediationClass or type(proposal.affected_scope) is not RemediationTarget:
        return DenialReason.INVALID_PROPOSAL
    if type(proposal.affected_scope.as_affected_scope()) is not dict:
        return DenialReason.INVALID_PROPOSAL
    incident_identity = _proposal_incident_identity(proposal)
    if incident_identity is None:
        return DenialReason.INVALID_PROPOSAL
    canonical_proposal = _canonical_proposal(proposal, incident_identity)
    if canonical_proposal is None or proposal != canonical_proposal:
        return DenialReason.INVALID_PROPOSAL
    if request.proposal_idempotency_key != proposal.idempotency_key:
        return DenialReason.PROPOSAL_IDENTITY_MISMATCH
    if type(request.step) is not OrderedStep:
        return DenialReason.INVALID_STEP
    matching_steps = [step for step in proposal.steps if step.idempotency_key == request.step.idempotency_key]
    if len(matching_steps) != 1 or request.step != matching_steps[0]:
        return DenialReason.STEP_IDENTITY_MISMATCH
    step = matching_steps[0]
    if request.step_idempotency_key != step.idempotency_key:
        return DenialReason.STEP_IDENTITY_MISMATCH
    canonical_scope = proposal.affected_scope.as_affected_scope()
    if not isinstance(request.affected_scope, Mapping) or dict(request.affected_scope) != canonical_scope:
        return DenialReason.SCOPE_MISMATCH
    scope = tuple(sorted(canonical_scope.items()))
    return proposal, step, scope, incident_identity


def _valid_quantity(value: Any) -> bool:
    return type(value) is int and value > 0


def _completion_history_is_valid(value: Any, proposal: RemediationProposal) -> bool:
    """Accept each canonical step key at most once as detached completion evidence."""
    if type(value) is not tuple or not all(type(key) is str and key for key in value):
        return False
    completed = frozenset(value)
    canonical = frozenset(step.idempotency_key for step in proposal.steps)
    return len(completed) == len(value) and completed <= canonical


def _preceding_steps_are_complete(
    proposal: RemediationProposal,
    step: OrderedStep,
    completed_step_keys: tuple[Any, ...],
) -> bool:
    """Require durable completion evidence for every earlier canonical step."""
    selected_index = proposal.steps.index(step)
    completed = frozenset(completed_step_keys)
    return all(previous.idempotency_key in completed for previous in proposal.steps[:selected_index])


def evaluate_responder_authority(request: Any) -> AuthorityDecision:
    """Return a deterministic hypothetical decision without performing an action."""
    if type(request) is not ResponderActionRequest:
        return _denied(request, DenialReason.INVALID_REQUEST)
    try:
        validated = _validate_proposal(request)
    except (AttributeError, KeyError, TypeError, ValueError):
        return _denied(request, DenialReason.INVALID_PROPOSAL)
    if isinstance(validated, DenialReason):
        return _denied(request, validated)
    proposal, step, scope, _incident_identity = validated
    if not _completion_history_is_valid(request.completed_step_idempotency_keys, proposal):
        return _denied(request, DenialReason.MALFORMED_COMPLETION_HISTORY, proposal.remediation_class, step.kind, scope)
    if not isinstance(request.position_is_open, bool):
        return _denied(request, DenialReason.INVALID_REQUEST, proposal.remediation_class, step.kind, scope)
    if type(request.action) is not AuthorityAction:
        return _denied(request, DenialReason.UNKNOWN_ACTION, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.WINDOWS_REBOOT:
        return _denied(request, DenialReason.WINDOWS_REBOOT_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.WINDOWS_SHUTDOWN:
        return _denied(request, DenialReason.WINDOWS_SHUTDOWN_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.WINDOWS_LOGOUT:
        return _denied(request, DenialReason.WINDOWS_LOGOUT_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.WINDOWS_SESSION_TRANSFER:
        return _denied(
            request,
            DenialReason.WINDOWS_SESSION_TRANSFER_PROHIBITED,
            proposal.remediation_class,
            step.kind,
            scope,
        )
    if request.action is AuthorityAction.PROVIDER_RESTART:
        return _denied(request, DenialReason.PROVIDER_RESTART_PROHIBITED, proposal.remediation_class, step.kind, scope)
    typed_step = _TYPED_OPERATION_STEPS.get(request.action)
    if typed_step is not None and typed_step != (proposal.remediation_class, step.kind):
        return _denied(request, DenialReason.OPERATION_STEP_MISMATCH, proposal.remediation_class, step.kind, scope)
    if request.action in {
        AuthorityAction.PROVIDER_STOP,
        AuthorityAction.PROVIDER_START,
        AuthorityAction.PROVIDER_RECONNECT,
        AuthorityAction.NINJATRADER_CLOSE,
        AuthorityAction.NINJATRADER_LAUNCH,
        AuthorityAction.NINJATRADER_TERMINATE,
    } and request.position_is_open is not False:
        return _denied(request, DenialReason.OPEN_POSITION_MONITORING_REQUIRED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.PROPOSED_STEP and (
        (proposal.remediation_class is RemediationClass.NINJATRADER_RECOVERY and step.kind in _PROVIDER_LIFECYCLE_STEP_KINDS)
        or (proposal.remediation_class is RemediationClass.STALE_TICK_RECOVERY and step.kind in _STALE_TICK_PROVIDER_LIFECYCLE_STEP_KINDS)
    ):
        return _denied(request, DenialReason.OPERATION_STEP_MISMATCH, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.NEW_EXPOSURE:
        return _denied(request, DenialReason.NEW_EXPOSURE_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.COMMERCIAL_TRANSACTION:
        return _denied(request, DenialReason.COMMERCIAL_TRANSACTION_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.EXTERNAL_SUPPORT_SUBMISSION:
        return _denied(request, DenialReason.EXTERNAL_SUPPORT_SUBMISSION_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.GLOBAL_DESTRUCTIVE:
        return _denied(request, DenialReason.GLOBAL_DESTRUCTIVE_ACTION_PROHIBITED, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.DISABLE_MONITORING:
        reason = (
            DenialReason.OPEN_POSITION_MONITORING_REQUIRED
            if request.position_is_open
            else DenialReason.MONITORING_DISABLE_PROHIBITED
        )
        return _denied(request, reason, proposal.remediation_class, step.kind, scope)
    destructive = (
        request.action is AuthorityAction.RESTORE_INTENDED_EXPOSURE
        or step.kind in _DESTRUCTIVE_STEP_KINDS
    )
    if destructive and step.idempotency_key in request.completed_step_idempotency_keys:
        return _denied(request, DenialReason.DUPLICATE_DESTRUCTIVE_ACTION, proposal.remediation_class, step.kind, scope)
    absence_alternative = False
    if request.lifecycle_absence_proof_id is not None:
        proof = request.lifecycle_absence_proof_id
        proof_valid = (type(proof) is str and len(proof) == 36
                       and all(proof[i] == '-' for i in (8,13,18,23))
                       and all(c in '0123456789abcdef' for i,c in enumerate(proof) if i not in (8,13,18,23)))
        if (not proof_valid or request.action is not AuthorityAction.NINJATRADER_LAUNCH
                or step.kind is not StepKind.NORMAL_LAUNCH or request.completed_step_idempotency_keys != ()):
            return _denied(request, DenialReason.INVALID_REQUEST, proposal.remediation_class, step.kind, scope)
        # Absence reconciles the close attempt and makes the conditional forced
        # termination unnecessary. Neither predecessor is claimed successful.
        absence_alternative = True
    if not absence_alternative and not _preceding_steps_are_complete(proposal, step, request.completed_step_idempotency_keys):
        return _denied(request, DenialReason.PREREQUISITE_STEP_INCOMPLETE, proposal.remediation_class, step.kind, scope)
    if typed_step is not None and request.action not in {
        AuthorityAction.BROKER_PLACE_ORDER, AuthorityAction.BROKER_CLOSE_ORDER, AuthorityAction.BROKER_FLATTEN,
    }:
        if request.requested_quantity is not None or request.durable_intent is not None:
            return _denied(request, DenialReason.QUANTITY_NOT_APPLICABLE, proposal.remediation_class, step.kind, scope)
        return AuthorityDecision(CONTRACT_VERSION, _decision_key(request), True, None, proposal.remediation_class, step.kind, scope)
    if request.action is AuthorityAction.PROPOSED_STEP:
        if step.kind is StepKind.REUSE_EXISTING_RECOVERY:
            return _denied(request, DenialReason.INTENT_REQUIRED, proposal.remediation_class, step.kind, scope)
        if request.requested_quantity is not None or request.durable_intent is not None:
            return _denied(request, DenialReason.QUANTITY_NOT_APPLICABLE, proposal.remediation_class, step.kind, scope)
        return AuthorityDecision(CONTRACT_VERSION, _decision_key(request), True, None, proposal.remediation_class, step.kind, scope)
    if request.action in {
        AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        AuthorityAction.BROKER_PLACE_ORDER,
        AuthorityAction.BROKER_CLOSE_ORDER,
        AuthorityAction.BROKER_FLATTEN,
    }:
        intent = request.durable_intent
        if proposal.remediation_class is not RemediationClass.FAILED_ORDER_CLOSE_RECOVERY:
            return _denied(request, DenialReason.INTENT_REQUIRED, proposal.remediation_class, step.kind, scope)
        if step.kind is not StepKind.REUSE_EXISTING_RECOVERY:
            return _denied(request, DenialReason.RESTORE_STEP_MISMATCH, proposal.remediation_class, step.kind, scope)
        if type(intent) is not RecordedDurableIntent:
            return _denied(request, DenialReason.INTENT_REQUIRED, proposal.remediation_class, step.kind, scope)
        target_intent_id = proposal.affected_scope.as_affected_scope().get("durable_intent_id")
        if intent.durable_intent_id != target_intent_id:
            return _denied(request, DenialReason.INTENT_MISMATCH, proposal.remediation_class, step.kind, scope)
        if not _valid_quantity(intent.intended_quantity) or not _valid_quantity(request.requested_quantity):
            return _denied(request, DenialReason.INVALID_QUANTITY, proposal.remediation_class, step.kind, scope)
        if request.requested_quantity > intent.intended_quantity:
            return _denied(request, DenialReason.QUANTITY_INCREASE_PROHIBITED, proposal.remediation_class, step.kind, scope)
        return AuthorityDecision(CONTRACT_VERSION, _decision_key(request), True, None, proposal.remediation_class, step.kind, scope)
    return _denied(request, DenialReason.UNKNOWN_ACTION, proposal.remediation_class, step.kind, scope)
