#!/usr/bin/env python3
"""Reviewed typed handoff for agent-authorized operational actions.

This module deliberately has no shell, subprocess, SSH, provider, broker, or
order-client import.  A deployment must supply a reviewed executor implementing
``TypedOperationalExecutor``; the shipped executor fails closed as unavailable.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Mapping, Protocol

from incident_responder_authority import (
    AuthorityAction,
    AuthorityDecision,
    DenialReason,
    RecordedDurableIntent,
    ResponderActionRequest,
    evaluate_responder_authority,
)
from incident_remediation import CONTRACT_VERSION, RemediationClass, RemediationProposal, StepKind

_CAPABILITY_NAMESPACE = "ralph:production-capability:v1"
_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_OBSERVATION_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_MAX_PG_INT = 2_147_483_647


class CapabilityOperation(str, Enum):
    PROVIDER_STOP = "provider_stop"
    PROVIDER_START = "provider_start"
    PROVIDER_RECONNECT = "provider_reconnect"
    NINJATRADER_CLOSE = "ninjatrader_close"
    NINJATRADER_LAUNCH = "ninjatrader_launch"
    NINJATRADER_TERMINATE = "ninjatrader_terminate"
    BROKER_PLACE_ORDER = "broker_place_order"
    BROKER_CLOSE_ORDER = "broker_close_order"
    BROKER_FLATTEN = "broker_flatten"
    COPIER_CONTAIN = "copier_contain"
    COPIER_RESUME = "copier_resume"
    COPIER_REPAIR = "copier_repair"


_EXPECTED_POSTCONDITION = {
    CapabilityOperation.PROVIDER_STOP: "provider_stopped",
    CapabilityOperation.PROVIDER_START: "provider_started",
    CapabilityOperation.PROVIDER_RECONNECT: "provider_reconnected",
    CapabilityOperation.NINJATRADER_CLOSE: "ninjatrader_closed",
    CapabilityOperation.NINJATRADER_LAUNCH: "ninjatrader_launched",
    CapabilityOperation.NINJATRADER_TERMINATE: "ninjatrader_terminated",
    CapabilityOperation.BROKER_PLACE_ORDER: "broker_order_placed",
    CapabilityOperation.BROKER_CLOSE_ORDER: "broker_order_closed",
    CapabilityOperation.BROKER_FLATTEN: "broker_position_flat",
    CapabilityOperation.COPIER_CONTAIN: "copier_contained",
    CapabilityOperation.COPIER_RESUME: "copier_resumed",
    CapabilityOperation.COPIER_REPAIR: "copier_repaired",
}


class CapabilityResult(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    UNKNOWN = "unknown"
    UNAVAILABLE = "capability_unavailable"
    DENIED = "denied"


class CapabilityDenial(str, Enum):
    INVALID_REQUEST = "invalid_request"
    AUTHORITY_NOT_GRANTED = "authority_not_granted"
    OPERATION_MISMATCH = "operation_mismatch"
    INVALID_SCOPE = "invalid_scope"
    SCOPE_MISMATCH = "scope_mismatch"
    OWNER_ATTESTATION_MISMATCH = "owner_attestation_mismatch"
    INVALID_GRANT = "invalid_grant"
    EXPIRED_GRANT = "expired_grant"
    INVALID_LEASE = "invalid_lease"
    EXPIRED_LEASE = "expired_lease"
    KILL_SWITCH_ACTIVE = "kill_switch_active"
    REPLAYED = "replayed"
    PREREQUISITE_INCOMPLETE = "prerequisite_incomplete"
    MARKET_OR_RISK_GATE = "market_or_risk_gate"
    QUANTITY_INCREASE = "quantity_increase"
    GLOBAL_DESTRUCTIVE = "global_destructive"
    FLATNESS_REQUIRED = "flatness_required"
    RISK_EVIDENCE_INVALID = "risk_evidence_invalid"
    PRECONDITION_EVIDENCE_INVALID = "precondition_evidence_invalid"
    INTENT_CONSUME_UNKNOWN = "intent_consume_unknown"
    RECEIPT_PERSISTENCE_FAILED = "receipt_persistence_failed"
    EXECUTOR_RESPONSE_INVALID = "executor_response_invalid"
    EXECUTION_FENCE_FAILED = "execution_fence_failed"


@dataclass(frozen=True)
class OperationScope:
    """Exact target binding; blank or wildcard fields are never accepted."""

    host: str | None = None
    account_id: str | None = None
    instrument: str | None = None
    order_id: str | None = None
    copier_id: str | None = None
    quantity: int | None = None
    feed: str | None = None
    side: str | None = None
    provider: str | None = None


@dataclass(frozen=True)
class RiskAttestation:
    """Structured, fresh evidence returned by the trusted risk gate."""

    market_window_open: bool
    firm_risk_approved: bool
    copier_coverage_confirmed: bool
    slippage_within_limit: bool
    flatness_confirmed: bool = False
    working_orders_clear: bool = False
    scope_digest: str = ""
    evidence_id: str = ""
    observed_at: datetime | None = None
    position_quantity: int | None = None
    position_side: str | None = None
    working_order_count: int | None = None
    source_intent_id: str | None = None


@dataclass(frozen=True)
class PreconditionEvidence:
    """Fresh durable evidence for the exact canonical predecessor chain."""

    proposal_idempotency_key: str
    step_idempotency_key: str
    completed_step_idempotency_keys: tuple[str, ...]
    evidence_id: str
    verified_at: datetime
    source_intent: RecordedDurableIntent | None = None


@dataclass(frozen=True)
class ObservationEvidence:
    """Structured, exact-scope evidence observed after a successful action."""

    scope_digest: str
    observed_scope: OperationScope
    observation_id: str
    observed_at: datetime
    flat_after_action: bool
    postcondition: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope_digest": self.scope_digest,
            "observed_scope": {
                "host": self.observed_scope.host,
                "account_id": self.observed_scope.account_id,
                "instrument": self.observed_scope.instrument,
                "order_id": self.observed_scope.order_id,
                "copier_id": self.observed_scope.copier_id,
                "quantity": self.observed_scope.quantity,
                "feed": self.observed_scope.feed,
                "side": self.observed_scope.side,
                "provider": self.observed_scope.provider,
            },
            "observation_id": self.observation_id,
            "observed_at": (_utc(self.observed_at) or self.observed_at).isoformat(),
            "flat_after_action": self.flat_after_action,
            "postcondition": self.postcondition,
        }


@dataclass(frozen=True)
class CapabilityGrant:
    grant_id: uuid.UUID
    incident_id: str
    proposal_idempotency_key: str
    step_idempotency_key: str
    operation: CapabilityOperation
    scope_digest: str
    owner_id: str
    issued_at: datetime
    expires_at: datetime
    issuer_id: str
    signature: bytes
    source_intent_id: str | None = None
    authority_decision_idempotency_key: str = ""


@dataclass(frozen=True)
class CapabilityLease:
    lease_id: uuid.UUID
    grant_id: uuid.UUID
    incident_id: str
    owner_id: str
    expires_at: datetime
    active: bool


@dataclass(frozen=True)
class DurableOperationIntent:
    """One durable intent exactly bound to one grant and lease identity."""

    intent_id: uuid.UUID
    grant_id: uuid.UUID
    lease_id: uuid.UUID
    incident_id: str
    proposal_idempotency_key: str
    step_idempotency_key: str
    operation: CapabilityOperation
    scope_digest: str
    replay_key: str
    owner_id: str
    source_intent_id: str | None = None


@dataclass(frozen=True)
class CapabilityRequest:
    operation: CapabilityOperation
    authority_action: AuthorityAction
    authority_decision: AuthorityDecision
    authority_request: ResponderActionRequest
    incident_id: str
    proposal_idempotency_key: str
    step_idempotency_key: str
    owner_id: str
    scope: OperationScope
    grant: CapabilityGrant
    lease: CapabilityLease
    durable_intent: DurableOperationIntent
    risk: RiskAttestation
    completed_step_idempotency_keys: tuple[str, ...]
    prior_position_quantity: int | None = None
    prior_position_side: str | None = None


@dataclass(frozen=True)
class ExecutionReceipt:
    """The only outcome contract returned by this boundary, including denial."""

    receipt_id: str
    result: CapabilityResult
    operation: CapabilityOperation | None
    incident_id: str | None
    replay_key: str | None
    execution_claim_id: uuid.UUID | None = None
    denial: CapabilityDenial | None = None
    detail: str | None = None
    observation: ObservationEvidence | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "result": self.result.value,
            "operation": self.operation.value if self.operation is not None else None,
            "incident_id": self.incident_id,
            "replay_key": self.replay_key,
            "execution_claim_id": str(self.execution_claim_id) if self.execution_claim_id is not None else None,
            "denial": self.denial.value if self.denial is not None else None,
            "detail": self.detail,
            "observation": self.observation.as_dict() if self.observation is not None else None,
        }


@dataclass(frozen=True)
class OperationalOutcome:
    """Typed executor result with independently observed post-action state."""

    result: CapabilityResult
    operation: CapabilityOperation
    reconciled_scope_digest: str
    flat_after_action: bool = False
    observed_scope: OperationScope | None = None
    observation_id: str = ""
    observed_at: datetime | None = None
    postcondition: str = ""


class DurableIntentStore(Protocol):
    """Production implementations may call only guarded database routines."""

    def verify_preconditions(self, request: CapabilityRequest) -> PreconditionEvidence | None:
        """Return fresh durable predecessor evidence for this exact request."""

    def consume_once(
        self,
        intent: DurableOperationIntent,
        lease: CapabilityLease,
        request: CapabilityRequest,
    ) -> bool:
        """Atomically consume and enqueue a pending receipt for this exact request."""

    def execution_fence(
        self,
        intent: DurableOperationIntent,
        lease: CapabilityLease,
        request: CapabilityRequest,
    ) -> uuid.UUID | None:
        """Claim the exact intent and return its unique execution claim ID."""

    def abort_pending(
        self,
        intent: DurableOperationIntent,
        request: CapabilityRequest,
        detail: CapabilityDenial,
    ) -> uuid.UUID | None:
        """Atomically terminalize a still-pending consumed intent as UNKNOWN."""

    def append_receipt(
        self,
        intent: DurableOperationIntent,
        claim_id: uuid.UUID,
        receipt: ExecutionReceipt,
    ) -> bool:
        """Append a receipt only for the exact durable execution claim."""

    def recover_execution_claim(self, intent: DurableOperationIntent) -> bool:
        """Close an expired claim as UNKNOWN through the guarded recovery routine."""

    def record_lifecycle_fallback(
        self, close_intent_id: uuid.UUID, terminate_intent_id: uuid.UUID,
        owner_id: str, process_id: int, process_started_at: datetime,
        gate_evidence_id: str, observed_at: datetime, maintenance_clear: bool,
        global_flat: bool, working_orders_clear: bool, custody_confirmed: bool,
    ) -> bool:
        """Persist exact process/custody gates before a terminate fence."""


class PostgresDurableIntentStore:
    """Production adapter for the guarded capability SQL routines.

    The connection is injected so the service owns credentials and pooling.  No
    capability tables are queried directly here: every operation goes through
    the SECURITY DEFINER routine from the production capability migration.
    """

    def __init__(self, capability_connection: Any, *, executor_connection: Any):
        if (capability_connection is None
                or not callable(getattr(capability_connection, "cursor", None))
                or executor_connection is None
                or not callable(getattr(executor_connection, "cursor", None))):
            raise TypeError("separate capability and executor DB-API connections are required")
        if capability_connection is executor_connection:
            raise ValueError("capability and executor connections must be distinct")
        self._capability_connection = capability_connection
        self._executor_connection = executor_connection

    def _call(self, sql: str, params: tuple[Any, ...], *, decode_json: bool = False,
              executor: bool = False) -> Any:
        connection = self._executor_connection if executor else self._capability_connection
        cursor = connection.cursor()
        try:
            cursor.execute(sql, params)
            row = cursor.fetchone()
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            finally:
                cursor.close()
            raise
        cursor.close()
        if not row:
            return None
        value = row[0]
        if decode_json and isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return None
        return value

    @staticmethod
    def _scope_source(request: CapabilityRequest) -> str | None:
        return request.durable_intent.source_intent_id

    def verify_preconditions(self, request: CapabilityRequest) -> PreconditionEvidence | None:
        payload = self._call(
            "SELECT public.production_capability_verify_preconditions(%s,%s,%s,%s)",
            (request.proposal_idempotency_key, request.step_idempotency_key,
             request.owner_id, self._scope_source(request)),
            decode_json=True,
        )
        if not isinstance(payload, dict):
            return None
        keys = payload.get("completed_step_idempotency_keys")
        verified_at = payload.get("verified_at")
        if isinstance(verified_at, str):
            try:
                verified_at = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
            except ValueError:
                verified_at = None
        evidence_id = payload.get("evidence_id")
        if (not isinstance(evidence_id, str) or not evidence_id
                or not isinstance(keys, list)
                or any(type(key) is not str or not key for key in keys)
                or type(verified_at) is not datetime or _utc(verified_at) is None
                or payload.get("proposal_idempotency_key") != request.proposal_idempotency_key
                or payload.get("step_idempotency_key") != request.step_idempotency_key):
            return None
        source_payload = payload.get("source_intent")
        source = None
        if source_payload is not None:
            if not isinstance(source_payload, dict):
                return None
            required = ("durable_intent_id", "intended_quantity", "account_id",
                        "instrument", "order_id", "side")
            if (any(key not in source_payload for key in required)
                    or type(source_payload["durable_intent_id"]) is not str
                    or type(source_payload["intended_quantity"]) is not int
                    or source_payload["intended_quantity"] <= 0
                    or any(type(source_payload[key]) is not str or not source_payload[key]
                           for key in required if key != "intended_quantity")
                    or source_payload["side"] not in {"long", "short"}):
                return None
            source = RecordedDurableIntent(
                durable_intent_id=source_payload["durable_intent_id"],
                intended_quantity=source_payload["intended_quantity"],
                account_id=source_payload["account_id"],
                instrument=source_payload["instrument"],
                order_id=source_payload["order_id"],
                side=source_payload["side"],
            )
        return PreconditionEvidence(
            request.proposal_idempotency_key,
            request.step_idempotency_key,
            tuple(keys),
            evidence_id,
            _utc(verified_at),
            source,
        )

    def consume_once(self, intent: DurableOperationIntent, lease: CapabilityLease,
                     request: CapabilityRequest) -> bool:
        result = self._call(
            "SELECT public.production_capability_consume_intent(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (str(intent.intent_id), str(intent.grant_id), str(lease.lease_id), intent.owner_id,
             intent.operation.value, intent.scope_digest, intent.replay_key,
             intent.source_intent_id, request.risk.evidence_id,
             list(request.completed_step_idempotency_keys)),
        )
        return type(result) is bool and result

    def execution_fence(self, intent: DurableOperationIntent, lease: CapabilityLease,
                        request: CapabilityRequest) -> uuid.UUID | None:
        result = self._call(
            "SELECT public.production_capability_execution_fence(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (str(intent.intent_id), str(intent.grant_id), str(lease.lease_id), intent.owner_id,
             intent.operation.value, intent.scope_digest, intent.replay_key,
             intent.source_intent_id, request.risk.evidence_id,
             list(request.completed_step_idempotency_keys)),
        )
        if isinstance(result, uuid.UUID):
            return result
        if isinstance(result, str):
            try:
                return uuid.UUID(result)
            except ValueError:
                pass
        return None

    def abort_pending(self, intent: DurableOperationIntent, request: CapabilityRequest,
                      detail: CapabilityDenial) -> uuid.UUID | None:
        if type(detail) is not CapabilityDenial:
            return None
        result = self._call(
            "SELECT public.production_capability_abort_pending_intent(%s,%s,%s)",
            (str(intent.intent_id), intent.owner_id, f"reconciliation_{detail.value}"),
        )
        if isinstance(result, uuid.UUID):
            return result
        if isinstance(result, str):
            try:
                return uuid.UUID(result)
            except ValueError:
                pass
        return None

    def append_receipt(self, intent: DurableOperationIntent, claim_id: uuid.UUID,
                       receipt: ExecutionReceipt) -> bool:
        if type(claim_id) is not uuid.UUID or type(receipt) is not ExecutionReceipt:
            return False
        observation = receipt.observation.as_dict() if receipt.observation is not None else None
        result = self._call(
            "SELECT public.production_capability_record_receipt(%s,%s,%s,%s,%s,%s,%s::jsonb)",
            (receipt.receipt_id, str(intent.intent_id), str(claim_id), intent.owner_id,
             "success" if receipt.result is CapabilityResult.SUCCESS else "unknown",
             receipt.detail, json.dumps(observation, separators=(",", ":")) if observation is not None else None),
            executor=True,
        )
        return type(result) is bool and result

    def recover_execution_claim(self, intent: DurableOperationIntent) -> bool:
        """Recover only this owner's claim after the SQL liveness window expires."""
        result = self._call(
            "SELECT public.production_capability_recover_execution_claim(%s,%s)",
            (str(intent.intent_id), intent.owner_id),
        )
        return type(result) is bool and result

    def record_lifecycle_fallback(
        self, close_intent_id: uuid.UUID, terminate_intent_id: uuid.UUID,
        owner_id: str, process_id: int, process_started_at: datetime,
        gate_evidence_id: str, observed_at: datetime, maintenance_clear: bool,
        global_flat: bool, working_orders_clear: bool, custody_confirmed: bool,
    ) -> bool:
        if (type(close_intent_id) is not uuid.UUID or type(terminate_intent_id) is not uuid.UUID
                or type(process_id) is not int or process_id <= 0
                or type(process_started_at) is not datetime or type(observed_at) is not datetime
                or not all(type(value) is bool for value in (
                    maintenance_clear, global_flat, working_orders_clear, custody_confirmed))):
            return False
        result = self._call(
            "SELECT public.production_capability_record_lifecycle_fallback(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (str(close_intent_id), str(terminate_intent_id), owner_id, "nt-windows", process_id,
             process_started_at, gate_evidence_id, observed_at, maintenance_clear,
             global_flat, working_orders_clear, custody_confirmed),
        )
        return type(result) is bool and result


