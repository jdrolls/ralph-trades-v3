from __future__ import annotations

import ast
import json
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import incident_responder_adapter as adapter  # noqa: E402
from incident_lease import ClaimDisposition  # noqa: E402
from incident_remediation import RemediationRequest, StepKind, dispatch_remediation  # noqa: E402
from incident_responder_authority import (  # noqa: E402
    AuthorityAction,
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


def intents_for(scenario):
    incident_id, proposal = proposal_for(scenario)
    lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "recovery-adapter-lease"))
    return adapter.project_recovery_intents(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=lease_id,
        proposal=proposal,
    )


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 8, 23, 18, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


class RecoveryCapability:
    simulation_only = True

    def __init__(self, clock, snapshots, *, visible_close=True, forced=True):
        self.clock = clock
        self.snapshots = list(snapshots)
        self.last = self.snapshots[-1]
        self.visible_close = visible_close
        self.forced = forced
        self.calls = []
        self.dialogs = []

    def probe(self, scope):
        self.calls.append(("probe", dict(scope)))
        if self.snapshots:
            self.last = self.snapshots.pop(0)
        return self.last

    def contain(self, scope):
        self.calls.append(("contain", dict(scope)))
        return True

    def request_visible_close(self, scope, timeout_seconds):
        self.calls.append(("visible_close", dict(scope), timeout_seconds))
        return self.visible_close

    def force_terminate(self, scope, timeout_seconds):
        self.calls.append(("force_terminate", dict(scope), timeout_seconds))
        return self.forced

    def launch(self, scope):
        self.calls.append(("launch", dict(scope)))
        return self.clock()

    def restore_feed(self, scope):
        self.calls.append(("restore_feed", dict(scope)))
        return True

    def resume(self, scope):
        self.calls.append(("resume", dict(scope)))
        return True

    def surface_blocking_dialogs(self, dialogs):
        self.calls.append(("surface_dialogs", dialogs))
        self.dialogs.extend(dialogs)


class SyntheticLaunchFailure(Exception):
    pass


class LaunchRaisingRecoveryCapability(RecoveryCapability):
    def launch(self, scope):
        self.calls.append(("launch", dict(scope)))
        raise SyntheticLaunchFailure(
            "credential=super-secret https://example.invalid/private /tmp/private-payload",
        )


