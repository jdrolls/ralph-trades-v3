from __future__ import annotations

import ast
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
    CapabilityResult, DurableOperationIntent, ExecutionReceipt, OperationalOutcome, OperationScope, PreconditionEvidence,
    RiskAttestation, execute_typed_capability, scope_digest, sign_grant,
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
        self.receipts = []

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

    def consume_once(self, intent, lease):
        self.intents.append((intent, lease))
        return self.consumed

    def append_receipt(self, intent, receipt):
        if self.receipt_raises:
            raise RuntimeError("audit down")
        self.receipts.append((intent, receipt))
        return True


class Executor:
    def __init__(self, result=CapabilityResult.SUCCESS):
        self.result, self.calls = result, []

    def execute(self, operation, scope, replay_key):
        self.calls.append((operation, scope, replay_key))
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
            postcondition="target_state_confirmed",
        )


def request_for(*, risk=None):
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
        scope_digest(scope), "risk-evidence-0001", NOW - timedelta(seconds=1),
        None, None, 0, None,
    )
    if type(risk_value) is RiskAttestation and not risk_value.scope_digest:
        risk_value = replace(
            risk_value,
            scope_digest=scope_digest(scope),
            evidence_id="risk-evidence-0001",
            observed_at=NOW - timedelta(seconds=1),
            working_order_count=0 if risk_value.working_orders_clear else 1,
        )
    unsigned = CapabilityGrant(grant_id, incident, proposal.idempotency_key, step.idempotency_key,
        CapabilityOperation.NINJATRADER_CLOSE, scope_digest(scope), "agent-1", NOW - timedelta(seconds=1),
        NOW + timedelta(seconds=30), "test-issuer", b"", None, decision.decision_idempotency_key)
    grant = replace(unsigned, signature=sign_grant(unsigned, SECRET))
    lease = CapabilityLease(lease_id, grant.grant_id, incident, "agent-1", NOW + timedelta(seconds=10), True)
    return CapabilityRequest(CapabilityOperation.NINJATRADER_CLOSE, AuthorityAction.NINJATRADER_CLOSE,
        decision, authority, incident, proposal.idempotency_key, step.idempotency_key, "agent-1", scope,
        grant, lease, intent, risk_value, (), None)


def broker_request(*, operation, side=None, prior_quantity=2, prior_side=None, requested_quantity=1):
    incident = str(uuid.uuid4())
    proposal = dispatch_remediation(RemediationRequest(
        incident, "failed_order", "failed_order_close_recovery",
        {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"},
    )).proposal
    assert proposal is not None
    step = proposal.steps[1]
    source_intent = RecordedDurableIntent("intent-44", 2, "SIM101", "ES 12-26", "order-44", prior_side if prior_side is not None else ("long" if side == "sell" else "short"))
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
        scope_digest(scope), "agent-1", NOW - timedelta(seconds=1), NOW + timedelta(seconds=30),
        "test-issuer", b"", "intent-44", decision.decision_idempotency_key,
    )
    grant = replace(unsigned, signature=sign_grant(unsigned, SECRET))
    lease = CapabilityLease(lease_id, grant_id, incident, "agent-1", NOW + timedelta(seconds=10), True)
    intent = DurableOperationIntent(
        uuid.uuid4(), grant_id, lease_id, incident, proposal.idempotency_key, step.idempotency_key,
        CapabilityOperation(operation.value), scope_digest(scope), "replay-key-0000001", "agent-1", "intent-44",
    )
    return CapabilityRequest(
        CapabilityOperation(operation.value), operation, decision, authority, incident,
        proposal.idempotency_key, step.idempotency_key, "agent-1", scope, grant, lease, intent,
        RiskAttestation(
            True, True, True, True, True, True, scope_digest(scope), "risk-evidence-0001",
            NOW - timedelta(seconds=1), prior_quantity,
            prior_side if prior_side is not None else ("long" if side == "sell" else "short"),
            0, "intent-44",
        ), (proposal.steps[0].idempotency_key,), prior_quantity,
        prior_side if prior_side is not None else ("long" if side == "sell" else "short"),
    )


def test_exact_bound_typed_request_consumes_once_executes_and_appends_receipt():
    store, executor = Store(), Executor()
    result = execute_typed_capability(request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store, executor=executor, now=NOW)
    assert result.result is CapabilityResult.SUCCESS
    assert len(store.intents) == len(store.receipts) == len(executor.calls) == 1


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
        postcondition="target_state_confirmed",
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
    assert failed.result is CapabilityResult.FAILURE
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
    (CapabilityOperation.COPIER_REPAIR, OperationScope(copier_id="sim-topology-a")),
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
    def append_receipt(self, intent, receipt):
        return False


class NoneRecordingStore(Store):
    def append_receipt(self, intent, receipt):
        return None


@pytest.mark.parametrize("store_type", [FalseRecordingStore, NoneRecordingStore])
def test_nonaffirmative_receipt_recording_is_unknown_not_success(store_type):
    result = execute_typed_capability(request_for(), issuer_secret=SECRET, kill_switch_active=False,
        risk_gate=RiskGate(),
        intent_store=store_type(), executor=Executor(), now=NOW)
    assert result.result is CapabilityResult.UNKNOWN
    assert result.denial is CapabilityDenial.RECEIPT_PERSISTENCE_FAILED


def test_module_has_no_shell_or_operational_client_imports():
    tree = ast.parse(MODULE.read_text())
    imports = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imports |= {(node.module or '').split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not imports & {"subprocess", "os", "socket", "paramiko", "requests", "psycopg2", "sqlalchemy", "asyncpg"}
    assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval", "open"} for node in ast.walk(tree))