class RiskGate(Protocol):
    """Trusted live-state verifier for risk, position, and kill-switch evidence."""

    def verify(self, request: CapabilityRequest) -> RiskAttestation | None:
        """Return fresh, exact-scope authoritative evidence or None."""


class OperationalExecutorError(Exception):
    """Documented adapter failure whose external outcome must be reconciled."""


class TypedOperationalExecutor(Protocol):
    """A synchronous, bounded adapter receiving typed data only.

    The adapter owns transport/UI timeouts and cancellation. It MUST NOT detach
    work after returning or raise a timeout while its action can still run. The
    capability boundary invokes it synchronously so there is no orphan thread
    that can perform a late side effect after an UNKNOWN receipt is returned.
    """

    def execute(
        self,
        operation: CapabilityOperation,
        scope: OperationScope,
        replay_key: str,
        execution_claim_id: uuid.UUID,
    ) -> OperationalOutcome:
        """Perform exactly the bound action for this unique claim ID."""


class UnavailableOperationalExecutor:
    """Shipped default: no repository adapter is safe to bind here yet."""

    def execute(
        self,
        operation: CapabilityOperation,
        scope: OperationScope,
        replay_key: str,
        execution_claim_id: uuid.UUID,
    ) -> OperationalOutcome:
        return OperationalOutcome(CapabilityResult.UNAVAILABLE, operation, scope_digest(scope))


