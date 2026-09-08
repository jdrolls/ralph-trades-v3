from __future__ import annotations

import ast
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from incident_remediation import (  # noqa: E402
    CONTRACT_VERSION,
    RemediationRequest,
    StepKind,
    dispatch_remediation,
)
from incident_responder_authority import (  # noqa: E402
    AuthorityAction,
    DenialReason,
    RecordedDurableIntent,
    ResponderActionRequest,
    evaluate_responder_authority,
)

MODULE = SCRIPTS / "incident_responder_authority.py"

SCENARIOS = (
    ("ninjatrader_unhealthy", "ninjatrader_recovery", {"kind": "ninjatrader", "host": "nt-01"}),
    ("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}),
    ("copier_follower_unarmed", "copier_repair", {"kind": "copier", "copier_id": "sim-topology-a"}),
    ("failed_order", "failed_order_close_recovery", {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": "intent-44"}),
)


def proposal_for(scenario=SCENARIOS[1]):
    result = dispatch_remediation(RemediationRequest("incident-authority-1", *scenario))
    assert result.proposal is not None
    return result.proposal


def request_for(
    scenario=SCENARIOS[1],
    *,
    step_kind: StepKind | None = None,
    action: object = AuthorityAction.PROPOSED_STEP,
    scope: object | None = None,
    proposal_key: object | None = None,
    step_key: object | None = None,
    requested_quantity: object = None,
    durable_intent: object = None,
    completed: object = (),
    position_is_open: object = False,
):
    proposal = proposal_for(scenario)
    step = next((item for item in proposal.steps if item.kind is step_kind), proposal.steps[0])
    return ResponderActionRequest(
        proposal,
        step,
        proposal.affected_scope.as_affected_scope() if scope is None else scope,  # type: ignore[arg-type]
        proposal.idempotency_key if proposal_key is None else proposal_key,
        step.idempotency_key if step_key is None else step_key,
        action,
        requested_quantity,
        durable_intent,
        completed,
        position_is_open,
    )


def preceding_step_keys(proposal, step):
    return tuple(item.idempotency_key for item in proposal.steps[:proposal.steps.index(step)])


@pytest.mark.parametrize("scenario", SCENARIOS[1:])
def test_each_approved_non_provider_remediation_class_can_return_an_exact_scope_inert_decision(scenario):
    request = request_for(scenario)

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is True
    assert decision.denial_reason is None
    assert decision.contract_version == CONTRACT_VERSION
    assert decision.remediation_class.value == scenario[1]
    assert dict(decision.affected_scope or ()) == scenario[2]
    assert decision.decision_idempotency_key == evaluate_responder_authority(request).decision_idempotency_key


def test_restore_exact_recorded_intent_within_quantity_is_representable_only_for_close_recovery():
    request = request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=2,
        durable_intent=RecordedDurableIntent("intent-44", 2),
        completed=(proposal_for(SCENARIOS[3]).steps[0].idempotency_key,),
    )

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is True
    assert decision.denial_reason is None
    assert decision.step_kind is StepKind.REUSE_EXISTING_RECOVERY


def test_recovery_step_cannot_bypass_durable_intent_checks_through_generic_action():
    decision = evaluate_responder_authority(request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.PROPOSED_STEP,
        completed=(proposal_for(SCENARIOS[3]).steps[0].idempotency_key,),
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.INTENT_REQUIRED


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (AuthorityAction.WINDOWS_REBOOT, DenialReason.WINDOWS_REBOOT_PROHIBITED),
        (AuthorityAction.WINDOWS_SHUTDOWN, DenialReason.WINDOWS_SHUTDOWN_PROHIBITED),
        (AuthorityAction.WINDOWS_LOGOUT, DenialReason.WINDOWS_LOGOUT_PROHIBITED),
        (AuthorityAction.WINDOWS_SESSION_TRANSFER, DenialReason.WINDOWS_SESSION_TRANSFER_PROHIBITED),
        (AuthorityAction.PROVIDER_RESTART, DenialReason.PROVIDER_RESTART_PROHIBITED),
        (AuthorityAction.NEW_EXPOSURE, DenialReason.NEW_EXPOSURE_PROHIBITED),
        (AuthorityAction.COMMERCIAL_TRANSACTION, DenialReason.COMMERCIAL_TRANSACTION_PROHIBITED),
        (AuthorityAction.EXTERNAL_SUPPORT_SUBMISSION, DenialReason.EXTERNAL_SUPPORT_SUBMISSION_PROHIBITED),
        (AuthorityAction.GLOBAL_DESTRUCTIVE, DenialReason.GLOBAL_DESTRUCTIVE_ACTION_PROHIBITED),
    ],
)
def test_catastrophic_action_categories_are_always_denied(action, expected):
    decision = evaluate_responder_authority(request_for(action=action))

    assert decision.would_authorize is False
    assert decision.denial_reason is expected


@pytest.mark.parametrize(
    "step_kind",
    [StepKind.VISIBLE_CLOSE, StepKind.BOUNDED_FORCED_TERMINATION, StepKind.NORMAL_LAUNCH],
)
def test_canonical_ninjatrader_lifecycle_steps_are_denied_independent_of_generic_action(step_kind):
    proposal = proposal_for(SCENARIOS[0])
    step = next(item for item in proposal.steps if item.kind is step_kind)
    decision = evaluate_responder_authority(request_for(
        SCENARIOS[0],
        step_kind=step_kind,
        action=AuthorityAction.PROPOSED_STEP,
        completed=preceding_step_keys(proposal, step),
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.OPERATION_STEP_MISMATCH


def test_typed_lifecycle_operations_are_authorized_only_for_their_canonical_step():
    proposal = proposal_for(SCENARIOS[0])
    cases = (
        (StepKind.VISIBLE_CLOSE, AuthorityAction.NINJATRADER_CLOSE),
        (StepKind.BOUNDED_FORCED_TERMINATION, AuthorityAction.NINJATRADER_TERMINATE),
        (StepKind.NORMAL_LAUNCH, AuthorityAction.NINJATRADER_LAUNCH),
    )
    for kind, action in cases:
        step = next(item for item in proposal.steps if item.kind is kind)
        decision = evaluate_responder_authority(request_for(
            SCENARIOS[0], step_kind=kind, action=action, completed=preceding_step_keys(proposal, step),
        ))
        assert decision.would_authorize is True
        assert decision.denial_reason is None


def test_typed_lifecycle_actions_require_no_open_position():
    proposal = proposal_for(SCENARIOS[0])
    step = next(item for item in proposal.steps if item.kind is StepKind.VISIBLE_CLOSE)
    decision = evaluate_responder_authority(request_for(
        SCENARIOS[0],
        step_kind=StepKind.VISIBLE_CLOSE,
        action=AuthorityAction.NINJATRADER_CLOSE,
        completed=preceding_step_keys(proposal, step),
        position_is_open=True,
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.OPEN_POSITION_MONITORING_REQUIRED


def test_canonical_stale_tick_feed_restoration_is_denied_independent_of_generic_action():
    proposal = proposal_for(SCENARIOS[1])
    step = next(item for item in proposal.steps if item.kind is StepKind.FEED_RESTORATION)

    decision = evaluate_responder_authority(request_for(
        SCENARIOS[1],
        step_kind=StepKind.FEED_RESTORATION,
        action=AuthorityAction.PROPOSED_STEP,
        completed=preceding_step_keys(proposal, step),
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.OPERATION_STEP_MISMATCH


@pytest.mark.parametrize(
    "step_kind",
    (StepKind.SCOPED_CONTAINMENT, StepKind.STABILITY_WINDOW, StepKind.SCOPED_RESUME),
)
def test_other_canonical_stale_tick_steps_remain_independently_authorizable(step_kind):
    proposal = proposal_for(SCENARIOS[1])
    step = next(item for item in proposal.steps if item.kind is step_kind)

    decision = evaluate_responder_authority(request_for(
        SCENARIOS[1],
        step_kind=step_kind,
        action=AuthorityAction.PROPOSED_STEP,
        completed=preceding_step_keys(proposal, step),
    ))

    assert decision.would_authorize is True
    assert decision.denial_reason is None


@pytest.mark.parametrize(
    "alias_or_wrapper",
    [
        "reboot",
        "shutdown /r /t 0",
        "Restart-Computer",
        "Stop-Computer",
        "logoff",
        "tscon 1 /dest:console",
        "powershell.exe -Command Restart-Computer",
        "cmd.exe /c shutdown.exe /s /t 0",
        "ssh nt-windows powershell -Command Restart-Computer",
        "Restart-Service NinjaTrader",
        "Stop-Process -Name NinjaTrader",
        "Start-Process NinjaTrader.exe",
        "restart_ninjatrader",
    ],
)
def test_command_aliases_and_shell_wrappers_cannot_bypass_the_closed_action_contract(alias_or_wrapper):
    decision = evaluate_responder_authority(request_for(action=alias_or_wrapper))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.UNKNOWN_ACTION


def test_disabling_monitoring_for_an_open_position_is_denied():
    decision = evaluate_responder_authority(
        request_for(action=AuthorityAction.DISABLE_MONITORING, position_is_open=True)
    )

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.OPEN_POSITION_MONITORING_REQUIRED


def test_global_or_lookalike_scope_cannot_gain_destructive_authority():
    proposal = proposal_for()
    containment = next(step for step in proposal.steps if step.kind is StepKind.SCOPED_CONTAINMENT)
    request = ResponderActionRequest(
        proposal,
        containment,
        {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary", "all": "true"},
        proposal.idempotency_key,
        containment.idempotency_key,
        AuthorityAction.PROPOSED_STEP,
    )

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.SCOPE_MISMATCH


def test_completed_destructive_step_is_denied_as_duplicate():
    proposal = proposal_for()
    containment = next(step for step in proposal.steps if step.kind is StepKind.SCOPED_CONTAINMENT)
    request = ResponderActionRequest(
        proposal,
        containment,
        proposal.affected_scope.as_affected_scope(),
        proposal.idempotency_key,
        containment.idempotency_key,
        AuthorityAction.PROPOSED_STEP,
        completed_step_idempotency_keys=[containment.idempotency_key],
    )

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.DUPLICATE_DESTRUCTIVE_ACTION


@pytest.mark.parametrize(
    ("scenario", "step_kind", "action", "requested_quantity", "durable_intent"),
    [
        (SCENARIOS[1], StepKind.SCOPED_RESUME, AuthorityAction.PROPOSED_STEP, None, None),
        (SCENARIOS[2], StepKind.BOUNDED_REPAIR, AuthorityAction.PROPOSED_STEP, None, None),
        (
            SCENARIOS[3],
            StepKind.REUSE_EXISTING_RECOVERY,
            AuthorityAction.RESTORE_INTENDED_EXPOSURE,
            2,
            RecordedDurableIntent("intent-44", 2),
        ),
    ],
)
def test_later_steps_require_all_preceding_canonical_completion_evidence(
    scenario, step_kind, action, requested_quantity, durable_intent,
):
    proposal = proposal_for(scenario)
    step = next(item for item in proposal.steps if item.kind is step_kind)
    required = preceding_step_keys(proposal, step)

    incomplete = evaluate_responder_authority(request_for(
        scenario,
        step_kind=step_kind,
        action=action,
        requested_quantity=requested_quantity,
        durable_intent=durable_intent,
    ))
    missing_each_predecessor = [
        evaluate_responder_authority(request_for(
            scenario,
            step_kind=step_kind,
            action=action,
            requested_quantity=requested_quantity,
            durable_intent=durable_intent,
            completed=tuple(key for key in required if key != missing),
        ))
        for missing in required
    ]
    complete = evaluate_responder_authority(request_for(
        scenario,
        step_kind=step_kind,
        action=action,
        requested_quantity=requested_quantity,
        durable_intent=durable_intent,
        completed=required,
    ))

    assert incomplete.would_authorize is False
    assert incomplete.denial_reason is DenialReason.PREREQUISITE_STEP_INCOMPLETE
    assert all(
        decision.denial_reason is DenialReason.PREREQUISITE_STEP_INCOMPLETE
        for decision in missing_each_predecessor
    )
    assert complete.would_authorize is True
    assert complete.denial_reason is None
    if scenario[1] == "stale_tick_recovery":
        assert required == tuple(
            item.idempotency_key for item in proposal.steps
            if item.kind in {
                StepKind.SCOPED_CONTAINMENT,
                StepKind.FEED_RESTORATION,
                StepKind.STABILITY_WINDOW,
            }
        )
    if scenario[1] == "failed_order_close_recovery":
        assert required == (proposal.steps[0].idempotency_key,)
        assert proposal.steps[0].kind is StepKind.INSPECT_BROKER_TRUTH


@pytest.mark.parametrize("completed", [
    lambda proposal: (proposal.steps[0].idempotency_key, proposal.steps[0].idempotency_key),
    lambda proposal: ("foreign-step-key",),
])
def test_duplicate_or_noncanonical_completion_history_is_malformed(completed):
    proposal = proposal_for()
    request = request_for(completed=completed(proposal))

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.MALFORMED_COMPLETION_HISTORY


@pytest.mark.parametrize(
    ("intent", "requested_quantity", "expected"),
    [
        (None, 1, DenialReason.INTENT_REQUIRED),
        (RecordedDurableIntent("other", 2), 1, DenialReason.INTENT_MISMATCH),
        (RecordedDurableIntent("intent-44", -1), 1, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", 0), 1, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", True), 1, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", 2), -1, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", 2), 0, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", 2), True, DenialReason.INVALID_QUANTITY),
        (RecordedDurableIntent("intent-44", 2), 3, DenialReason.QUANTITY_INCREASE_PROHIBITED),
    ],
)
def test_restore_requires_matching_durable_intent_and_never_increases_quantity(intent, requested_quantity, expected):
    decision = evaluate_responder_authority(request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=requested_quantity,
        durable_intent=intent,
        completed=(proposal_for(SCENARIOS[3]).steps[0].idempotency_key,),
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is expected


def test_restore_decision_identity_hashes_exact_quantity_bearing_intent_without_completion_history():
    proposal = proposal_for(SCENARIOS[3])
    broker_truth = (proposal.steps[0].idempotency_key,)
    base = request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=2,
        durable_intent=RecordedDurableIntent("intent-44", 2),
        completed=broker_truth,
    )
    variants = (
        request_for(
            SCENARIOS[3], step_kind=StepKind.REUSE_EXISTING_RECOVERY,
            action=AuthorityAction.RESTORE_INTENDED_EXPOSURE, requested_quantity=2,
            durable_intent=RecordedDurableIntent("other-intent", 2), completed=broker_truth,
        ),
        request_for(
            SCENARIOS[3], step_kind=StepKind.REUSE_EXISTING_RECOVERY,
            action=AuthorityAction.RESTORE_INTENDED_EXPOSURE, requested_quantity=2,
            durable_intent=RecordedDurableIntent("intent-44", 3), completed=broker_truth,
        ),
        request_for(
            SCENARIOS[3], step_kind=StepKind.REUSE_EXISTING_RECOVERY,
            action=AuthorityAction.RESTORE_INTENDED_EXPOSURE, requested_quantity=1,
            durable_intent=RecordedDurableIntent("intent-44", 2), completed=broker_truth,
        ),
    )
    completed_duplicate = request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=2,
        durable_intent=RecordedDurableIntent("intent-44", 2),
        completed=(*broker_truth, proposal.steps[1].idempotency_key),
    )

    base_decision = evaluate_responder_authority(base)
    variant_keys = {evaluate_responder_authority(request).decision_idempotency_key for request in variants}
    duplicate_decision = evaluate_responder_authority(completed_duplicate)

    assert base_decision.decision_idempotency_key == evaluate_responder_authority(base).decision_idempotency_key
    assert base_decision.decision_idempotency_key not in variant_keys
    assert len(variant_keys) == len(variants)
    assert duplicate_decision.denial_reason is DenialReason.DUPLICATE_DESTRUCTIVE_ACTION
    assert duplicate_decision.decision_idempotency_key == base_decision.decision_idempotency_key


def test_huge_quantities_fail_closed_with_distinct_bounded_decision_keys():
    proposal = proposal_for(SCENARIOS[3])
    broker_truth = (proposal.steps[0].idempotency_key,)
    huge_quantities = (10 ** 5000, (10 ** 5000) + 1)
    quantity_increase_decisions = [
        evaluate_responder_authority(request_for(
            SCENARIOS[3],
            step_kind=StepKind.REUSE_EXISTING_RECOVERY,
            action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
            requested_quantity=quantity,
            durable_intent=RecordedDurableIntent("intent-44", 1),
            completed=broker_truth,
        ))
        for quantity in huge_quantities
    ]
    invalid_quantity_decision = evaluate_responder_authority(request_for(
        SCENARIOS[3],
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=-(10 ** 5000),
        durable_intent=RecordedDurableIntent("intent-44", 1),
        completed=broker_truth,
    ))

    assert all(
        decision.denial_reason is DenialReason.QUANTITY_INCREASE_PROHIBITED
        for decision in quantity_increase_decisions
    )
    assert invalid_quantity_decision.denial_reason is DenialReason.INVALID_QUANTITY
    decision_keys = {decision.decision_idempotency_key for decision in quantity_increase_decisions}
    assert len(decision_keys) == len(huge_quantities)
    assert all(
        len(key) == len("ralph:responder-authority:v1:") + 64
        for key in (*decision_keys, invalid_quantity_decision.decision_idempotency_key)
    )


def test_restore_decision_identity_is_bounded_when_durable_intent_id_is_long():
    durable_intent_id = "intent-" + ("x" * 10_000)
    scenario = (
        "failed_order", "failed_order_close_recovery",
        {"kind": "order", "account_id": "SIM101", "order_id": "order-44", "durable_intent_id": durable_intent_id},
    )
    proposal = proposal_for(scenario)
    decision = evaluate_responder_authority(request_for(
        scenario,
        step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=2,
        durable_intent=RecordedDurableIntent(durable_intent_id, 2),
        completed=(proposal.steps[0].idempotency_key,),
    ))

    assert decision.would_authorize is True
    assert durable_intent_id not in decision.decision_idempotency_key
    assert len(decision.decision_idempotency_key) == len("ralph:responder-authority:v1:") + 64


def test_restore_is_not_available_outside_the_exact_failed_order_target():
    decision = evaluate_responder_authority(request_for(
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE,
        requested_quantity=1,
        durable_intent=RecordedDurableIntent("intent-44", 1),
    ))

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.INTENT_REQUIRED


@pytest.mark.parametrize("field, value, expected", [
    ("proposal_idempotency_key", "not-the-proposal", DenialReason.PROPOSAL_IDENTITY_MISMATCH),
    ("step_idempotency_key", "not-the-step", DenialReason.STEP_IDENTITY_MISMATCH),
    ("action", "restart_everything", DenialReason.UNKNOWN_ACTION),
])
def test_identity_and_unknown_action_mismatches_fail_closed(field, value, expected):
    request = request_for()
    object.__setattr__(request, field, value)

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is expected


def test_step_from_another_proposal_cannot_be_substituted():
    request = request_for()
    foreign = proposal_for(("stale_tick_detected", "stale_tick_recovery", {"kind": "contract", "contract": "MES 09-26", "feed": "primary"}))
    object.__setattr__(request, "step", foreign.steps[0])
    object.__setattr__(request, "step_idempotency_key", foreign.steps[0].idempotency_key)

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.STEP_IDENTITY_MISMATCH


@pytest.mark.parametrize(
    "forge",
    [
        lambda proposal: replace(proposal, intention="weakened proposal intention"),
        lambda proposal: replace(proposal, prerequisites=("weakened prerequisite",)),
        lambda proposal: replace(proposal, safety_constraints=("weakened proposal safety",)),
        lambda proposal: replace(
            proposal,
            verification_requirements=(
                replace(proposal.verification_requirements[0], requirement="weakened verification"),
                *proposal.verification_requirements[1:],
            ),
        ),
        lambda proposal: replace(
            proposal,
            steps=(
                replace(proposal.steps[0], intention="weakened step intention"),
                *proposal.steps[1:],
            ),
        ),
        lambda proposal: replace(
            proposal,
            steps=(
                replace(proposal.steps[0], safety_constraints=("weakened step safety",)),
                *proposal.steps[1:],
            ),
        ),
    ],
    ids=(
        "proposal_intention",
        "proposal_prerequisites",
        "proposal_safety",
        "verification_requirement",
        "step_intention",
        "step_safety",
    ),
)
def test_forged_canonical_identity_proposal_content_is_denied(forge):
    forged_proposal = forge(proposal_for())
    forged_step = forged_proposal.steps[0]
    request = ResponderActionRequest(
        forged_proposal,
        forged_step,
        forged_proposal.affected_scope.as_affected_scope(),
        forged_proposal.idempotency_key,
        forged_step.idempotency_key,
        AuthorityAction.PROPOSED_STEP,
    )

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is False
    assert decision.denial_reason is DenialReason.INVALID_PROPOSAL


def test_malformed_proposal_shape_and_completion_history_fail_closed():
    proposal = proposal_for()
    malformed = replace(proposal, steps=(proposal.steps[0],))
    malformed_request = ResponderActionRequest(
        malformed, malformed.steps[0], malformed.affected_scope.as_affected_scope(),
        malformed.idempotency_key, malformed.steps[0].idempotency_key, AuthorityAction.PROPOSED_STEP,
    )
    malformed_target = replace(proposal, affected_scope="not-a-target")
    malformed_target_request = ResponderActionRequest(
        malformed_target, proposal.steps[0], {}, malformed_target.idempotency_key,
        proposal.steps[0].idempotency_key, AuthorityAction.PROPOSED_STEP,
    )
    history_request = request_for(completed="already-complete")

    assert evaluate_responder_authority(malformed_request).denial_reason is DenialReason.INVALID_PROPOSAL
    assert evaluate_responder_authority(malformed_target_request).denial_reason is DenialReason.INVALID_PROPOSAL
    assert evaluate_responder_authority(history_request).denial_reason is DenialReason.MALFORMED_COMPLETION_HISTORY
    assert evaluate_responder_authority(object()).denial_reason is DenialReason.INVALID_REQUEST


def test_constructor_detaches_nested_scope_and_completion_inputs_before_evaluation():
    proposal = proposal_for()
    scope = proposal.affected_scope.as_affected_scope()
    completed: list[str] = []
    request = ResponderActionRequest(
        proposal, proposal.steps[0], scope, proposal.idempotency_key, proposal.steps[0].idempotency_key,
        AuthorityAction.PROPOSED_STEP, completed_step_idempotency_keys=completed,
    )
    scope["host"] = "caller-mutated"
    completed.append(proposal.steps[0].idempotency_key)

    decision = evaluate_responder_authority(request)

    assert decision.would_authorize is True
    assert dict(decision.affected_scope or ()) == {"kind": "contract", "contract": "MNQ 09-26", "feed": "primary"}


def test_subclassed_or_forged_boundary_objects_cannot_receive_authority():
    base = request_for()

    class RequestSubclass(ResponderActionRequest):
        pass

    class IntentSubclass(RecordedDurableIntent):
        pass

    subclassed_request = RequestSubclass(**base.__dict__)
    subclassed_intent = request_for(
        SCENARIOS[3], step_kind=StepKind.REUSE_EXISTING_RECOVERY,
        action=AuthorityAction.RESTORE_INTENDED_EXPOSURE, requested_quantity=1,
        durable_intent=IntentSubclass("intent-44", 1),
        completed=(proposal_for(SCENARIOS[3]).steps[0].idempotency_key,),
    )
    forged = request_for()
    object.__setattr__(forged, "proposal", object())

    assert evaluate_responder_authority(subclassed_request).denial_reason is DenialReason.INVALID_REQUEST
    assert evaluate_responder_authority(subclassed_intent).denial_reason is DenialReason.INTENT_REQUIRED
    assert evaluate_responder_authority(forged).denial_reason is DenialReason.INVALID_PROPOSAL


def test_decision_and_request_are_immutable():
    decision = evaluate_responder_authority(request_for())
    with pytest.raises(Exception):
        decision.would_authorize = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        request_for().affected_scope["kind"] = "mutated"  # type: ignore[index]


# Static capability proof: this production file is a pure decision contract.
def test_production_module_has_only_inert_imports_and_no_operational_calls():
    source = MODULE.read_text()
    tree = ast.parse(source)
    allowed_modules = {
        "__future__", "copy", "dataclasses", "enum", "hashlib", "json", "types", "typing", "incident_remediation",
    }
    forbidden_modules = {
        "subprocess", "socket", "os", "shutil", "pathlib", "requests", "http", "urllib", "paramiko",
        "psycopg2", "sqlalchemy", "asyncpg", "boto3", "ssh", "broker", "github",
    }
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports <= allowed_modules
    assert not imports & forbidden_modules
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"exec", "eval", "compile", "open", "__import__"}
        for node in ast.walk(tree)
    )


def test_production_module_contains_no_database_or_command_authority_tokens():
    source = MODULE.read_text()
    forbidden = re.compile(
        r"\b(SELECT|INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE|GRANT|REVOKE|MERGE|EXECUTE|SUBPROCESS|SHELL|SSH)\b",
        re.IGNORECASE,
    )
    assert forbidden.findall(source) == []
    assert "__main__" not in source
    assert "def main(" not in source
