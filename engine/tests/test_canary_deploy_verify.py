"""Exact running-version and canary-first deploy verification tests."""
from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "canary_deploy_verify.py"
SPEC = importlib.util.spec_from_file_location("canary_deploy_verify_for_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)

COMMIT = "a" * 40
OTHER = "b" * 40
CANARY_HASH = "sha256:" + "c" * 64
PROMOTION_HASH = "sha256:" + "d" * 64


def runtime(**overrides):
    return {
        "service_active": True,
        "artifact_sha": COMMIT,
        "checkout_sha": COMMIT,
        "marker_checkout_sha": COMMIT,
        "marker_main_pid": "1234",
        "current_main_pid": "1234",
        "activation": "restart",
        "path_present": True,
        "path_blob_matches": True,
        "expected_path_blob": "e" * 40,
        "running_path_blob": "e" * 40,
        **overrides,
    }


def events():
    return [
        {
            "id": 10,
            "event_hash": CANARY_HASH,
            "feature_name": "fixed_path",
            "phase": "canary",
            "detail": {
                "action": "slo_pass",
                "target_commit": COMMIT,
                "slo_verdict": {"result": "pass"},
                "canary_seats": [
                    {"live_strategy_id": 11, "role": "bench", "executor_revision": "canary"}
                ],
            },
        },
        {
            "id": 11,
            "event_hash": PROMOTION_HASH,
            "feature_name": "fixed_path",
            "phase": "stable",
            "detail": {
                "action": "promote_stable",
                "target_commit": COMMIT,
                "canary_first_event_hash": CANARY_HASH,
            },
        },
    ]


def evaluate(runtime_state, canary_events):
    return deploy.evaluate_deploy(
        feature_name="fixed_path",
        expected_commit=COMMIT,
        affected_path="engine/src/live/executor.py",
        runtime_state=runtime_state,
        canary_events=canary_events,
    )


def test_passes_only_with_exact_process_bound_artifact_path_and_ordering():
    verdict = evaluate(runtime(), events())
    assert verdict["result"] == "pass"
    assert all(check["ok"] for check in verdict["checks"])


def test_commit_mismatch_fails_even_when_service_is_active():
    verdict = evaluate(runtime(artifact_sha=OTHER), events())
    assert verdict["result"] == "fail"
    assert "running_service_exact_commit" in verdict["reasons"]
    assert "running_service_process_bound" not in verdict["reasons"]


def test_checkout_only_or_hot_reload_marker_is_not_running_commit_proof():
    verdict = evaluate(
        runtime(artifact_sha="unknown-not-restarted", activation="hot-reload-no-restart"),
        events(),
    )
    assert verdict["result"] == "fail"
    assert "running_service_exact_commit" in verdict["reasons"]
    assert "running_service_process_bound" in verdict["reasons"]


def test_process_bound_marker_checkout_mismatch_fails():
    verdict = evaluate(runtime(marker_checkout_sha=OTHER), events())
    assert verdict["result"] == "fail"
    assert "process_bound_marker_checkout_exact_commit" in verdict["reasons"]


def test_missing_or_reversed_canary_first_proof_fails():
    missing = evaluate(runtime(), events()[1:])
    assert missing["result"] == "fail"
    assert "canary_seats_ran_feature_first" in missing["reasons"]

    reversed_events = events()
    reversed_events[0]["id"] = 12
    reversed_result = evaluate(runtime(), reversed_events)
    assert reversed_result["result"] == "fail"
    assert "canary_seats_ran_feature_first" in reversed_result["reasons"]


def test_missing_or_wrong_repaired_path_fails():
    verdict = evaluate(runtime(path_present=False, path_blob_matches=False), events())
    assert verdict["result"] == "fail"
    assert "repaired_path_present_at_expected_commit" in verdict["reasons"]


def _fake_runner(stdout="", returncode=0, stderr=""):
    import subprocess

    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)

    return run


def test_resolve_prior_commit_returns_parent_not_running_fix():
    # The rollback target must be the PRE-fix commit (target^), never the fix
    # commit itself. Drives the real resolve seam (not a hand-injected value).
    prior = deploy.resolve_prior_commit(COMMIT, runner=_fake_runner(stdout=OTHER + "\n"))
    assert prior == OTHER
    assert prior != COMMIT


def test_resolve_prior_commit_rejects_parent_equal_to_fix():
    import pytest

    with pytest.raises(RuntimeError):
        deploy.resolve_prior_commit(COMMIT, runner=_fake_runner(stdout=COMMIT + "\n"))


def test_resolve_prior_commit_fails_closed_when_parent_unresolvable():
    import pytest

    with pytest.raises(RuntimeError):
        deploy.resolve_prior_commit(
            COMMIT, runner=_fake_runner(returncode=1, stderr="unknown revision")
        )