def scope_digest(scope: OperationScope) -> str:
    """Hash only an exact scope value; malformed caller objects have no digest."""
    if type(scope) is not OperationScope:
        raise TypeError("scope must be an exact OperationScope")
    payload = {"account_id": scope.account_id, "copier_id": scope.copier_id, "feed": scope.feed,
               "host": scope.host, "instrument": scope.instrument, "order_id": scope.order_id,
               "provider": scope.provider, "quantity": scope.quantity, "side": scope.side}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def sign_grant(grant: CapabilityGrant, secret: bytes) -> bytes:
    if type(grant) is not CapabilityGrant or type(secret) is not bytes or len(secret) < 32:
        raise ValueError("capability issuer secret must be at least 32 bytes")
    issued, expires = _utc(grant.issued_at), _utc(grant.expires_at)
    if issued is None or expires is None:
        raise ValueError("capability grant times must be aware exact datetimes")
    payload = "|".join((str(grant.grant_id), grant.incident_id, grant.proposal_idempotency_key,
        grant.step_idempotency_key, grant.operation.value, grant.scope_digest, grant.owner_id,
        str(_epoch_microseconds(issued)), str(_epoch_microseconds(expires)), grant.issuer_id,
        grant.source_intent_id or "", grant.authority_decision_idempotency_key))
    return hmac.new(secret, payload.encode(), hashlib.sha256).digest()


def _epoch_microseconds(value: datetime) -> int:
    """Serialize UTC time without architecture-dependent floating-point rounding."""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = value - epoch
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


def _canonical_incident_id(value: Any) -> str | None:
    """Keep the Python boundary aligned with the SQL UUID identity schema."""
    if type(value) is not str:
        return None
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return None
    return value if str(parsed) == value else None


