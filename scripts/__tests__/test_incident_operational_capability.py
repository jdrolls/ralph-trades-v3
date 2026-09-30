from __future__ import annotations

import ast
import hashlib
import sys
import uuid

import pytest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_operational_capability as capability  # noqa: E402
from incident_operational_capability import (  # noqa: E402
    CapabilityDenial, CapabilityGrant, CapabilityLease, CapabilityOperation, CapabilityRequest,
    CapabilityResult, DurableOperationIntent, ExecutionReceipt, OperationalExecutorError, OperationalOutcome,
    OperationScope, PreconditionEvidence, RiskAttestation, execute_typed_capability, scope_digest, sign_grant,
)
from incident_remediation import RemediationRequest, StepKind, dispatch_remediation  # noqa: E402
from incident_responder import handoff_authorized_capability  # noqa: E402
from incident_responder_authority import (  # noqa: E402
    AuthorityAction,
    RecordedDurableIntent,
    ResponderActionRequest,
    evaluate_responder_authority,
)

MODULE = SCRIPTS / "incident_operational_capability.py"
NOW = datetime(2026, 9, 4, tzinfo=timezone.utc)
SECRET = b"x" * 32


class RiskGate:
    def verify(self, request):
        return request.risk


class Store:
    def __init__(self, consumed=True, receipt_raises=False, preconditions=True):
        self.consumed, self.receipt_raises, self.preconditions = consumed, receipt_raises, preconditions
        self.intents = []
        self.consume_calls = []
        self.fence_calls = []
        self.abort_calls = []
        self.pending = []
        self.receipts = []
        self.claim_id = uuid.UUID("00000000-0000-0000-0000-0000000000aa")

    def verify_preconditions(self, request):
        if not self.preconditions:
            return None
        source = request.authority_request.durable_intent if request.operation in {
            CapabilityOperation.BROKER_PLACE_ORDER,
            CapabilityOperation.BROKER_CLOSE_ORDER,
            CapabilityOperation.BROKER_FLATTEN,
        } else None
        return PreconditionEvidence(
            request.proposal_idempotency_key,
            request.step_idempotency_key,
            request.completed_step_idempotency_keys,
            "precondition-evidence-0001",
            request.risk.observed_at,
            source,
        )

    def consume_once(self, intent, lease, request):
        self.consume_calls.append((intent, lease, request))
        if self.consumed is True:
            self.intents.append((intent, lease))
            self.pending.append((intent, request))
        return self.consumed

    def execution_fence(self, intent, lease, request):
        self.fence_calls.append((intent, lease, request))
        return self.claim_id

    def abort_pending(self, intent, request, detail):
        self.abort_calls.append((intent, request, detail))
        if not self.pending:
            return None
        receipt = capability._receipt(
            request, CapabilityResult.UNKNOWN, detail,
            execution_claim_id=self.claim_id,
        )
        self.receipts.append((intent, self.claim_id, receipt))
        self.pending.clear()
        return self.claim_id

    def append_receipt(self, intent, claim_id, receipt):
        if self.receipt_raises:
            raise RuntimeError("audit down")
        if claim_id != self.claim_id or receipt.execution_claim_id != claim_id:
            return False
        self.receipts.append((intent, claim_id, receipt))
        return True


class Executor:
    def __init__(self, result=CapabilityResult.SUCCESS):
        self.result, self.calls = result, []

    def execute(self, operation, scope, replay_key, execution_claim_id):
        self.calls.append((operation, scope, replay_key, execution_claim_id))
        if self.result is not CapabilityResult.SUCCESS:
            return OperationalOutcome(self.result, operation, scope_digest(scope))
        return OperationalOutcome(
            self.result,
            operation,
            scope_digest(scope),
            flat_after_action=True,
            observed_scope=scope,
            observation_id="observation-0001",
            observed_at=NOW - timedelta(seconds=1),
            postcondition=capability._EXPECTED_POSTCONDITION[operation],
        )


