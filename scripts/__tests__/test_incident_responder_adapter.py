from __future__ import annotations

import ast
import json
import sys
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_responder_adapter as adapter  # noqa: E402
from incident_lease import ClaimDisposition  # noqa: E402
from incident_remediation import RemediationClass, RemediationRequest, StepKind, dispatch_remediation  # noqa: E402
from incident_responder_authority import (  # noqa: E402
    AuthorityAction,
    DenialReason,
    RecordedDurableIntent,
    ResponderActionRequest,
    evaluate_responder_authority,
)

MODULES = (SCRIPTS / "incident_responder_adapter.py", SCRIPTS / "incident_responder.py")
SCENARIOS = (
    ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
    ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
    ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
    ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
)
NINJATRADER_PROVIDER_LIFECYCLE_STEP_KINDS = {
    StepKind.VISIBLE_CLOSE,
    StepKind.BOUNDED_FORCED_TERMINATION,
    StepKind.NORMAL_LAUNCH,
}


def is_provider_lifecycle_step(proposal, step):
    return (
        proposal.remediation_class is RemediationClass.NINJATRADER_RECOVERY
        and step.kind in NINJATRADER_PROVIDER_LIFECYCLE_STEP_KINDS
    ) or (
        proposal.remediation_class is RemediationClass.STALE_TICK_RECOVERY
        and step.kind is StepKind.FEED_RESTORATION
    )


def proposal_for(scenario):
    incident_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"adapter:{scenario[1]}"))
    result = dispatch_remediation(RemediationRequest(incident_id, *scenario))
    assert result.proposal is not None
    return incident_id, result.proposal


def authority_for(incident_id, proposal, step):
    completed = tuple(item.idempotency_key for item in proposal.steps[:step.ordinal - 1])
    action = AuthorityAction.PROPOSED_STEP
    kwargs = {}
    if step.kind is StepKind.REUSE_EXISTING_RECOVERY:
        action = AuthorityAction.RESTORE_INTENDED_EXPOSURE
        kwargs = {
            "durable_intent": RecordedDurableIntent(
                proposal.affected_scope.as_affected_scope()["durable_intent_id"], 1,
            ),
            "requested_quantity": 1,
        }
    request = ResponderActionRequest(
        proposal=proposal,
        step=step,
        affected_scope=proposal.affected_scope.as_affected_scope(),
        proposal_idempotency_key=proposal.idempotency_key,
        step_idempotency_key=step.idempotency_key,
        action=action,
        completed_step_idempotency_keys=completed,
        **kwargs,
    )
    decision = evaluate_responder_authority(request)
    assert decision.would_authorize is True
    return request, decision


@pytest.mark.parametrize("scenario", SCENARIOS[1:])
def test_projects_every_canonically_authorized_step_for_non_provider_remediation_classes(scenario):
    incident_id, proposal = proposal_for(scenario)
    lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"lease:{scenario[1]}"))

    intents = []
    for step in proposal.steps:
        if is_provider_lifecycle_step(proposal, step):
            continue
        request, decision = authority_for(incident_id, proposal, step)
        intent = adapter.project_monitoring_intent(
            lease_disposition=ClaimDisposition.ACQUIRED,
            incident_id=incident_id,
            lease_id=lease_id,
            authority_request=request,
            authority_decision=decision,
        )
        assert intent is not None
        assert intent.remediation_class == scenario[1]
        assert intent.step_kind == step.kind.value
        assert intent.step_idempotency_key == step.idempotency_key
        assert intent.would_execute is False
        intents.append(intent)

    assert tuple(intent.ordinal for intent in intents) == tuple(
        step.ordinal for step in proposal.steps if not is_provider_lifecycle_step(proposal, step)
    )


@pytest.mark.parametrize(
    ("scenario", "step_kind"),
    [
        (SCENARIOS[0], StepKind.VISIBLE_CLOSE),
        (SCENARIOS[0], StepKind.BOUNDED_FORCED_TERMINATION),
        (SCENARIOS[0], StepKind.NORMAL_LAUNCH),
        (SCENARIOS[1], StepKind.FEED_RESTORATION),
    ],
)
def test_provider_intent_projection_rechecks_and_rejects_every_provider_lifecycle_step(scenario, step_kind):
    incident_id, proposal = proposal_for(scenario)
    step = next(item for item in proposal.steps if item.kind is step_kind)
    assert is_provider_lifecycle_step(proposal, step)
    completed = tuple(item.idempotency_key for item in proposal.steps[:step.ordinal - 1])
    request = ResponderActionRequest(
        proposal=proposal,
        step=step,
        affected_scope=proposal.affected_scope.as_affected_scope(),
        proposal_idempotency_key=proposal.idempotency_key,
        step_idempotency_key=step.idempotency_key,
        action=AuthorityAction.PROPOSED_STEP,
        completed_step_idempotency_keys=completed,
    )
    denied = evaluate_responder_authority(request)
    forged_authorization = replace(denied, would_authorize=True, denial_reason=None)

    assert denied.would_authorize is False
    assert denied.denial_reason is DenialReason.PROVIDER_RESTART_PROHIBITED
    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=str(uuid.uuid4()),
        authority_request=request,
        authority_decision=forged_authorization,
    ) is None