def execute_typed_capability(
    request: Any,
    *,
    issuer_secret: bytes | None,
    kill_switch_active: bool,
    intent_store: DurableIntentStore,
    risk_gate: RiskGate | None = None,
    executor: TypedOperationalExecutor | None = None,
    now: datetime | None = None,
) -> ExecutionReceipt:
    """Validate one action and return a typed receipt.

    Documented adapter failures become UNKNOWN; unexpected programming errors
    propagate to the service-level incident handler. ``now`` is the deterministic test seam. In production it is omitted and a
    fresh trusted clock sample is taken after each evidence-producing call.
    """
    fixed_now = _utc(now) if now is not None else None

    def trusted_clock() -> datetime | None:
        return fixed_now if now is not None else _utc(datetime.now(timezone.utc))

    trusted_now = trusted_clock()
    if trusted_now is None:
        return _generic(CapabilityResult.DENIED, CapabilityDenial.INVALID_REQUEST)
    try:
        receipt = _validate(
            request,
            issuer_secret,
            kill_switch_active,
            intent_store,
            risk_gate,
            trusted_now,
            trusted_clock,
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        # Known malformed-input failures become typed denial. Unexpected
        # programming failures must reach the service-level incident handler.
        return _generic(CapabilityResult.DENIED, CapabilityDenial.INVALID_REQUEST)
    if receipt is not None:
        return receipt
    assert type(request) is CapabilityRequest
    # The shipped default and an explicitly instantiated unavailable adapter do
    # not consume an intent. A reviewed adapter must be installed first.
    if executor is None or isinstance(executor, UnavailableOperationalExecutor):
        return _receipt(request, CapabilityResult.UNAVAILABLE)

    # Re-read trusted risk and durable predecessor evidence immediately before
    # consuming the one-shot intent. The store's guarded routine repeats the
    # durable check atomically; this second read closes the local stale window.
    final_now = trusted_clock()
    if final_now is None:
        return _receipt(request, CapabilityResult.UNKNOWN, CapabilityDenial.RISK_EVIDENCE_INVALID)
    try:
        final_check = _validate(
            request,
            issuer_secret,
            kill_switch_active,
            intent_store,
            risk_gate,
            final_now,
            trusted_clock,
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return _receipt(request, CapabilityResult.UNKNOWN, CapabilityDenial.RISK_EVIDENCE_INVALID)
    if final_check is not None:
        return final_check

    try:
        consumed = intent_store.consume_once(request.durable_intent, request.lease, request)
    except Exception:
        return _receipt(request, CapabilityResult.UNKNOWN, CapabilityDenial.INTENT_CONSUME_UNKNOWN)
    if consumed is not True:
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.REPLAYED)

    # Final typed-executor preflight: consumption is durable, so a race after
    # the guarded consume must produce UNKNOWN and reconciliation, never action.
    preflight_now = trusted_clock()
    if preflight_now is None:
        return _abort_consumed_intent(
            intent_store, request, CapabilityDenial.RISK_EVIDENCE_INVALID,
        )
    try:
        preflight_check = _validate(
            request,
            issuer_secret,
            kill_switch_active,
            intent_store,
            risk_gate,
            preflight_now,
            trusted_clock,
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        preflight_check = _generic(CapabilityResult.DENIED, CapabilityDenial.RISK_EVIDENCE_INVALID)
    if preflight_check is not None:
        return _abort_consumed_intent(
            intent_store, request, CapabilityDenial.RISK_EVIDENCE_INVALID,
        )

    # The authoritative SQL fence rechecks kill switch, grant state, lease,
    # exact request binding, durable risk evidence, and durable outbox immediately
    # before side effect. It returns the unique claim ID, not a caller boolean.
    try:
        execution_claim_id = intent_store.execution_fence(
            request.durable_intent, request.lease, request,
        )
    except Exception:
        execution_claim_id = None
    if type(execution_claim_id) is not uuid.UUID:
        return _abort_consumed_intent(
            intent_store, request, CapabilityDenial.EXECUTION_FENCE_FAILED,
        )

    # The reviewed executor contract is synchronous and cancellation-safe. Its
    # own transport/UI deadline must complete before returning; detached work is
    # forbidden because it could perform a late side effect after UNKNOWN.
    execution = _run_executor(executor, request, execution_claim_id)
    completion_now = trusted_clock()
    if completion_now is None or not _valid_execution(execution, request, completion_now):
        outcome = _receipt(
            request, CapabilityResult.UNKNOWN,
            CapabilityDenial.EXECUTOR_RESPONSE_INVALID,
            execution_claim_id=execution_claim_id,
        )
    else:
        assert type(execution) is OperationalOutcome
        if execution.result is CapabilityResult.SUCCESS:
            observation = _observation_from_execution(execution, request)
            outcome = _receipt(
                request, execution.result, observation=observation,
                execution_claim_id=execution_claim_id,
            )
        else:
            # After consumption, FAILURE, UNKNOWN, and UNAVAILABLE are all
            # reconciliation states. None proves that no external side effect
            # occurred, so the durable terminal result is always UNKNOWN.
            outcome = _receipt(
                request, CapabilityResult.UNKNOWN,
                CapabilityDenial.EXECUTOR_RESPONSE_INVALID,
                execution_claim_id=execution_claim_id,
            )
    try:
        recorded = intent_store.append_receipt(
            request.durable_intent, execution_claim_id, outcome,
        )
    except Exception:
        recorded = False
    if recorded is not True:
        # A success without a durable receipt is final unknown, never success.
        return _receipt(
            request, CapabilityResult.UNKNOWN,
            CapabilityDenial.RECEIPT_PERSISTENCE_FAILED,
            execution_claim_id=execution_claim_id,
        )
    return outcome


def _abort_consumed_intent(
    intent_store: DurableIntentStore,
    request: CapabilityRequest,
    denial: CapabilityDenial,
) -> ExecutionReceipt:
    """Atomically terminalize a pending consumed intent before returning UNKNOWN."""
    try:
        claim_id = intent_store.abort_pending(request.durable_intent, request, denial)
    except Exception:
        claim_id = None
    if type(claim_id) is not uuid.UUID:
        return _receipt(
            request, CapabilityResult.UNKNOWN,
            CapabilityDenial.RECEIPT_PERSISTENCE_FAILED,
        )
    return _receipt(
        request, CapabilityResult.UNKNOWN, denial,
        execution_claim_id=claim_id,
    )


def _run_executor(
    executor: TypedOperationalExecutor,
    request: CapabilityRequest,
    execution_claim_id: uuid.UUID,
) -> OperationalOutcome | None:
    """Invoke only a bounded, cancellation-safe adapter.

    ``OperationalExecutorError`` is the adapter's documented failure channel:
    the external result is unknown and must be reconciled before retrying. All
    other exceptions are programming or infrastructure failures and propagate
    to the service-level incident handler instead of being silently converted.
    """
    try:
        return executor.execute(
            request.operation,
            request.scope,
            request.durable_intent.replay_key,
            execution_claim_id,
        )
    except OperationalExecutorError:
        return None


def _validate(
    request: Any,
    secret: bytes | None,
    kill_switch: Any,
    intent_store: DurableIntentStore,
    risk_gate: RiskGate | None,
    now: Any,
    clock: Callable[[], datetime | None],
) -> ExecutionReceipt | None:
    now_utc = _utc(now)
    if type(request) is not CapabilityRequest or type(kill_switch) is not bool or now_utc is None:
        return _generic(CapabilityResult.DENIED, CapabilityDenial.INVALID_REQUEST)
    if not _request_shape_valid(request) or not _grant_shape_valid(request.grant) or not _lease_shape_valid(request.lease) or not _intent_shape_valid(request.durable_intent):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.INVALID_REQUEST)
    if kill_switch:
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.KILL_SWITCH_ACTIVE)
    if not _valid_scope(request.operation, request.scope):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.INVALID_SCOPE)
    if not _valid_owner(request.owner_id) or request.owner_id != request.grant.owner_id or request.owner_id != request.lease.owner_id or request.owner_id != request.durable_intent.owner_id:
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.OWNER_ATTESTATION_MISMATCH)
    if not _bound(request):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.SCOPE_MISMATCH)
    if not _authority_matches(request):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.AUTHORITY_NOT_GRANTED)
    if not _grant_valid(request.grant, secret, now_utc):
        expires = _utc(request.grant.expires_at)
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.INVALID_GRANT if expires is not None and expires > now_utc else CapabilityDenial.EXPIRED_GRANT)
    if request.lease.grant_id != request.grant.grant_id or request.lease.active is not True:
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.INVALID_LEASE)
    lease_expires = _utc(request.lease.expires_at)
    grant_expires = _utc(request.grant.expires_at)
    if lease_expires is None or lease_expires <= now_utc:
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.EXPIRED_LEASE)
    if grant_expires is None or lease_expires > grant_expires or lease_expires - now_utc > timedelta(seconds=300):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.INVALID_LEASE)
    if risk_gate is None:
        return _receipt(request, CapabilityResult.UNAVAILABLE, CapabilityDenial.MARKET_OR_RISK_GATE)
    try:
        risk_verified = risk_gate.verify(request)
    except Exception:
        return _receipt(request, CapabilityResult.UNKNOWN, CapabilityDenial.RISK_EVIDENCE_INVALID)
    risk_now = clock()
    if risk_now is None or type(risk_verified) is not RiskAttestation or not _risk_evidence_matches(request, risk_verified, risk_now):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.RISK_EVIDENCE_INVALID)
    if not _risk_ok(request.operation, risk_verified):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.MARKET_OR_RISK_GATE)
    try:
        preconditions_verified = intent_store.verify_preconditions(request)
    except Exception:
        return _receipt(request, CapabilityResult.UNKNOWN, CapabilityDenial.PRECONDITION_EVIDENCE_INVALID)
    precondition_now = clock()
    if precondition_now is None or not _precondition_evidence_matches(request, preconditions_verified, precondition_now):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.PREREQUISITE_INCOMPLETE)
    if not _quantity_ok(request):
        return _receipt(request, CapabilityResult.DENIED, CapabilityDenial.QUANTITY_INCREASE)
    return None