def request_for(*, risk=None, at=NOW):
    incident = str(uuid.uuid4())
    proposal = dispatch_remediation(RemediationRequest(
        incident, "ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"},
    )).proposal
    assert proposal is not None
    step = next(step for step in proposal.steps if step.kind is StepKind.VISIBLE_CLOSE)
    authority = ResponderActionRequest(
        proposal, step, proposal.affected_scope.as_affected_scope(), proposal.idempotency_key,
        step.idempotency_key, AuthorityAction.NINJATRADER_CLOSE,
    )
    decision = evaluate_responder_authority(authority)
    assert decision.would_authorize
    scope = OperationScope(host="nt-01")
    intent = DurableOperationIntent(uuid.uuid4(), grant_id := uuid.uuid4(), lease_id := uuid.uuid4(), incident,
        proposal.idempotency_key, step.idempotency_key, CapabilityOperation.NINJATRADER_CLOSE,
        scope_digest(scope), "replay-key-0000001", "agent-1")
    risk_value = risk or RiskAttestation(
        True, True, True, True, True, True,
        scope_digest(scope), "risk-evidence-0001", at - timedelta(seconds=1),
        None, None, 0, None,
    )
    if type(risk_value) is RiskAttestation and not risk_value.scope_digest:
        risk_value = replace(
            risk_value,
            scope_digest=scope_digest(scope),
            evidence_id="risk-evidence-0001",
            observed_at=at - timedelta(seconds=1),
            working_order_count=0 if risk_value.working_orders_clear else 1,
        )
    unsigned = CapabilityGrant(grant_id, incident, proposal.idempotency_key, step.idempotency_key,
        CapabilityOperation.NINJATRADER_CLOSE, scope_digest(scope), "agent-1", at - timedelta(seconds=1),
        at + timedelta(seconds=30), "test-issuer", b"", None, decision.decision_idempotency_key)
    grant = replace(unsigned, signature=sign_grant(unsigned, SECRET))
    lease = CapabilityLease(lease_id, grant.grant_id, incident, "agent-1", at + timedelta(seconds=10), True)
    return CapabilityRequest(CapabilityOperation.NINJATRADER_CLOSE, AuthorityAction.NINJATRADER_CLOSE,
        decision, authority, incident, proposal.idempotency_key, step.idempotency_key, "agent-1", scope,
        grant, lease, intent, risk_value, (), None)


