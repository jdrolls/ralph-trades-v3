from __future__ import annotations

import ast
import json
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from incident_lease import ClaimDisposition, ClaimResult, Lease  # noqa: E402
from incident_remediation import RemediationRequest, StepKind, dispatch_remediation  # noqa: E402
from incident_responder import (  # noqa: E402
    ACTIVATION_MODE,
    MonitoringOnlyResponderCoordinator,
    ResponderCycleRequest,
    coordinate_monitoring_cycle,
)
from incident_responder_authority import DenialReason  # noqa: E402

MODULE = SCRIPTS / "incident_responder.py"
SCENARIOS = (
    ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
    ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
    ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
    ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
)


def proposal_for(scenario):
    incident_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"responder:{scenario[1]}"))
    result = dispatch_remediation(RemediationRequest(incident_id, *scenario))
    assert result.proposal is not None
    return incident_id, result.proposal


class RecordingLeaseCapability:
    def __init__(self, disposition=ClaimDisposition.ACQUIRED, *, malformed=False):
        self.disposition = disposition
        self.malformed = malformed
        self.calls = []

    def acquire(self, incident_id, owner_id, ttl_seconds):
        self.calls.append((incident_id, owner_id, ttl_seconds))
        if self.malformed:
            return object()
        if self.disposition in (ClaimDisposition.BUSY, ClaimDisposition.INELIGIBLE):
            return ClaimResult(self.disposition)
        return ClaimResult(
            self.disposition,
            Lease(uuid.uuid5(uuid.NAMESPACE_URL, f"lease:{incident_id}"), uuid.UUID(incident_id), owner_id, datetime(2026, 8, 13, tzinfo=timezone.utc)),
        )


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("disposition", [ClaimDisposition.ACQUIRED, ClaimDisposition.RENEWED])
def test_all_classes_record_authority_evidence_after_acquired_or_renewed_lease(scenario, disposition):
    incident_id, proposal = proposal_for(scenario)
    lease = RecordingLeaseCapability(disposition)

    evidence = coordinate_monitoring_cycle(lease, ResponderCycleRequest(
        proposal, "responder-1", 30, [proposal.steps[0].idempotency_key], (), False,
    ))

    assert lease.calls == [(incident_id, "responder-1", 30)]
    assert evidence.activation_mode == ACTIVATION_MODE
    assert evidence.incident_id == incident_id
    assert evidence.proposal_idempotency_key == proposal.idempotency_key
    assert evidence.remediation_class == scenario[1]
    assert evidence.lease_disposition == disposition.value
    assert evidence.lease_id is not None
    assert evidence.would_execute is False
    assert len(evidence.steps) == 1
    assert evidence.steps[0].would_authorize is True
    assert evidence.steps[0].would_execute is False
    assert evidence.steps[0].affected_scope == tuple(sorted(scenario[2].items()))


@pytest.mark.parametrize("disposition", [ClaimDisposition.BUSY, ClaimDisposition.INELIGIBLE])
def test_busy_and_ineligible_lease_refusals_have_no_authority_result(disposition, monkeypatch):
    _, proposal = proposal_for(SCENARIOS[1])
    lease = RecordingLeaseCapability(disposition)

    def forbidden_authority(_request):
        raise AssertionError("authority must not be evaluated without a lease")

    monkeypatch.setattr("incident_responder.evaluate_responder_authority", forbidden_authority)
    evidence = MonitoringOnlyResponderCoordinator(lease).coordinate(ResponderCycleRequest(
        proposal, "responder-1", 30,
    ))

    assert len(lease.calls) == 1
    assert evidence.denial_reason == "lease_not_acquired"
    assert evidence.lease_disposition == disposition.value
    assert evidence.steps == ()
    assert evidence.would_execute is False


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_later_steps_are_canonically_ordered_and_require_completed_predecessors(scenario):
    _, proposal = proposal_for(scenario)
    step = proposal.steps[-1]
    prior = [item.idempotency_key for item in proposal.steps[:-1]]

    missing = coordinate_monitoring_cycle(RecordingLeaseCapability(), ResponderCycleRequest(
        proposal, "responder-1", 30, [step.idempotency_key], (), False,
    ))
    complete = coordinate_monitoring_cycle(RecordingLeaseCapability(), ResponderCycleRequest(
        proposal, "responder-1", 30, [step.idempotency_key], prior, False,
    ))

    assert missing.steps[0].denial_reason == DenialReason.PREREQUISITE_STEP_INCOMPLETE.value
    assert complete.steps[0].would_authorize is True
    assert complete.steps[0].denial_reason is None