def _request_shape_valid(request: CapabilityRequest) -> bool:
    return (
        type(request.operation) is CapabilityOperation
        and type(request.authority_action) is AuthorityAction
        and type(request.authority_decision) is AuthorityDecision
        and type(request.authority_request) is ResponderActionRequest
        and _canonical_incident_id(request.incident_id) is not None
        and all(type(value) is str and value for value in (request.proposal_idempotency_key, request.step_idempotency_key, request.owner_id))
        and type(request.scope) is OperationScope
        and type(request.grant) is CapabilityGrant
        and type(request.lease) is CapabilityLease
        and type(request.durable_intent) is DurableOperationIntent
        and type(request.risk) is RiskAttestation
        and type(request.completed_step_idempotency_keys) is tuple
        and all(type(key) is str and key for key in request.completed_step_idempotency_keys)
        and (request.prior_position_quantity is None or (type(request.prior_position_quantity) is int and 0 <= request.prior_position_quantity <= _MAX_PG_INT))
        and (request.prior_position_side is None or request.prior_position_side in {"long", "short"})
    )


def _grant_shape_valid(grant: CapabilityGrant) -> bool:
    return (
        type(grant.grant_id) is uuid.UUID
        and _canonical_incident_id(grant.incident_id) is not None
        and all(type(value) is str and 1 <= len(value) <= 512 and "|" not in value for value in (grant.proposal_idempotency_key, grant.step_idempotency_key))
        and type(grant.operation) is CapabilityOperation
        and type(grant.scope_digest) is str and _HEX_DIGEST.fullmatch(grant.scope_digest) is not None
        and _valid_owner(grant.owner_id)
        and _valid_owner(grant.issuer_id)
        and type(grant.issued_at) is datetime and type(grant.expires_at) is datetime
        and type(grant.signature) is bytes
        and (grant.source_intent_id is None or (type(grant.source_intent_id) is str and 1 <= len(grant.source_intent_id) <= 512 and "|" not in grant.source_intent_id))
        and type(grant.authority_decision_idempotency_key) is str
        and 1 <= len(grant.authority_decision_idempotency_key) <= 512
        and "|" not in grant.authority_decision_idempotency_key
    )


def _lease_shape_valid(lease: CapabilityLease) -> bool:
    return (
        type(lease.lease_id) is uuid.UUID and type(lease.grant_id) is uuid.UUID
        and _canonical_incident_id(lease.incident_id) is not None
        and _valid_owner(lease.owner_id) and type(lease.expires_at) is datetime
        and type(lease.active) is bool
    )


def _intent_shape_valid(intent: DurableOperationIntent) -> bool:
    return (
        type(intent.intent_id) is uuid.UUID and type(intent.grant_id) is uuid.UUID and type(intent.lease_id) is uuid.UUID
        and _canonical_incident_id(intent.incident_id) is not None
        and all(type(value) is str and 1 <= len(value) <= 512 and "|" not in value for value in (intent.proposal_idempotency_key, intent.step_idempotency_key))
        and type(intent.operation) is CapabilityOperation and type(intent.scope_digest) is str
        and _HEX_DIGEST.fullmatch(intent.scope_digest) is not None
        and type(intent.replay_key) is str and 16 <= len(intent.replay_key) <= 256 and _valid_owner(intent.owner_id)
        and (intent.source_intent_id is None or (type(intent.source_intent_id) is str and 1 <= len(intent.source_intent_id) <= 512 and "|" not in intent.source_intent_id))
    )


def _authority_matches(request: CapabilityRequest) -> bool:
    decision, authority = request.authority_decision, request.authority_request
    if not _authority_shape_valid(authority, decision):
        return False
    if (authority.action is not request.authority_action
            or request.authority_action is not _ACTION_BY_OPERATION.get(request.operation)
            or authority.proposal_idempotency_key != request.proposal_idempotency_key
            or authority.step_idempotency_key != request.step_idempotency_key
            or authority.completed_step_idempotency_keys != request.completed_step_idempotency_keys):
        return False
    try:
        canonical = evaluate_responder_authority(authority)
    except Exception:
        # Authority evidence is caller supplied; malformed/fake exact instances deny.
        return False
    return (
        type(canonical) is AuthorityDecision
        and canonical == decision
        and decision.would_authorize is True
        and decision.denial_reason is None
        and type(decision.decision_idempotency_key) is str
        and bool(decision.decision_idempotency_key)
    )