class ScopeMutatingRecoveryCapability(RecoveryCapability):
    """Hostile fake proving a capability cannot poison another scope invocation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.received_scopes = []

    def _mutate(self, scope):
        self.received_scopes.append(dict(scope))
        scope.clear()
        scope["kind"] = "capability-mutated"

    def probe(self, scope):
        self._mutate(scope)
        return super().probe(scope)

    def contain(self, scope):
        self._mutate(scope)
        return super().contain(scope)

    def request_visible_close(self, scope, timeout_seconds):
        self._mutate(scope)
        return super().request_visible_close(scope, timeout_seconds)

    def force_terminate(self, scope, timeout_seconds):
        self._mutate(scope)
        return super().force_terminate(scope, timeout_seconds)

    def launch(self, scope):
        self._mutate(scope)
        return super().launch(scope)

    def restore_feed(self, scope):
        self._mutate(scope)
        return super().restore_feed(scope)

    def resume(self, scope):
        self._mutate(scope)
        return super().resume(scope)


def snapshot(clock, **changes):
    values = dict(
        observed_at=clock(), process_running=True,
        control_center_visible=True, control_center_responsive=True,
        broker_connected=True, account_connected=True, addon_loaded=True,
        copier_ready=True, position_integrity_known=True,
        heartbeat_received_at=clock() + timedelta(seconds=1),
        heartbeat_contract="MNQ 09-26", heartbeat_feed="primary",
        heartbeat_provider="IBKR", last_tick_utc=clock() + timedelta(seconds=1),
        blocking_dialogs=(),
    )
    values.update(changes)
    return adapter.RecoverySnapshot(**values)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_projects_every_canonical_step_for_all_remediation_classes(scenario):
    incident_id, proposal = proposal_for(scenario)
    lease_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"lease:{scenario[1]}"))

    intents = []
    for step in proposal.steps:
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

    assert tuple(intent.ordinal for intent in intents) == tuple(step.ordinal for step in proposal.steps)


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
    first_step, distinct_step = proposal.steps[:2]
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
    incident_id, proposal = proposal_for(SCENARIOS[0])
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
    request, decision = authority_for(incident_id, proposal, proposal.steps[1])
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


def test_unhealthy_nt_recovery_is_visible_close_first_bounded_and_fully_verified():
    clock = FakeClock()
    running = snapshot(clock)
    stopped = snapshot(clock, process_running=False, control_center_visible=False,
                       control_center_responsive=False, broker_connected=False,
                       account_connected=False, addon_loaded=False, copier_ready=False)
    green = snapshot(clock)
    capability = RecoveryCapability(clock, [running, running, stopped, green])
    config = adapter.RecoveryConfig(
        claim_deadline_seconds=90, stabilization_seconds=20,
        poll_interval_seconds=10, max_polls=5,
    )

    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[0]), capability=capability,
        incident_detected_at=clock() - timedelta(seconds=89), config=config,
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    assert evidence.outcome == "resumed"
    names = [call[0] for call in capability.calls]
    assert names.index("visible_close") < names.index("force_terminate") < names.index("launch")
    assert capability.calls[names.index("visible_close")] == ("visible_close", SCENARIOS[0][2], 20)
    assert capability.calls[names.index("force_terminate")] == ("force_terminate", SCENARIOS[0][2], 10)
    assert names[-1] == "resume"
    assert evidence.claimed_within_seconds == 89
    assert adapter.windows_reboot_authorized() is False
    assert evidence.actions[-2].action == "readiness_verified"
    normal_launch = next(action for action in evidence.actions if action.action == "normal_launch")
    assert normal_launch.succeeded is True
    assert normal_launch.detail == "launch succeeded"


def test_failed_normal_launch_records_unavailable_reboot_fallback_constraint():
    clock = FakeClock()
    stopped = snapshot(clock, process_running=False, control_center_visible=False,
                       control_center_responsive=False, broker_connected=False,
                       account_connected=False, addon_loaded=False, copier_ready=False)
    capability = RecoveryCapability(clock, [snapshot(clock), stopped])

    def failed_launch(scope):
        capability.calls.append(("launch", dict(scope)))
        return None

    capability.launch = failed_launch
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[0]), capability=capability,
        incident_detected_at=clock(), config=adapter.RecoveryConfig(claim_deadline_seconds=90),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    assert evidence.outcome == "launch_failed"
    assert evidence.actions[-1].action == "normal_launch"
    assert evidence.actions[-1].succeeded is False
    assert evidence.actions[-1].detail == "launch failed: Windows reboot deterministically unavailable"


def test_raised_normal_launch_records_only_sanitized_exception_type():
    clock = FakeClock()
    stopped = snapshot(clock, process_running=False, control_center_visible=False,
                       control_center_responsive=False, broker_connected=False,
                       account_connected=False, addon_loaded=False, copier_ready=False)
    capability = LaunchRaisingRecoveryCapability(clock, [snapshot(clock), stopped])

    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[0]), capability=capability,
        incident_detected_at=clock(), config=adapter.RecoveryConfig(claim_deadline_seconds=90),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    normal_launch = evidence.actions[-1]
    assert evidence.outcome == "launch_failed"
    assert normal_launch.action == "normal_launch"
    assert normal_launch.succeeded is False
    assert "SyntheticLaunchFailure" in normal_launch.detail
    assert "credential=super-secret" not in normal_launch.detail
    assert "https://example.invalid/private" not in normal_launch.detail
    assert "/tmp/private-payload" not in normal_launch.detail
    assert normal_launch.detail.endswith("Windows reboot deterministically unavailable")


def test_capability_scope_mutation_cannot_alter_later_operations_or_evidence():
    clock = FakeClock()
    running = snapshot(clock)
    stopped = snapshot(clock, process_running=False, control_center_visible=False,
                       control_center_responsive=False, broker_connected=False,
                       account_connected=False, addon_loaded=False, copier_ready=False)
    capability = ScopeMutatingRecoveryCapability(
        clock, [running, running, stopped, snapshot(clock)],
    )
    intents = intents_for(SCENARIOS[0])
    evidence = adapter.execute_recovery(
        intents=intents, capability=capability, incident_detected_at=clock(),
        config=adapter.RecoveryConfig(
            claim_deadline_seconds=90, stabilization_seconds=10,
            poll_interval_seconds=10, max_polls=4,
        ),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    authorized_scope = SCENARIOS[0][2]
    assert evidence.outcome == "resumed"
    assert all(scope == authorized_scope for scope in capability.received_scopes)
    assert {
        "probe", "contain", "visible_close", "force_terminate", "launch", "restore_feed", "resume",
    } <= {call[0] for call in capability.calls}
    assert dict(intents[0].affected_scope) == authorized_scope
    assert evidence.as_dict()["affected_scope"] == authorized_scope
    assert evidence.as_dict()["containment_scope"] == authorized_scope


@pytest.mark.parametrize("field, malformed", [
    ("heartbeat_received_at", "not-a-datetime"),
    ("last_tick_utc", object()),
])
def test_malformed_liveness_timestamp_fails_immediately_instead_of_timing_out(field, malformed):
    clock = FakeClock()
    malformed_snapshot = snapshot(clock, **{field: malformed})
    capability = RecoveryCapability(clock, [snapshot(clock), malformed_snapshot])
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[1]), capability=capability,
        incident_detected_at=clock(),
        config=adapter.RecoveryConfig(
            claim_deadline_seconds=60, stabilization_seconds=10,
            poll_interval_seconds=10, max_polls=3,
        ),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    assert adapter._valid_snapshot(malformed_snapshot) is False
    assert evidence.outcome == "readiness_probe_failed"
    assert clock.now == datetime(2026, 8, 23, 18, 0, tzinfo=timezone.utc)
    assert [call[0] for call in capability.calls].count("probe") == 2


def test_normal_visible_close_skips_force_but_still_requires_post_launch_heartbeat():
    clock = FakeClock()
    stopped = snapshot(clock, process_running=False, control_center_visible=False,
                       control_center_responsive=False, broker_connected=False,
                       account_connected=False, addon_loaded=False, copier_ready=False)
    stale_pre_restart = snapshot(
        clock, heartbeat_received_at=clock() - timedelta(seconds=1),
        last_tick_utc=clock() - timedelta(seconds=1),
    )
    fresh = snapshot(clock)
    capability = RecoveryCapability(clock, [snapshot(clock), stopped, stale_pre_restart, fresh])
    config = adapter.RecoveryConfig(
        claim_deadline_seconds=90, stabilization_seconds=10,
        poll_interval_seconds=10, max_polls=4,
    )
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[0]), capability=capability,
        incident_detected_at=clock(), config=config, simulation_drill=True,
        clock=clock, sleeper=clock.sleep,
    )
    assert evidence.outcome == "resumed"
    names = [call[0] for call in capability.calls]
    assert "force_terminate" not in names
    # The pre-restart row cannot start stabilization; two fresh probes are required.
    assert names.count("probe") >= 5


def test_post_boundary_heartbeat_with_pre_boundary_tick_cannot_stabilize():
    clock = FakeClock()
    boundary = clock()
    mixed_boundary_snapshot = snapshot(
        clock,
        heartbeat_received_at=boundary + timedelta(seconds=1),
        last_tick_utc=boundary - timedelta(seconds=1),
    )
    capability = RecoveryCapability(clock, [snapshot(clock), mixed_boundary_snapshot])
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[1]), capability=capability,
        incident_detected_at=clock(),
        config=adapter.RecoveryConfig(
            claim_deadline_seconds=60, stabilization_seconds=10,
            poll_interval_seconds=10, max_polls=3,
        ),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )

    assert mixed_boundary_snapshot.heartbeat_received_at > boundary
    assert mixed_boundary_snapshot.last_tick_utc <= boundary
    assert evidence.outcome == "stabilization_timeout"
    assert not any(call[0] == "resume" for call in capability.calls)


def test_blocking_startup_dialog_is_recorded_surfaced_and_never_resumed():
    clock = FakeClock()
    stopped = snapshot(clock, process_running=False)
    dialog = snapshot(clock, blocking_dialogs=("NinjaTrader database migration",))
    capability = RecoveryCapability(clock, [snapshot(clock), stopped, dialog])
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[0]), capability=capability,
        incident_detected_at=clock(),
        config=adapter.RecoveryConfig(claim_deadline_seconds=90),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )
    assert evidence.outcome == "blocking_dialog"
    assert evidence.blocking_dialogs == ("NinjaTrader database migration",)
    assert capability.dialogs == ["NinjaTrader database migration"]
    assert not any(call[0] == "resume" for call in capability.calls)


def test_stale_tick_recovery_contains_and_resumes_exact_contract_after_green_window():
    clock = FakeClock()
    capability = RecoveryCapability(clock, [snapshot(clock)])
    incident_id, proposal = proposal_for(SCENARIOS[1])
    evidence = adapter.execute_claimed_recovery(
        lease_disposition=ClaimDisposition.ACQUIRED,
        incident_id=incident_id,
        lease_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "claimed-recovery-lease")),
        proposal=proposal,
        capability=capability,
        incident_detected_at=clock() - timedelta(seconds=59),
        config=adapter.RecoveryConfig(
            claim_deadline_seconds=60, stabilization_seconds=20,
            poll_interval_seconds=10, max_polls=4,
        ),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )
    exact_scope = SCENARIOS[1][2]
    assert evidence.outcome == "resumed"
    assert dict(evidence.containment_scope) == exact_scope
    assert ("contain", exact_scope) in capability.calls
    assert capability.calls[-1] == ("resume", exact_scope)
    assert not {"visible_close", "force_terminate", "launch"} & {call[0] for call in capability.calls}


def test_position_uncertainty_broadens_only_containment_and_provider_delay_never_passes():
    clock = FakeClock()
    uncertain = snapshot(clock, position_integrity_known=False)
    delayed = snapshot(clock, heartbeat_provider="Rithmic")
    capability = RecoveryCapability(clock, [uncertain, delayed])
    evidence = adapter.execute_recovery(
        intents=intents_for(SCENARIOS[1]), capability=capability,
        incident_detected_at=clock(),
        config=adapter.RecoveryConfig(
            claim_deadline_seconds=60, stabilization_seconds=10,
            poll_interval_seconds=10, max_polls=3,
        ),
        simulation_drill=True, clock=clock, sleeper=clock.sleep,
    )
    assert evidence.outcome == "stabilization_timeout"
    assert dict(evidence.containment_scope) == {
        "kind": "all_entries", "reason": "position_integrity_uncertain",
    }
    assert not any(call[0] == "resume" for call in capability.calls)


def test_claim_deadlines_and_simulation_only_drill_boundary_fail_closed():
    clock = FakeClock()
    capability = RecoveryCapability(clock, [snapshot(clock)])
    with pytest.raises(ValueError, match="claim deadline"):
        adapter.execute_recovery(
            intents=intents_for(SCENARIOS[1]), capability=capability,
            incident_detected_at=clock() - timedelta(seconds=61),
            config=adapter.RecoveryConfig(claim_deadline_seconds=60),
            simulation_drill=True, clock=clock, sleeper=clock.sleep,
        )
    capability.simulation_only = False
    with pytest.raises(ValueError, match="simulation-only"):
        adapter.execute_recovery(
            intents=intents_for(SCENARIOS[1]), capability=capability,
            incident_detected_at=clock(),
            config=adapter.RecoveryConfig(claim_deadline_seconds=60),
            simulation_drill=True, clock=clock, sleeper=clock.sleep,
        )


def test_production_modules_expose_only_narrow_capability_and_projection_stays_inert():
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
    assert "def request_windows_reboot" not in source
    assert "def execute_command" not in source
    assert "def cancel_all" not in source
