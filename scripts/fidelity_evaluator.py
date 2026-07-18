#!/usr/bin/env python3
"""Fail-closed frontier-model reviewer for one immutable fidelity bundle.

The reviewer is advisory: it cannot alter evidence, issue policy decisions, or
write certification state.  Model traffic is sent only as a structured HTTP
request to the explicitly configured OpenAI-compatible endpoint.
"""
from __future__ import annotations

import copy
import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Callable, NamedTuple


ALLOWED_BOUNDARIES = frozenset({
    "no_counterfactual_signal",
    "signal_not_emitted",
    "expected_gate_block",
    "order_not_sent",
    "broker_not_filled",
    "fill_not_reconciled",
    "fidelity_failed",
    "unknown",
})
ALLOWED_CONFIDENCE = frozenset({"high", "medium", "low", "none"})
VERDICT_KEYS = frozenset({
    "valid",
    "actionable",
    "boundary",
    "root_cause",
    "cited_evidence",
    "blocking_uncertainties",
    "confidence",
})


class EvalConfig(NamedTuple):
    """Explicit evaluator connection settings; no real-model defaults exist."""

    model_id: str
    base_url: str
    api_key: str
    timeout_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> "EvalConfig":
        return cls(
            model_id=os.getenv("FIDELITY_EVAL_MODEL", "").strip(),
            base_url=os.getenv("FIDELITY_EVAL_BASE_URL", "").strip(),
            api_key=os.getenv("FIDELITY_EVAL_API_KEY", "").strip(),
        )

    @property
    def configured(self) -> bool:
        return bool(self.model_id and self.base_url and self.api_key)


HttpPost = Callable[[str, dict[str, Any], dict[str, str], float], Any]


def _cannot_evaluate(reason: str) -> dict[str, Any]:
    return {
        "valid": False,
        "actionable": False,
        "boundary": "unknown",
        "root_cause": "",
        "cited_evidence": [],
        "blocking_uncertainties": [reason],
        "confidence": "none",
    }


def _default_http_post(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_seconds: float,
) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(body, separators=(",", ":")).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return response.read()


def _request_body(bundle: dict[str, Any], config: EvalConfig) -> dict[str, Any]:
    boundaries = ", ".join(sorted(ALLOWED_BOUNDARIES))
    system_prompt = (
        "You review one immutable execution-fidelity evidence bundle. Return one JSON object "
        "and no prose or markdown. Reject expected behavior and insufficient evidence. Identify "
        "the broken pipeline boundary and likely root cause, decide whether a fix is feasible and "
        "bounded, cite only evidence-key paths that exist in the supplied bundle, and list every "
        "blocking uncertainty. Never change or reclassify category or confidence in the bundle. "
        "The response must contain exactly these keys: valid (boolean), actionable (boolean), "
        f"boundary (one of: {boundaries}), root_cause (string), cited_evidence (array of strings), "
        "blocking_uncertainties (array of strings), confidence (high, medium, low, or none). "
        "valid must be false for expected behavior or insufficient evidence; actionable must be "
        "false unless the proposed repair is both feasible and bounded."
    )
    return {
        "model": config.model_id,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "instruction": "Review exactly this immutable bundle without rewriting it.",
                        "bundle": copy.deepcopy(bundle),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            },
        ],
    }


def _decode_json_response(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        decoded = response
    elif hasattr(response, "json"):
        decoded = response.json()
    else:
        raw = response.read() if hasattr(response, "read") else response
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if not isinstance(raw, str):
            raise ValueError("response is not JSON data")
        decoded = json.loads(raw)

    if not isinstance(decoded, dict):
        raise ValueError("response root is not an object")
    choices = decoded.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("response has no choices")
    first = choices[0]
    if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
        raise ValueError("response message is malformed")
    content = first["message"].get("content")
    if isinstance(content, str):
        content = json.loads(content)
    if not isinstance(content, dict):
        raise ValueError("response content is not an object")
    return content


def _citation_root(citation: str) -> str:
    normalized = citation.strip()
    if normalized.startswith("$."):
        normalized = normalized[2:]
    elif normalized.startswith("/"):
        normalized = normalized[1:]
        return normalized.split("/", 1)[0]
    return normalized.split(".", 1)[0].split("[", 1)[0]


def _validated_verdict(candidate: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    if set(candidate) != VERDICT_KEYS:
        raise ValueError("verdict keys do not match strict schema")
    if type(candidate["valid"]) is not bool or type(candidate["actionable"]) is not bool:
        raise ValueError("valid and actionable must be booleans")
    if candidate["boundary"] not in ALLOWED_BOUNDARIES:
        raise ValueError("unknown boundary")
    if not isinstance(candidate["root_cause"], str):
        raise ValueError("root_cause must be a string")
    for key in ("cited_evidence", "blocking_uncertainties"):
        value = candidate[key]
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ValueError(f"{key} must be an array of non-empty strings")
    if candidate["confidence"] not in ALLOWED_CONFIDENCE:
        raise ValueError("unknown verdict confidence")
    if any(_citation_root(citation) not in bundle for citation in candidate["cited_evidence"]):
        raise ValueError("citation does not name a bundle key")
    return {key: copy.deepcopy(candidate[key]) for key in VERDICT_KEYS}


def _request_error_reason(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "evaluator_error:timeout"
    if isinstance(exc, urllib.error.HTTPError):
        return f"evaluator_error:http_{exc.code}"
    return "evaluator_error:request_failed"


def evaluate_bundle(
    bundle: dict,
    *,
    config: EvalConfig | None = None,
    http_post: HttpPost | None = None,
) -> dict:
    """Review one bundle and return a strict verdict that can never imply approval."""
    resolved_config = config if config is not None else EvalConfig.from_env()
    if not isinstance(resolved_config, EvalConfig) or not resolved_config.configured:
        return _cannot_evaluate("evaluator_unconfigured")
    if not isinstance(bundle, dict):
        return _cannot_evaluate("evaluator_error:malformed_bundle")

    post = http_post or _default_http_post
    try:
        response = post(
            resolved_config.base_url,
            _request_body(bundle, resolved_config),
            {
                "Authorization": f"Bearer {resolved_config.api_key}",
                "Content-Type": "application/json",
            },
            resolved_config.timeout_seconds,
        )
    except Exception as exc:  # Every transport failure is an explicit non-approval.
        return _cannot_evaluate(_request_error_reason(exc))

    try:
        return _validated_verdict(_decode_json_response(response), bundle)
    except Exception:  # Decoder/client oddities are malformed output, never approval.
        return _cannot_evaluate("evaluator_error:malformed_response")


__all__ = ["ALLOWED_BOUNDARIES", "EvalConfig", "evaluate_bundle"]