def _authority_shape_valid(authority: ResponderActionRequest, decision: AuthorityDecision) -> bool:
    completed = authority.completed_step_idempotency_keys
    return (
        type(authority.proposal_idempotency_key) is str and bool(authority.proposal_idempotency_key)
        and type(authority.step_idempotency_key) is str and bool(authority.step_idempotency_key)
        and type(authority.action) is AuthorityAction
        and type(completed) is tuple and all(type(key) is str and key for key in completed)
        and type(authority.position_is_open) is bool
        and type(decision.contract_version) is str and type(decision.decision_idempotency_key) is str
        and type(decision.would_authorize) is bool
        and (decision.denial_reason is None or type(decision.denial_reason) is DenialReason)
        and (decision.remediation_class is None or type(decision.remediation_class) is RemediationClass)
        and (decision.step_kind is None or type(decision.step_kind) is StepKind)
        and (decision.affected_scope is None or (
            type(decision.affected_scope) is tuple
            and all(type(pair) is tuple and len(pair) == 2 and all(type(value) is str for value in pair)
                    for pair in decision.affected_scope)
        ))
    )


def _proposal_incident_id(request: CapabilityRequest) -> str | None:
    """Extract the incident identity from the already-canonical proposal key."""
    proposal = request.authority_request.proposal
    if type(proposal) is not RemediationProposal:
        return None
    try:
        suffix = (
            f":{CONTRACT_VERSION}:{proposal.remediation_class.value}:"
            f"{proposal.affected_scope.digest}:0:proposal"
        )
        key = proposal.idempotency_key
        if type(key) is not str or not key.endswith(suffix):
            return None
        identity = key[:-len(suffix)]
        return identity if _canonical_incident_id(identity) is not None else None
    except (AttributeError, TypeError, ValueError, RecursionError):
        return None


def _bound(request: CapabilityRequest) -> bool:
    grant, lease, intent = request.grant, request.lease, request.durable_intent
    source_intent = request.authority_request.durable_intent
    source_id = source_intent.durable_intent_id if type(source_intent) is RecordedDurableIntent else None
    source_binding_valid = (
        source_id is not None
        if request.operation in {
            CapabilityOperation.BROKER_PLACE_ORDER,
            CapabilityOperation.BROKER_CLOSE_ORDER,
            CapabilityOperation.BROKER_FLATTEN,
        }
        else source_id is None
    )
    return (
        type(grant.grant_id) is uuid.UUID and type(lease.lease_id) is uuid.UUID and type(intent.intent_id) is uuid.UUID
        and type(intent.grant_id) is uuid.UUID and type(intent.lease_id) is uuid.UUID
        and request.incident_id == _proposal_incident_id(request)
        and grant.incident_id == request.incident_id == intent.incident_id == lease.incident_id
        and grant.proposal_idempotency_key == request.proposal_idempotency_key == intent.proposal_idempotency_key
        and grant.step_idempotency_key == request.step_idempotency_key == intent.step_idempotency_key
        and grant.operation is request.operation is intent.operation
        and grant.scope_digest == intent.scope_digest == scope_digest(request.scope)
        and lease.grant_id == grant.grant_id == intent.grant_id
        and lease.lease_id == intent.lease_id
        and grant.source_intent_id == intent.source_intent_id == source_id
        and grant.authority_decision_idempotency_key == request.authority_decision.decision_idempotency_key
        and source_binding_valid
        and type(intent.replay_key) is str and 16 <= len(intent.replay_key) <= 256
        and _HEX_DIGEST.fullmatch(grant.scope_digest) is not None
        and _scope_matches_authority(request)
        and _source_intent_scope_matches(request)
    )


def _source_intent_scope_matches(request: CapabilityRequest) -> bool:
    """Bind broker routing to the durable source record, never a caller guess."""
    broker_operations = {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_CLOSE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }
    if request.operation not in broker_operations:
        return True
    source = request.authority_request.durable_intent
    if type(source) is not RecordedDurableIntent:
        return False
    if any(
        type(value) is not str or not value
        for value in (
            source.account_id,
            source.instrument,
            source.order_id,
            source.side,
            source.canonical_contract,
            source.source_account,
            source.requested_action,
        )
    ):
        return False
    expected_action = {
        CapabilityOperation.BROKER_PLACE_ORDER: "broker_place_order",
        CapabilityOperation.BROKER_CLOSE_ORDER: "broker_close_order",
        CapabilityOperation.BROKER_FLATTEN: "broker_flatten",
    }[request.operation]
    if (
        type(source.intended_quantity) is not int
        or not 1 <= source.intended_quantity <= _MAX_PG_INT
        or source.account_id != request.scope.account_id
        or source.source_account != request.scope.account_id
        or source.instrument != request.scope.instrument
        or source.canonical_contract != request.scope.instrument
        or source.side != request.prior_position_side
        or source.requested_action != expected_action
        or source.order_id != request.authority_request.affected_scope.get("order_id")
        or request.scope.host is not None
        or request.scope.provider is not None
    ):
        return False
    if request.operation is CapabilityOperation.BROKER_CLOSE_ORDER:
        return request.scope.order_id == source.order_id
    return request.scope.order_id is None


def _scope_matches_authority(request: CapabilityRequest) -> bool:
    """Require every proposal target attribute represented by the action scope to agree."""
    authority_scope = request.authority_request.affected_scope
    if not isinstance(authority_scope, Mapping):
        return False
    expected = {
        "host": authority_scope.get("host"),
        "account_id": authority_scope.get("account_id"),
        "instrument": authority_scope.get("instrument", authority_scope.get("contract")),
        "order_id": authority_scope.get("order_id"),
        "copier_id": authority_scope.get("copier_id"),
        "feed": authority_scope.get("feed"),
    }
    if request.operation in {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }:
        # A replacement or flatten action is bound to the source durable intent,
        # not to the historical order identifier that it is replacing.
        expected["order_id"] = None
    if request.operation in {CapabilityOperation.PROVIDER_STOP, CapabilityOperation.PROVIDER_START}:
        expected["provider"] = "ninjatrader"
    return all(value is None or getattr(request.scope, field) == value for field, value in expected.items())


def _grant_valid(grant: CapabilityGrant, secret: bytes | None, now: datetime) -> bool:
    issued, expires = _utc(grant.issued_at), _utc(grant.expires_at)
    if (type(secret) is not bytes or len(secret) < 32 or issued is None or expires is None
            or not issued <= now or not issued < expires or expires <= now
            or expires > now + timedelta(seconds=900) or expires - issued > timedelta(seconds=900)):
        return False
    if (type(grant.grant_id) is not uuid.UUID or not _valid_owner(grant.owner_id)
            or type(grant.operation) is not CapabilityOperation or _HEX_DIGEST.fullmatch(grant.scope_digest) is None
            or type(grant.signature) is not bytes or len(grant.signature) != 32
            or type(grant.authority_decision_idempotency_key) is not str
            or not grant.authority_decision_idempotency_key
            or "|" in grant.authority_decision_idempotency_key):
        return False
    try:
        return hmac.compare_digest(sign_grant(grant, secret), grant.signature)
    except (TypeError, ValueError):
        return False