def broker_request(*, operation, side=None, prior_quantity=2, prior_side=None, requested_quantity=1, at=NOW):
    incident = str(uuid.uuid4())
    proposal = dispatch_remediation(RemediationRequest(
        incident, "failed_order", "failed_order_close_recovery",
        {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"},
    )).proposal
    assert proposal is not None
    step = proposal.steps[1]
    source_intent = RecordedDurableIntent(
        "intent-44", 2, "SIM101", "ES 12-26", "order-44",
        prior_side if prior_side is not None else ("long" if side == "sell" else "short"),
        "ES 12-26", "SIM101", operation.value,
    )
    authority = ResponderActionRequest(
        proposal, step, proposal.affected_scope.as_affected_scope(), proposal.idempotency_key,
        step.idempotency_key, operation, requested_quantity, source_intent,
        (proposal.steps[0].idempotency_key,), False,
    )
    decision = evaluate_responder_authority(authority)
    assert decision.would_authorize
    scope = OperationScope(
        account_id="SIM101", instrument="ES 12-26", order_id=("order-44" if operation is AuthorityAction.BROKER_CLOSE_ORDER else None),
        quantity=requested_quantity, side=side,
    )
    grant_id, lease_id = uuid.uuid4(), uuid.uuid4()
    unsigned = CapabilityGrant(
        grant_id, incident, proposal.idempotency_key, step.idempotency_key, CapabilityOperation(operation.value),
        scope_digest(scope), "agent-1", at - timedelta(seconds=1), at + timedelta(seconds=30),
        "test-issuer", b"", "intent-44", decision.decision_idempotency_key,
    )
    grant = replace(unsigned, signature=sign_grant(unsigned, SECRET))
    lease = CapabilityLease(lease_id, grant_id, incident, "agent-1", at + timedelta(seconds=10), True)
    intent = DurableOperationIntent(
        uuid.uuid4(), grant_id, lease_id, incident, proposal.idempotency_key, step.idempotency_key,
        CapabilityOperation(operation.value), scope_digest(scope), "replay-key-0000001", "agent-1", "intent-44",
    )
    return CapabilityRequest(
        CapabilityOperation(operation.value), operation, decision, authority, incident,
        proposal.idempotency_key, step.idempotency_key, "agent-1", scope, grant, lease, intent,
        RiskAttestation(
            True, True, True, True, True, True, scope_digest(scope), "risk-evidence-0001",
            at - timedelta(seconds=1), prior_quantity,
            prior_side if prior_side is not None else ("long" if side == "sell" else "short"),
            0, "intent-44",
        ), (proposal.steps[0].idempotency_key,), prior_quantity,
        prior_side if prior_side is not None else ("long" if side == "sell" else "short"),
    )


def test_exact_bound_typed_request_consumes_once_executes_and_appends_receipt():
    request = request_for()
    store, executor = Store(), Executor()
    result = execute_typed_capability(request, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store, executor=executor, now=NOW)
    assert result.result is CapabilityResult.SUCCESS
    assert len(store.intents) == len(store.receipts) == len(executor.calls) == 1
    assert store.consume_calls == [(request.durable_intent, request.lease, request)]
    assert store.fence_calls == [(request.durable_intent, request.lease, request)]
    assert store.pending == [(request.durable_intent, request)]
    operation, scope, replay_key, claim_id = executor.calls[0]
    assert operation is request.operation
    assert scope == request.scope
    assert replay_key == request.durable_intent.replay_key
    assert claim_id == store.claim_id
    assert result.execution_claim_id == store.claim_id


def test_authorized_handoff_wrapper_reuses_the_same_validated_boundary():
    store, executor = Store(), Executor()
    result = handoff_authorized_capability(
        request_for(),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=executor,
        now=NOW,
    )
    assert result.result is CapabilityResult.SUCCESS
    assert len(store.intents) == len(store.receipts) == len(executor.calls) == 1


def test_same_owner_cannot_append_a_receipt_with_another_worker_claim_id():
    request = request_for()
    store, executor = Store(), Executor()
    result = execute_typed_capability(
        request, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(), intent_store=store, executor=executor, now=NOW,
    )
    assert result.execution_claim_id == store.claim_id
    assert store.append_receipt(request.durable_intent, uuid.uuid4(), result) is False


def test_production_clock_accepts_observation_stamped_during_executor_completion():
    at = datetime.now(timezone.utc)
    request = request_for(at=at)

    class LiveClockExecutor:
        def execute(self, operation, scope, replay_key, execution_claim_id):
            observed_at = datetime.now(timezone.utc)
            return OperationalOutcome(
                CapabilityResult.SUCCESS,
                operation,
                scope_digest(scope),
                flat_after_action=True,
                observed_scope=scope,
                observation_id="completion-observation",
                observed_at=observed_at,
                postcondition=capability._EXPECTED_POSTCONDITION[operation],
            )

    result = execute_typed_capability(
        request,
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(),
        executor=LiveClockExecutor(),
    )
    assert result.result is CapabilityResult.SUCCESS
    assert result.observation is not None


def test_success_receipt_contains_exact_structured_observation_evidence():
    store, executor = Store(), Executor()
    request = request_for()
    result = execute_typed_capability(
        request,
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=executor,
        now=NOW,
    )
    assert result.result is CapabilityResult.SUCCESS
    assert result.observation is not None
    assert result.observation.observed_scope == request.scope
    assert result.observation.scope_digest == scope_digest(request.scope)
    assert result.observation.observation_id == "observation-0001"
    assert result.observation.postcondition == "ninjatrader_closed"
    expected_receipt_vector = (
        f"ralph:production-capability:v1|{request.incident_id}|"
        f"{request.durable_intent.replay_key}|success||observation-0001"
    )
    assert result.receipt_id == (
        "ralph:production-capability:v1:"
        + hashlib.sha256(expected_receipt_vector.encode()).hexdigest()
    )
    assert result.as_dict()["observation"]["observed_scope"] == {
        "host": "nt-01", "account_id": None, "instrument": None, "order_id": None,
        "copier_id": None, "quantity": None, "feed": None, "side": None,
        "provider": None,
    }
    assert store.receipts[0][2].observation == result.observation


def test_instantiated_unavailable_executor_does_not_consume_or_record_intent():
    store = Store()
    result = execute_typed_capability(
        request_for(),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=capability.UnavailableOperationalExecutor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.UNAVAILABLE
    assert store.intents == []
    assert store.receipts == []


def test_copier_repair_stays_unavailable_with_executor_and_observation_binding(monkeypatch):
    request = replace(request_for(), operation=CapabilityOperation.COPIER_REPAIR)
    # Isolate the unconditional dispatch gate from copier request construction;
    # route validation has its own exact-scope tests below.
    monkeypatch.setattr(capability, "_validate", lambda *_args, **_kwargs: None)
    store, executor = Store(), Executor()
    result = execute_typed_capability(
        request, issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(),
        intent_store=store, executor=executor, now=NOW,
        copier_observation_store=object(), copier_observation=object(),
    )
    assert result.result is CapabilityResult.UNAVAILABLE
    assert store.consume_calls == store.fence_calls == store.intents == []
    assert executor.calls == []


class FenceRejectingStore(Store):
    def execution_fence(self, intent, lease, request):
        self.fence_calls.append((intent, lease, request))
        return None


def test_authoritative_execution_fence_blocks_side_effect_after_consumption():
    store, executor = FenceRejectingStore(), Executor()
    result = execute_typed_capability(
        request_for(),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=executor,
        now=NOW,
    )
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.EXECUTION_FENCE_FAILED
    assert len(store.intents) == 1
    assert store.pending == []
    assert len(store.receipts) == 1
    assert store.receipts[0][2].execution_claim_id == store.claim_id
    assert executor.calls == []


def test_documented_executor_failure_is_unknown_without_detached_work():
    class FailedExecutor:
        def execute(self, operation, scope, replay_key, execution_claim_id):
            raise OperationalExecutorError("provider timeout was cancelled before return")

    store = Store()
    result = execute_typed_capability(
        request_for(),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=FailedExecutor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.EXECUTOR_RESPONSE_INVALID
    assert len(store.intents) == len(store.receipts) == 1


def test_malformed_executor_response_becomes_unknown_and_is_recorded():
    class MalformedExecutor:
        def execute(self, operation, scope, replay_key, execution_claim_id):
            return {"result": "success", "scope": scope}

    store = Store()
    result = execute_typed_capability(
        request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(), intent_store=store, executor=MalformedExecutor(), now=NOW,
    )
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.EXECUTOR_RESPONSE_INVALID
    assert len(store.intents) == len(store.receipts) == 1


def test_unexpected_executor_exception_propagates_after_intent_consumption():
    class BrokenExecutor:
        def execute(self, operation, scope, replay_key, execution_claim_id):
            raise RuntimeError("unexpected adapter bug")

    store = Store()
    with pytest.raises(RuntimeError, match="unexpected adapter bug"):
        execute_typed_capability(
            request_for(),
            issuer_secret=SECRET,
            kill_switch_active=False,
            risk_gate=RiskGate(),
            intent_store=store,
            executor=BrokenExecutor(),
            now=NOW,
        )
    assert len(store.intents) == 1
    assert len(store.pending) == 1
    assert store.receipts == []


def test_broker_placement_is_reduction_only_and_close_quantities_cannot_reverse():
    placement = broker_request(operation=AuthorityAction.BROKER_PLACE_ORDER, side="sell")
    store, executor = Store(), Executor()
    result = execute_typed_capability(
        placement, issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(),
        intent_store=store, executor=executor, now=NOW,
    )
    assert result.result is CapabilityResult.SUCCESS
    assert len(executor.calls) == 1

    same_side = broker_request(
        operation=AuthorityAction.BROKER_PLACE_ORDER,
        side="buy",
        prior_side="long",
    )
    result = execute_typed_capability(
        same_side, issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(), now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.QUANTITY_INCREASE

    close = broker_request(operation=AuthorityAction.BROKER_CLOSE_ORDER, requested_quantity=1)
    undersized_position = replace(
        close,
        prior_position_quantity=0,
        risk=replace(close.risk, position_quantity=0),
    )
    result = execute_typed_capability(
        undersized_position, issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(), now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.QUANTITY_INCREASE

    partial = broker_request(operation=AuthorityAction.BROKER_CLOSE_ORDER, requested_quantity=1, prior_quantity=2)
    result = execute_typed_capability(
        partial, issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(), now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.QUANTITY_INCREASE


def test_all_broker_operations_require_working_orders_clear():
    for operation, side in (
        (AuthorityAction.BROKER_PLACE_ORDER, "sell"),
        (AuthorityAction.BROKER_CLOSE_ORDER, None),
        (AuthorityAction.BROKER_FLATTEN, None),
    ):
        request = broker_request(operation=operation, side=side)
        blocked_risk = replace(request.risk, working_orders_clear=False, working_order_count=1)
        store, executor = Store(), Executor()
        result = execute_typed_capability(
            replace(request, risk=blocked_risk),
            issuer_secret=SECRET,
            kill_switch_active=False,
            risk_gate=RiskGate(),
            intent_store=store,
            executor=executor,
            now=NOW,
        )
        assert result.result is CapabilityResult.DENIED
        assert result.denial is CapabilityDenial.MARKET_OR_RISK_GATE
        assert store.intents == executor.calls == []


def test_scope_owner_grant_lease_risk_replay_and_authority_forgery_fail_before_executor():
    base = request_for()
    cases = (
        replace(base, scope=OperationScope(host="*")),
        replace(base, owner_id="other"),
        replace(base, grant=replace(base.grant, signature=b"bad")),
        replace(base, lease=replace(base.lease, expires_at=NOW)),
        replace(base, risk=RiskAttestation(False, True, True, True)),
        replace(base, authority_decision=replace(base.authority_decision, would_authorize=False)),
    )
    for item in cases:
        store, executor = Store(), Executor()
        result = execute_typed_capability(item, issuer_secret=SECRET, kill_switch_active=False,
            risk_gate=RiskGate(),
            intent_store=store, executor=executor, now=NOW)
        assert result.result is CapabilityResult.DENIED
        assert executor.calls == []
    replay = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(consumed=False), executor=Executor(), now=NOW)
    assert replay.denial is CapabilityDenial.REPLAYED


def test_successful_execution_is_checked_at_completion_time_not_entry_time():
    request = request_for()
    execution = OperationalOutcome(
        CapabilityResult.SUCCESS,
        request.operation,
        scope_digest(request.scope),
        flat_after_action=True,
        observed_scope=request.scope,
        observation_id="observation-0001",
        observed_at=NOW + timedelta(seconds=1),
        postcondition=capability._EXPECTED_POSTCONDITION[request.operation],
    )
    assert capability._valid_execution(execution, request, NOW) is False
    assert capability._valid_execution(execution, request, NOW + timedelta(seconds=1)) is True
    assert capability._valid_execution(
        replace(execution, postcondition="target_state_confirmed"), request, NOW + timedelta(seconds=1),
    ) is False


def test_successful_reduction_requires_an_observed_flat_postcondition():
    base = broker_request(operation=AuthorityAction.BROKER_FLATTEN)
    execution = OperationalOutcome(
        CapabilityResult.SUCCESS,
        base.operation,
        scope_digest(base.scope),
        flat_after_action=False,
        observed_scope=base.scope,
        observation_id="observation-0001",
        observed_at=NOW - timedelta(seconds=1),
        postcondition=capability._EXPECTED_POSTCONDITION[base.operation],
    )
    assert capability._valid_execution(execution, base, NOW) is False


def test_kill_switch_unknown_and_receipt_failure_are_not_success_or_shell_fallbacks():
    base = request_for()
    killed = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=True,
        intent_store=Store(), executor=Executor(), now=NOW)
    assert killed.denial is CapabilityDenial.KILL_SWITCH_ACTIVE
    unknown = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(CapabilityResult.UNKNOWN), now=NOW)
    assert unknown.result is CapabilityResult.UNKNOWN
    receipt_failure = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(receipt_raises=True), executor=Executor(), now=NOW)
    assert receipt_failure.result is CapabilityResult.UNKNOWN


def test_durable_intent_is_exactly_bound_to_grant_and_lease_identities():
    base = request_for()
    cases = (
        replace(base, durable_intent=replace(base.durable_intent, grant_id=uuid.uuid4())),
        replace(base, durable_intent=replace(base.durable_intent, lease_id=uuid.uuid4())),
        replace(base, lease=replace(base.lease, grant_id=uuid.uuid4())),
        replace(base, lease=replace(base.lease, incident_id=str(uuid.uuid4()))),
    )
    for item in cases:
        result = execute_typed_capability(item, issuer_secret=SECRET, kill_switch_active=False,
            risk_gate=RiskGate(),
            intent_store=Store(), executor=Executor(), now=NOW)
        assert result.result is CapabilityResult.DENIED
        assert result.denial is CapabilityDenial.SCOPE_MISMATCH


def test_malformed_or_subclassed_boundary_values_fail_closed_before_consumption():
    base = request_for()

    class ScopeSubclass(OperationScope):
        pass

    class RequestSubclass(CapabilityRequest):
        pass

    cases = (
        replace(base, operation="ninjatrader_close"),
        replace(base, authority_request=object()),
        replace(base, authority_decision=object()),
        replace(base, scope=ScopeSubclass(host="nt-01")),
        replace(base, risk=object()),
        replace(base, completed_step_idempotency_keys=("",)),
        RequestSubclass(**base.__dict__),
    )
    for item in cases:
        store, executor = Store(), Executor()
        result = execute_typed_capability(item, issuer_secret=SECRET, kill_switch_active=False,
            risk_gate=RiskGate(),
            intent_store=store, executor=executor, now=NOW)
        assert result.result is CapabilityResult.DENIED
        assert result.denial is CapabilityDenial.INVALID_REQUEST
        assert store.intents == executor.calls == []


def test_unavailable_failure_unknown_and_denied_are_typed_receipts():
    base = request_for()
    unavailable_store = Store()
    unavailable = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=unavailable_store, now=NOW)
    failed = execute_typed_capability(base, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(CapabilityResult.FAILURE), now=NOW)
    denied = execute_typed_capability(replace(base, scope=OperationScope(host="*")), issuer_secret=SECRET,
        kill_switch_active=False, risk_gate=RiskGate(), intent_store=Store(), executor=Executor(), now=NOW)
    for result in (unavailable, failed, denied):
        assert isinstance(result, ExecutionReceipt)
        assert result.receipt_id.startswith("ralph:production-capability:v1:")
    assert unavailable.result is CapabilityResult.UNAVAILABLE
    assert unavailable_store.intents == []
    assert unavailable_store.receipts == []
    # A bare failure cannot prove that no external side effect landed, so the
    # boundary records UNKNOWN rather than authorizing a blind retry.
    assert failed.result is CapabilityResult.UNKNOWN
    assert failed.denial is CapabilityDenial.EXECUTOR_RESPONSE_INVALID
    assert denied.result is CapabilityResult.DENIED


def test_malformed_intent_and_unsafe_target_delimiters_fail_closed_without_crashing():
    base = request_for()
    malformed = replace(base, durable_intent=object())
    result = execute_typed_capability(malformed, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(), now=NOW)
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.INVALID_REQUEST
    for value in ("nt-01;restart", "nt-01\\\\restart", "nt-01$(id)"):
        result = execute_typed_capability(replace(base, scope=OperationScope(host=value)),
            issuer_secret=SECRET, kill_switch_active=False, risk_gate=RiskGate(), intent_store=Store(), executor=Executor(), now=NOW)
        assert result.result is CapabilityResult.DENIED
        assert result.denial is CapabilityDenial.INVALID_SCOPE


def test_proposal_target_and_operation_scope_must_match():
    base = request_for()
    result = execute_typed_capability(
        replace(base, scope=OperationScope(host="nt-02")),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(),
        executor=Executor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.SCOPE_MISMATCH


@pytest.mark.parametrize("operation,scope", [
    (CapabilityOperation.PROVIDER_STOP, OperationScope(host="nt-01", provider="ninjatrader")),
    (CapabilityOperation.PROVIDER_START, OperationScope(host="nt-01", provider="ninjatrader")),
    (CapabilityOperation.PROVIDER_RECONNECT, OperationScope(instrument="MNQ 09-26", feed="primary")),
    (CapabilityOperation.NINJATRADER_CLOSE, OperationScope(host="nt-01")),
    (CapabilityOperation.NINJATRADER_LAUNCH, OperationScope(host="nt-01")),
    (CapabilityOperation.NINJATRADER_TERMINATE, OperationScope(host="nt-01")),
    (CapabilityOperation.BROKER_PLACE_ORDER, OperationScope(account_id="SIM101", instrument="ES 12-26", quantity=1, side="sell")),
    (CapabilityOperation.BROKER_CLOSE_ORDER, OperationScope(account_id="SIM101", instrument="ES 12-26", order_id="order-44", quantity=1)),
    (CapabilityOperation.BROKER_FLATTEN, OperationScope(account_id="SIM101", instrument="ES 12-26", quantity=1)),
    (CapabilityOperation.COPIER_CONTAIN, OperationScope(instrument="MNQ 09-26", feed="primary")),
    (CapabilityOperation.COPIER_RESUME, OperationScope(instrument="MNQ 09-26", feed="primary")),
    (CapabilityOperation.COPIER_REPAIR, OperationScope(
        host="nt-windows", account_id="SimRalph-147", instrument="ES 12-26",
        copier_id="test-only:1617:SimRalph-test:ES:SimRalph-147",
    )),
])
def test_every_closed_operation_has_an_exact_scope_shape(operation, scope):
    assert capability._valid_scope(operation, scope) is True


@pytest.mark.parametrize("operation", [
    CapabilityOperation.PROVIDER_RECONNECT,
    CapabilityOperation.COPIER_CONTAIN,
    CapabilityOperation.COPIER_RESUME,
])
def test_scoped_feed_operations_cannot_select_an_unbound_provider(operation):
    scope = OperationScope(instrument="MNQ 09-26", feed="primary", provider="other-provider")
    assert capability._valid_scope(operation, scope) is False


def test_copier_repair_requires_exact_reserved_route_scope():
    exact = OperationScope(
        host="nt-windows", account_id="SimRalph-147", instrument="ES 12-26",
        copier_id="test-only:1617:SimRalph-test:ES:SimRalph-147",
    )
    assert capability._valid_scope(CapabilityOperation.COPIER_REPAIR, exact) is True
    for field, value in (
        ("host", "nt-01"),
        ("account_id", "SimRalph-146"),
        ("instrument", "ES"),
        ("copier_id", "test-only:1617:SimRalph-test:ES:SimRalph-146"),
    ):
        assert capability._valid_scope(
            CapabilityOperation.COPIER_REPAIR, replace(exact, **{field: value})
        ) is False


def test_copier_repair_rejects_unbound_and_extra_scope_fields():
    exact = OperationScope(
        host="nt-windows", account_id="SimRalph-147", instrument="ES 12-26",
        copier_id="test-only:1617:SimRalph-test:ES:SimRalph-147",
    )
    assert capability._valid_scope(
        CapabilityOperation.COPIER_REPAIR,
        replace(exact, provider="ninjatrader"),
    ) is False
    assert capability._valid_scope(
        CapabilityOperation.COPIER_REPAIR,
        replace(exact, feed="primary"),
    ) is False


def test_every_closed_operation_has_one_canonical_postcondition():
    assert set(capability._EXPECTED_POSTCONDITION) == set(CapabilityOperation)
    assert all(capability._EXPECTED_POSTCONDITION[operation] for operation in CapabilityOperation)


def test_scope_quantity_requires_a_positive_integer_not_a_boolean_or_negative_value():
    for quantity in (0, -1, True):
        assert capability._valid_scope(
            CapabilityOperation.BROKER_FLATTEN,
            OperationScope(account_id="SIM101", instrument="ES 12-26", quantity=quantity),
        ) is False


def test_broker_placement_scope_requires_buy_or_sell_side():
    for side in (None, "hold", "BUY"):
        assert capability._valid_scope(
            CapabilityOperation.BROKER_PLACE_ORDER,
            OperationScope(account_id="SIM101", instrument="ES 12-26", quantity=1, side=side),
        ) is False
    assert capability._valid_scope(
        CapabilityOperation.BROKER_PLACE_ORDER,
        OperationScope(account_id="SIM101", instrument="ES 12-26", quantity=1, side="buy"),
    ) is True


@pytest.mark.parametrize("operation", list(CapabilityOperation))
def test_risk_gate_accepts_fresh_positive_evidence_for_each_operation(operation):
    risk = RiskAttestation(
        True, True, True, True, True, True,
        "a" * 64, "risk-evidence-0001", NOW - timedelta(seconds=1),
        None, None, 0, None,
    )
    assert capability._risk_ok(operation, risk) is True


def test_lease_is_bounded_by_both_its_ttl_and_grant_expiry():
    base = request_for()
    long_lease = replace(base, lease=replace(base.lease, expires_at=NOW + timedelta(seconds=301)))
    result = execute_typed_capability(long_lease, issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(), executor=Executor(), now=NOW)
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.INVALID_LEASE


def test_future_issued_grant_is_rejected_even_when_its_ttl_is_bounded():
    base = request_for()
    unsigned = replace(
        base.grant,
        issued_at=NOW + timedelta(seconds=1),
        expires_at=NOW + timedelta(seconds=31),
    )
    future = replace(unsigned, signature=sign_grant(unsigned, SECRET))
    result = execute_typed_capability(
        replace(base, grant=future),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=Store(),
        executor=Executor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.INVALID_GRANT


def test_capability_incident_must_equal_the_canonical_proposal_incident():
    base = request_for()
    other_incident = str(uuid.uuid4())
    grant_unsigned = replace(base.grant, incident_id=other_incident)
    grant = replace(grant_unsigned, signature=sign_grant(grant_unsigned, SECRET))
    item = replace(
        base,
        incident_id=other_incident,
        grant=grant,
        lease=replace(base.lease, incident_id=other_incident),
        durable_intent=replace(base.durable_intent, incident_id=other_incident),
    )
    store, executor = Store(), Executor()
    result = execute_typed_capability(
        item,
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store,
        executor=executor,
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.SCOPE_MISMATCH
    assert store.intents == executor.calls == []


def test_risk_is_revalidated_again_at_final_executor_preflight():
    class LateRiskGate:
        def __init__(self):
            self.calls = 0

        def verify(self, request):
            self.calls += 1
            if self.calls < 3:
                return request.risk
            return replace(request.risk, firm_risk_approved=False)

    store, executor = Store(), Executor()
    result = execute_typed_capability(
        request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=LateRiskGate(), intent_store=store, executor=executor, now=NOW,
    )
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.RISK_EVIDENCE_INVALID
    assert len(store.intents) == 1
    assert store.receipts[0][2].result is CapabilityResult.UNKNOWN
    assert executor.calls == []


def test_risk_is_revalidated_immediately_before_consumption():
    class FlappingRiskGate:
        def __init__(self):
            self.calls = 0

        def verify(self, request):
            self.calls += 1
            return request.risk if self.calls == 1 else replace(request.risk, firm_risk_approved=False)

    store = Store()
    gate = FlappingRiskGate()
    result = execute_typed_capability(
        request_for(),
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=gate,
        intent_store=store,
        executor=Executor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.MARKET_OR_RISK_GATE
    assert gate.calls == 2
    assert store.intents == []


def test_preconditions_are_revalidated_after_the_initial_evidence_read():
    class FlappingPreconditionStore(Store):
        def __init__(self):
            super().__init__()
            self.verification_calls = 0

        def verify_preconditions(self, request):
            self.verification_calls += 1
            if self.verification_calls == 1:
                return super().verify_preconditions(request)
            return None

    store = FlappingPreconditionStore()
    result = execute_typed_capability(
        request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(), intent_store=store, executor=Executor(), now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.PREREQUISITE_INCOMPLETE
    assert store.verification_calls == 2
    assert store.intents == []


def test_preconditions_and_authoritative_risk_gate_are_required_before_consumption():
    base = request_for()
    precondition_store = Store(preconditions=False)
    result = execute_typed_capability(
        base,
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=precondition_store,
        executor=Executor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.PREREQUISITE_INCOMPLETE
    assert precondition_store.intents == []

    class RejectingRiskGate:
        def verify(self, request):
            return replace(request.risk, firm_risk_approved=False)

    risk_store = Store()
    result = execute_typed_capability(
        base,
        issuer_secret=SECRET,
        kill_switch_active=False,
        risk_gate=RejectingRiskGate(),
        intent_store=risk_store,
        executor=Executor(),
        now=NOW,
    )
    assert result.result is CapabilityResult.DENIED
    assert result.denial is CapabilityDenial.MARKET_OR_RISK_GATE
    assert risk_store.intents == []


class FalseRecordingStore(Store):
    def append_receipt(self, intent, claim_id, receipt):
        return False


class NoneRecordingStore(Store):
    def append_receipt(self, intent, claim_id, receipt):
        return None


@pytest.mark.parametrize("store_type", [FalseRecordingStore, NoneRecordingStore])
def test_nonaffirmative_receipt_recording_is_unknown_not_success_and_pending_remains(store_type):
    store = store_type()
    result = execute_typed_capability(request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store, executor=Executor(), now=NOW)
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.RECEIPT_PERSISTENCE_FAILED
    assert len(store.pending) == 1


def test_module_has_no_shell_or_operational_client_imports():
    source = MODULE.read_text()
    assert "threading" not in source
    assert "daemon=True" not in source
    tree = ast.parse(source)
    imports = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imports |= {(node.module or '').split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not imports & {"subprocess", "os", "socket", "paramiko", "requests", "psycopg2", "sqlalchemy", "asyncpg"}
    assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval", "open"} for node in ast.walk(tree))