def test_identity_scope_binding_and_json_serialization_are_deterministic():
    incident_id, proposal = proposal_for(SCENARIOS[1])
    lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "adapter-identity-lease"))
    request, decision = authority_for(incident_id, proposal, proposal.steps[0])

    first = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.RENEWED,
        incident_id=incident_id,
        lease_id=lease_id,
        authority_request=request,
        authority_decision=decision,
    )
    second = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.RENEWED,
        incident_id=incident_id,
        lease_id=lease_id,
        authority_request=request,
        authority_decision=decision,
    )

    assert first == second
    assert first is not None
    assert first.incident_id == incident_id
    assert first.proposal_idempotency_key == proposal.idempotency_key
    assert first.lease_id == lease_id
    assert first.affected_scope == tuple(sorted(SCENARIOS[1][2].items()))
    assert json.loads(json.dumps(first.as_dict(), sort_keys=True)) == first.as_dict()


def test_intent_idempotency_is_stable_across_lease_renewal_and_takeover():
    incident_id, proposal = proposal_for(SCENARIOS[1])
    first_step, _, distinct_step = proposal.steps[:3]
    request, decision = authority_for(incident_id, proposal, first_step)
    acquired_lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "adapter-acquired-lease"))
    renewed_lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "adapter-renewed-lease"))

    acquired = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=acquired_lease_id,
        authority_request=request,
        authority_decision=decision,
    )
    renewed = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.RENEWED,
        incident_id=incident_id,
        lease_id=renewed_lease_id,
        authority_request=request,
        authority_decision=decision,
    )

    assert acquired is not None
    assert renewed is not None
    assert acquired.intent_idempotency_key == renewed.intent_idempotency_key
    assert acquired.lease_id == acquired_lease_id
    assert renewed.lease_id == renewed_lease_id
    assert acquired.lease_id != renewed.lease_id

    distinct_request, distinct_decision = authority_for(incident_id, proposal, distinct_step)
    distinct = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=acquired_lease_id,
        authority_request=distinct_request,
        authority_decision=distinct_decision,
    )

    assert distinct is not None
    assert distinct.intent_idempotency_key != acquired.intent_idempotency_key


def test_no_intent_before_valid_lease_or_canonical_authority():
    incident_id, proposal = proposal_for(SCENARIOS[1])
    request, decision = authority_for(incident_id, proposal, proposal.steps[0])
    lease_id = str(uuid.uuid4())

    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.BUSY,
        incident_id=incident_id,
        lease_id=lease_id,
        authority_request=request,
        authority_decision=decision,
    ) is None
    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id="not-a-lease",
        authority_request=request,
        authority_decision=decision,
    ) is None
    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=lease_id,
        authority_request=request,
        authority_decision=replace(decision, would_authorize=False),
    ) is None


def test_authority_denial_and_forged_or_malformed_input_fail_closed_without_authority_evaluation(monkeypatch):
    incident_id, proposal = proposal_for(SCENARIOS[1])
    request, decision = authority_for(incident_id, proposal, proposal.steps[2])
    denied_request = replace(request, completed_step_idempotency_keys=())
    denied = evaluate_responder_authority(denied_request)
    assert denied.would_authorize is False

    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=str(uuid.uuid4()),
        authority_request=denied_request,
        authority_decision=denied,
    ) is None

    def forbidden_authority(_request):
        raise AssertionError("malformed inputs must not reach authority evaluation")

    monkeypatch.setattr(adapter, "evaluate_responder_authority", forbidden_authority)
    assert adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=str(uuid.uuid4()),
        authority_request=replace(request, proposal=replace(proposal, intention="forged")),
        authority_decision=decision,
    ) is None


def test_intent_is_immutable_and_detached_from_mutable_scope_payload():
    incident_id, proposal = proposal_for(SCENARIOS[1])
    request, decision = authority_for(incident_id, proposal, proposal.steps[0])
    intent = adapter.project_monitoring_intent(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=str(uuid.uuid4()),
        authority_request=request,
        authority_decision=decision,
    )
    assert intent is not None
    rendered = intent.as_dict()
    rendered["affected_scope"]["contract"] = "caller-mutated"

    assert dict(intent.affected_scope)["contract"] == "MNQ 09-26"
    assert intent.as_dict()["affected_scope"]["contract"] == "MNQ 09-26"
    with pytest.raises(Exception):
        intent.would_execute = True  # type: ignore[misc]
    with pytest.raises(Exception):
        intent.affected_scope += (("unexpected", "value"),)  # type: ignore[misc]


def test_production_modules_have_no_operational_capability_and_intents_are_inert():
    imports = set()
    calls = []
    for module in MODULES:
        tree = ast.parse(module.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.append(node.func.id)
    forbidden = {
        "subprocess", "socket", "os", "shutil", "pathlib", "requests", "http", "urllib", "paramiko",
        "psycopg2", "sqlalchemy", "asyncpg", "ssh", "powershell", "service", "broker", "order",
        "copier", "pywinauto", "deploy",
    }
    assert not imports & forbidden
    assert not {"exec", "eval", "compile", "open", "__import__"} & set(calls)
    source = "\n".join(module.read_text() for module in MODULES)
    assert "def main(" not in source
    assert "__main__" not in source
    assert "would_execute=True" not in source