def _fresh_observation(observed_at: Any, now: datetime) -> bool:
    timestamp = _utc(observed_at)
    return timestamp is not None and timestamp <= now and now - timestamp <= timedelta(seconds=60)


def _risk_evidence_matches(request: CapabilityRequest, risk: RiskAttestation, now: datetime) -> bool:
    """Require the injected gate to return fresh evidence for this exact request."""
    if type(risk) is not RiskAttestation or not _fresh_observation(risk.observed_at, now):
        return False
    if (
        type(risk.scope_digest) is not str
        or risk.scope_digest != scope_digest(request.scope)
        or type(risk.evidence_id) is not str
        or not risk.evidence_id
        or len(risk.evidence_id) > 256
        or "|" in risk.evidence_id
        or type(risk.working_order_count) is not int
        or not 0 <= risk.working_order_count <= _MAX_PG_INT
        or risk.working_orders_clear is not (risk.working_order_count == 0)
    ):
        return False
    broker_operations = {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_CLOSE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }
    if request.operation in broker_operations:
        source = request.authority_request.durable_intent
        return (
            type(source) is RecordedDurableIntent
            and risk.source_intent_id == request.durable_intent.source_intent_id == source.durable_intent_id
            and risk.position_quantity == request.prior_position_quantity
            and risk.position_side == request.prior_position_side
        )
    return risk.position_quantity is None and risk.position_side is None and risk.source_intent_id is None


def _precondition_evidence_matches(
    request: CapabilityRequest,
    evidence: Any,
    now: datetime,
) -> bool:
    if type(evidence) is not PreconditionEvidence or not _fresh_observation(evidence.verified_at, now):
        return False
    if (
        evidence.proposal_idempotency_key != request.proposal_idempotency_key
        or evidence.step_idempotency_key != request.step_idempotency_key
        or evidence.completed_step_idempotency_keys != request.completed_step_idempotency_keys
        or type(evidence.evidence_id) is not str
        or not evidence.evidence_id
        or "|" in evidence.evidence_id
    ):
        return False
    broker_operations = {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_CLOSE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }
    source = request.authority_request.durable_intent
    if request.operation in broker_operations:
        return type(evidence.source_intent) is RecordedDurableIntent and evidence.source_intent == source
    return evidence.source_intent is None


def _risk_ok(operation: CapabilityOperation, risk: RiskAttestation) -> bool:
    if type(risk) is not RiskAttestation or not all(type(value) is bool for value in (
        risk.market_window_open, risk.firm_risk_approved, risk.copier_coverage_confirmed,
        risk.slippage_within_limit, risk.flatness_confirmed, risk.working_orders_clear,
    )):
        return False
    lifecycle_operations = {
        CapabilityOperation.PROVIDER_STOP,
        CapabilityOperation.PROVIDER_START,
        CapabilityOperation.PROVIDER_RECONNECT,
        CapabilityOperation.NINJATRADER_CLOSE,
        CapabilityOperation.NINJATRADER_LAUNCH,
        CapabilityOperation.NINJATRADER_TERMINATE,
    }
    lifecycle_safe = not (operation in lifecycle_operations) or (
        risk.flatness_confirmed and risk.working_orders_clear
    )
    broker_operations = {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_CLOSE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }
    broker_orders_safe = operation not in broker_operations or risk.working_orders_clear
    return risk.firm_risk_approved and risk.copier_coverage_confirmed and risk.slippage_within_limit and lifecycle_safe and broker_orders_safe and (
        risk.market_window_open or operation in {CapabilityOperation.BROKER_CLOSE_ORDER, CapabilityOperation.BROKER_FLATTEN}
    )


def _quantity_ok(request: CapabilityRequest) -> bool:
    quantity = request.scope.quantity
    if request.operation is CapabilityOperation.BROKER_PLACE_ORDER:
        return (
            type(quantity) is int
            and quantity > 0
            and type(request.prior_position_quantity) is int
            and request.prior_position_quantity >= quantity
            and request.authority_request.requested_quantity == quantity
            and request.scope.side in {"buy", "sell"}
            and request.prior_position_side in {"long", "short"}
            and (
                (request.prior_position_side == "long" and request.scope.side == "sell")
                or (request.prior_position_side == "short" and request.scope.side == "buy")
            )
        )
    if request.operation is CapabilityOperation.BROKER_CLOSE_ORDER:
        return (
            type(quantity) is int
            and quantity > 0
            and type(request.prior_position_quantity) is int
            and request.prior_position_quantity == quantity
            and request.authority_request.requested_quantity == quantity
        )
    if request.operation is CapabilityOperation.BROKER_FLATTEN:
        return (
            type(quantity) is int
            and quantity > 0
            and type(request.prior_position_quantity) is int
            and request.prior_position_quantity == quantity
            and request.authority_request.requested_quantity == quantity
        )
    return quantity is None and request.prior_position_quantity is None and request.prior_position_side is None


def _valid_scope(operation: CapabilityOperation, scope: Any) -> bool:
    if type(operation) is not CapabilityOperation or type(scope) is not OperationScope:
        return False
    forbidden_delimiters = ("*", ";", "=", "\n", "\r", "\\", "`", "$", "&", "|", "<", ">")
    strings = (scope.host, scope.account_id, scope.instrument, scope.order_id, scope.copier_id, scope.feed, scope.side, scope.provider)
    if any(
        value is not None
        and (
            type(value) is not str
            or not value
            or value != value.strip()
            or len(value) > 256
            or any(delimiter in value for delimiter in forbidden_delimiters)
        )
        for value in strings
    ):
        return False
    if scope.quantity is not None and (
        type(scope.quantity) is not int
        or not 1 <= scope.quantity <= _MAX_PG_INT
    ):
        return False
    broker_operations = {
        CapabilityOperation.BROKER_PLACE_ORDER,
        CapabilityOperation.BROKER_CLOSE_ORDER,
        CapabilityOperation.BROKER_FLATTEN,
    }
    provider_operations = {
        CapabilityOperation.PROVIDER_STOP,
        CapabilityOperation.PROVIDER_START,
    }
    lifecycle_operations = provider_operations | {
        CapabilityOperation.NINJATRADER_CLOSE,
        CapabilityOperation.NINJATRADER_LAUNCH,
        CapabilityOperation.NINJATRADER_TERMINATE,
    }
    scoped_feed_operations = {
        CapabilityOperation.PROVIDER_RECONNECT,
        CapabilityOperation.COPIER_CONTAIN,
        CapabilityOperation.COPIER_RESUME,
    }
    if operation in broker_operations:
        return (
            scope.host is None
            and scope.provider is None
            and scope.account_id is not None
            and scope.instrument is not None
            and scope.feed is None
            and scope.copier_id is None
            and scope.quantity is not None
            and (
                (operation is CapabilityOperation.BROKER_PLACE_ORDER and scope.side in {"buy", "sell"})
                or (operation is not CapabilityOperation.BROKER_PLACE_ORDER and scope.side is None)
            )
            and (operation is not CapabilityOperation.BROKER_CLOSE_ORDER or scope.order_id is not None)
            and (operation is CapabilityOperation.BROKER_CLOSE_ORDER or scope.order_id is None)
        )
    if operation in lifecycle_operations:
        return (
            scope.host is not None
            and scope.account_id is None
            and scope.instrument is None
            and scope.order_id is None
            and scope.copier_id is None
            and scope.feed is None
            and scope.quantity is None
            and scope.side is None
            and (
                (operation in provider_operations and scope.provider == "ninjatrader")
                or (operation not in provider_operations and scope.provider is None)
            )
        )
    if operation in scoped_feed_operations:
        return (
            scope.host is None
            and scope.instrument is not None
            and scope.feed is not None
            and scope.account_id is None
            and scope.order_id is None
            and scope.copier_id is None
            and scope.quantity is None
            and scope.side is None
            # Provider routing is inferred from the canonical feed. It is not
            # an agent-selectable target for reconnect or copier containment.
            and scope.provider is None
        )
    if operation is CapabilityOperation.COPIER_REPAIR:
        return (
            scope.host is None
            and scope.copier_id is not None
            and scope.account_id is None
            and scope.instrument is None
            and scope.order_id is None
            and scope.feed is None
            and scope.quantity is None
            and scope.side is None
            and scope.provider is None
        )
    return False