def test_authority_denials_and_duplicate_destructive_actions_propagate_unchanged():
    _, close_proposal = proposal_for(SCENARIOS[3])
    reuse = next(step for step in close_proposal.steps if step.kind is StepKind.REUSE_EXISTING_RECOVERY)
    prior = [close_proposal.steps[0].idempotency_key]
    intent_missing = coordinate_monitoring_cycle(RecordingLeaseCapability(), ResponderCycleRequest(
        close_proposal, "responder-1", 30, [reuse.idempotency_key], prior, False,
    ))
    _, stale_proposal = proposal_for(SCENARIOS[1])
    containment = stale_proposal.steps[0]
    duplicate = coordinate_monitoring_cycle(RecordingLeaseCapability(), ResponderCycleRequest(
        stale_proposal, "responder-1", 30, [containment.idempotency_key], [containment.idempotency_key], False,
    ))

    assert intent_missing.steps[0].denial_reason == DenialReason.INTENT_REQUIRED.value
    assert duplicate.steps[0].denial_reason == DenialReason.DUPLICATE_DESTRUCTIVE_ACTION.value
    assert not intent_missing.steps[0].would_authorize
    assert not duplicate.steps[0].would_authorize


@pytest.mark.parametrize("mutate, expected, expected_calls", [
    (lambda proposal: ResponderCycleRequest("not-a-proposal", "responder-1", 30), "invalid_proposal", 0),
    (lambda proposal: ResponderCycleRequest(proposal, "bad owner", 30), "invalid_lease_request", 0),
    (lambda proposal: ResponderCycleRequest(proposal, "responder-1", True), "invalid_lease_request", 0),
    (lambda proposal: ResponderCycleRequest(proposal, "responder-1", 30, ["foreign"]), "invalid_step_selection", 0),
    (lambda proposal: ResponderCycleRequest(proposal, "responder-1", 30, None, "hostile"), "invalid_completion_history", 0),
])
def test_malformed_inputs_fail_closed_without_accidental_capability_access(mutate, expected, expected_calls):
    _, proposal = proposal_for(SCENARIOS[1])
    lease = RecordingLeaseCapability()

    evidence = coordinate_monitoring_cycle(lease, mutate(proposal))

    assert evidence.denial_reason == expected
    assert len(lease.calls) == expected_calls
    assert evidence.steps == ()


def test_malformed_lease_result_and_bad_lease_identity_fail_closed():
    incident_id, proposal = proposal_for(SCENARIOS[1])
    malformed = coordinate_monitoring_cycle(RecordingLeaseCapability(malformed=True), ResponderCycleRequest(proposal, "responder-1", 30))

    class WrongLease(RecordingLeaseCapability):
        def acquire(self, incident_id, owner_id, ttl_seconds):
            self.calls.append((incident_id, owner_id, ttl_seconds))
            return ClaimResult(ClaimDisposition.ACQUIRED, Lease(
                uuid.uuid4(), uuid.uuid4(), owner_id, datetime(2026, 8, 13, tzinfo=timezone.utc),
            ))

    wrong = coordinate_monitoring_cycle(WrongLease(), ResponderCycleRequest(proposal, "responder-1", 30))
    assert malformed.denial_reason == "invalid_lease_result"
    assert wrong.denial_reason == "invalid_lease_result"
    assert malformed.steps == wrong.steps == ()
    assert incident_id == malformed.incident_id


def test_evidence_is_detached_immutable_json_serializable_and_deterministic():
    _, proposal = proposal_for(SCENARIOS[1])
    selected = [proposal.steps[0].idempotency_key]
    completed = []
    request = ResponderCycleRequest(proposal, "responder-1", 30, selected, completed)
    selected[0] = "caller-mutated"
    completed.append(proposal.steps[0].idempotency_key)
    first = coordinate_monitoring_cycle(RecordingLeaseCapability(), request)
    second = coordinate_monitoring_cycle(RecordingLeaseCapability(), request)

    assert first == second
    assert first.steps[0].step_idempotency_key == proposal.steps[0].idempotency_key
    assert first.steps[0].would_authorize is True
    assert json.loads(json.dumps(first.as_dict())) == first.as_dict()
    with pytest.raises(Exception):
        first.would_execute = True  # type: ignore[misc]
    with pytest.raises(Exception):
        first.steps[0].would_execute = True  # type: ignore[misc]


def test_forged_canonical_shape_reaches_and_is_denied_by_existing_authority():
    _, proposal = proposal_for(SCENARIOS[1])
    forged = replace(proposal, intention="not canonical")
    evidence = coordinate_monitoring_cycle(RecordingLeaseCapability(), ResponderCycleRequest(
        forged, "responder-1", 30, [forged.steps[0].idempotency_key],
    ))

    assert evidence.steps[0].would_authorize is False
    assert evidence.steps[0].denial_reason == DenialReason.INVALID_PROPOSAL.value


def test_production_module_has_no_operational_capability_or_cli_surface():
    source = MODULE.read_text()
    tree = ast.parse(source)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports <= {
        "__future__", "dataclasses", "typing", "incident_lease", "incident_remediation", "incident_responder_authority",
    }
    forbidden = {
        "subprocess", "socket", "os", "shutil", "pathlib", "requests", "http", "urllib", "paramiko",
        "psycopg2", "sqlalchemy", "asyncpg", "ssh", "broker", "windows", "copier", "buzz", "github",
    }
    assert not imports & forbidden
    assert "__main__" not in source
    assert "def main(" not in source
    assert not any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"exec", "eval", "compile", "open", "__import__"}
        for node in ast.walk(tree)
    )
