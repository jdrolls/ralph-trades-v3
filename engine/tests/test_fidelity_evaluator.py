"""Fail-closed tests for the advisory execution-fidelity evaluator."""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fidelity_evaluator as evaluator  # noqa: E402


def _bundle() -> dict:
    return {
        "category": "F_BUG_EXTRA_TRADES",
        "confidence": "high",
        "evidence_gap_flags": [],
        "counterfactual": {"status": "available", "signal_count": 1},
        "live_timeline": {"order_count": 0},
    }


def _valid_verdict() -> dict:
    return {
        "valid": True,
        "actionable": True,
        "boundary": "order_not_sent",
        "root_cause": "signal reached the executor but produced no order",
        "cited_evidence": ["counterfactual.signal_count", "live_timeline.order_count"],
        "blocking_uncertainties": [],
        "confidence": "high",
    }


def _config() -> evaluator.EvalConfig:
    return evaluator.EvalConfig(
        model_id="fixture-evaluator",
        base_url="https://evaluator.invalid/v1/chat/completions",
        api_key="fixture-secret",
        timeout_seconds=1,
    )


def test_unconfigured_env_returns_cannot_evaluate(monkeypatch):
    for name in ("FIDELITY_EVAL_MODEL", "FIDELITY_EVAL_BASE_URL", "FIDELITY_EVAL_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    verdict = evaluator.evaluate_bundle(_bundle())

    assert verdict == {
        "valid": False,
        "actionable": False,
        "boundary": "unknown",
        "root_cause": "",
        "cited_evidence": [],
        "blocking_uncertainties": ["evaluator_unconfigured"],
        "confidence": "none",
    }
    assert "decision" not in verdict


def test_any_single_missing_configuration_value_is_unconfigured(monkeypatch):
    configured = {
        "FIDELITY_EVAL_MODEL": "fixture-evaluator",
        "FIDELITY_EVAL_BASE_URL": "https://evaluator.invalid/v1/chat/completions",
        "FIDELITY_EVAL_API_KEY": "fixture-secret",
    }
    for missing in configured:
        for name, value in configured.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv(missing)
        verdict = evaluator.evaluate_bundle(
            _bundle(),
            http_post=lambda *_args: (_ for _ in ()).throw(AssertionError("must not call HTTP")),
        )
        assert verdict["blocking_uncertainties"] == ["evaluator_unconfigured"]


def test_injected_http_post_parses_strict_json_without_mutating_bundle():
    captured = {}
    bundle = _bundle()
    original = json.loads(json.dumps(bundle))

    def http_post(url, body, headers, timeout):
        captured.update(url=url, body=body, headers=headers, timeout=timeout)
        return {
            "choices": [{"message": {"content": json.dumps(_valid_verdict())}}],
        }

    verdict = evaluator.evaluate_bundle(bundle, config=_config(), http_post=http_post)

    assert verdict == _valid_verdict()
    assert bundle == original
    assert captured["body"]["model"] == "fixture-evaluator"
    assert json.loads(captured["body"]["messages"][1]["content"])["bundle"] == bundle
    assert captured["headers"]["Authorization"] == "Bearer fixture-secret"
    assert "decision" not in verdict


def test_malformed_response_is_cannot_evaluate():
    verdict = evaluator.evaluate_bundle(
        _bundle(),
        config=_config(),
        http_post=lambda *_args: {"choices": [{"message": {"content": "not-json"}}]},
    )

    assert verdict["valid"] is False
    assert verdict["actionable"] is False
    assert verdict["blocking_uncertainties"] == ["evaluator_error:malformed_response"]
    assert "decision" not in verdict


def test_response_decoder_exception_is_cannot_evaluate():
    class BrokenResponse:
        @staticmethod
        def json():
            raise RuntimeError("decoder failure")

    verdict = evaluator.evaluate_bundle(
        _bundle(),
        config=_config(),
        http_post=lambda *_args: BrokenResponse(),
    )

    assert verdict["blocking_uncertainties"] == ["evaluator_error:malformed_response"]


def test_extra_policy_decision_field_is_rejected():
    model_output = {**_valid_verdict(), "decision": "approve"}
    verdict = evaluator.evaluate_bundle(
        _bundle(),
        config=_config(),
        http_post=lambda *_args: {"choices": [{"message": {"content": model_output}}]},
    )

    assert verdict["blocking_uncertainties"] == ["evaluator_error:malformed_response"]
    assert "decision" not in verdict


def test_transport_error_and_timeout_are_non_approval():
    def fail(*_args):
        raise RuntimeError("external response text must not escape into policy")

    failed = evaluator.evaluate_bundle(_bundle(), config=_config(), http_post=fail)
    timed_out = evaluator.evaluate_bundle(
        _bundle(),
        config=_config(),
        http_post=lambda *_args: (_ for _ in ()).throw(TimeoutError()),
    )

    assert failed["blocking_uncertainties"] == ["evaluator_error:request_failed"]
    assert timed_out["blocking_uncertainties"] == ["evaluator_error:timeout"]


def test_model_call_has_no_shell_or_process_execution_surface():
    source = inspect.getsource(evaluator)

    assert "import subprocess" not in source
    assert "os.system" not in source
    assert "shell=True" not in source