def _valid_execution(execution: Any, request: CapabilityRequest, now: datetime) -> bool:
    if not (
        type(execution) is OperationalOutcome
        and type(execution.result) is CapabilityResult
        and execution.result in {CapabilityResult.SUCCESS, CapabilityResult.FAILURE, CapabilityResult.UNKNOWN, CapabilityResult.UNAVAILABLE}
        and execution.operation is request.operation
        and type(execution.reconciled_scope_digest) is str
        and execution.reconciled_scope_digest == scope_digest(request.scope)
        and type(execution.flat_after_action) is bool
    ):
        return False
    # A bare FAILURE is not safe evidence that no external side effect landed.
    # It is therefore invalid at this boundary and converted to UNKNOWN by the
    # caller. UNKNOWN/UNAVAILABLE carry no claim that a side effect completed.
    if execution.result is CapabilityResult.FAILURE:
        return False
    if execution.result is not CapabilityResult.SUCCESS:
        return True
    if not (
        type(execution.observed_scope) is OperationScope
        and execution.observed_scope == request.scope
        and type(execution.observation_id) is str
        and _OBSERVATION_TOKEN.fullmatch(execution.observation_id) is not None
        and _fresh_observation(execution.observed_at, now)
        and type(execution.postcondition) is str
        and _OBSERVATION_TOKEN.fullmatch(execution.postcondition) is not None
        and execution.postcondition == _EXPECTED_POSTCONDITION.get(request.operation)
        and (
            request.operation not in {CapabilityOperation.BROKER_CLOSE_ORDER, CapabilityOperation.BROKER_FLATTEN}
            or execution.flat_after_action is True
        )
    ):
        return False
    return True


def _observation_from_execution(
    execution: OperationalOutcome,
    request: CapabilityRequest,
) -> ObservationEvidence:
    """Build the immutable receipt evidence only after execution validation."""
    assert type(execution) is OperationalOutcome
    assert type(execution.observed_scope) is OperationScope
    assert type(execution.observed_at) is datetime
    return ObservationEvidence(
        scope_digest=execution.reconciled_scope_digest,
        observed_scope=execution.observed_scope,
        observation_id=execution.observation_id,
        observed_at=execution.observed_at,
        flat_after_action=execution.flat_after_action,
        postcondition=execution.postcondition,
    )


def _valid_owner(value: Any) -> bool:
    return type(value) is str and _OWNER.fullmatch(value) is not None


def _utc(value: Any) -> datetime | None:
    if type(value) is not datetime or value.tzinfo is None:
        return None
    try:
        if value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    except Exception:
        return None


def _receipt_id(
    incident_id: str | None,
    replay_key: str | None,
    result: CapabilityResult,
    detail_code: str,
    observation_id: str | None = None,
) -> str:
    """Derive the cross-layer receipt identity from the canonical vector."""
    vector_parts = [
        _CAPABILITY_NAMESPACE,
        incident_id or "",
        replay_key or "",
        result.value,
        detail_code,
    ]
    if observation_id is not None:
        vector_parts.append(observation_id)
    return f"{_CAPABILITY_NAMESPACE}:{hashlib.sha256('|'.join(vector_parts).encode()).hexdigest()}"


def _receipt(
    request: Any,
    result: CapabilityResult,
    denial: CapabilityDenial | None = None,
    *,
    observation: ObservationEvidence | None = None,
    execution_claim_id: uuid.UUID | None = None,
) -> ExecutionReceipt:
    operation = request.operation if type(request) is CapabilityRequest and type(request.operation) is CapabilityOperation else None
    incident_id = request.incident_id if type(request) is CapabilityRequest and type(request.incident_id) is str else None
    intent = request.durable_intent if type(request) is CapabilityRequest else None
    key = intent.replay_key if type(intent) is DurableOperationIntent and type(intent.replay_key) is str else None
    detail_code = denial.value if denial is not None else ""
    if result is CapabilityResult.UNKNOWN and detail_code:
        # SQL accepts only an explicit reconciliation reason after consume.
        detail_code = f"reconciliation_{detail_code}"
    # Unknown receipts retain the established deterministic vector. Successful
    # receipts bind their exact observation ID so evidence cannot be swapped
    # under an already-derived receipt identity.
    observation_id = (
        observation.observation_id
        if result is CapabilityResult.SUCCESS and observation is not None
        else None
    )
    return ExecutionReceipt(
        _receipt_id(incident_id, key, result, detail_code, observation_id),
        result,
        operation,
        incident_id,
        key,
        execution_claim_id,
        denial,
        detail_code or None,
        observation,
    )


def _generic(result: CapabilityResult, denial: CapabilityDenial) -> ExecutionReceipt:
    return ExecutionReceipt(
        f"{_CAPABILITY_NAMESPACE}:invalid", result, None, None, None,
        denial=denial,
    )


_ACTION_BY_OPERATION = {
    CapabilityOperation.PROVIDER_STOP: AuthorityAction.PROVIDER_STOP,
    CapabilityOperation.PROVIDER_START: AuthorityAction.PROVIDER_START,
    CapabilityOperation.PROVIDER_RECONNECT: AuthorityAction.PROVIDER_RECONNECT,
    CapabilityOperation.NINJATRADER_CLOSE: AuthorityAction.NINJATRADER_CLOSE,
    CapabilityOperation.NINJATRADER_LAUNCH: AuthorityAction.NINJATRADER_LAUNCH,
    CapabilityOperation.NINJATRADER_TERMINATE: AuthorityAction.NINJATRADER_TERMINATE,
    CapabilityOperation.BROKER_PLACE_ORDER: AuthorityAction.BROKER_PLACE_ORDER,
    CapabilityOperation.BROKER_CLOSE_ORDER: AuthorityAction.BROKER_CLOSE_ORDER,
    CapabilityOperation.BROKER_FLATTEN: AuthorityAction.BROKER_FLATTEN,
    CapabilityOperation.COPIER_CONTAIN: AuthorityAction.COPIER_CONTAIN,
    CapabilityOperation.COPIER_RESUME: AuthorityAction.COPIER_RESUME,
    CapabilityOperation.COPIER_REPAIR: AuthorityAction.COPIER_REPAIR,
}
