#!/usr/bin/env python3
"""Bounded monitoring-only responder, containment, and DoraX control-plane seam.

This is intentionally a composition boundary, not an action adapter.  It
keeps durable incident projection, deterministic containment, lease
coordination, and optional DoraX failover on the existing incident contracts.
Every returned record states ``would_execute=False``.

The single explicit pause source is the host-local kill-switch file named by
``RALPH_RESPONDER_HOST_KILL_SWITCH``.  The former owner-signed Buzz pause and
trusted Buzz intake were removed with the Buzz relay retirement (#2121).
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from incident_containment_watchdog import WouldContainDecision, run as run_containment
from incident_dorax_failover import (
    DORAX_OWNER_ID,
    DoraXEscalationRequest,
    DoraXFailoverEvidence,
    coordinate_dorax_failover,
)
from incident_lease import IncidentLeaseCoordinator

ACTIVATION_MODE = "monitoring_only"
MAX_CONFIG_BYTES = 16_384
_REQUIRED_CONFIG = frozenset({
    "RALPH_RESPONDER_PUBKEY",
    "RALPH_DORAX_PUBKEY",
    "RALPH_RESPONDER_HOST_KILL_SWITCH",
})
# Keys that only bound the retired Buzz intake/owner-pause (#2121).  Existing
# host config files still carry them, so they are accepted and ignored (never
# required, never surfaced); any other unknown key is still rejected.
_RETIRED_CONFIG = frozenset({
    "RALPH_ALERT_AUTHOR_PUBKEY",
    "RALPH_OWNER_PUBKEY",
})
_HEX = frozenset("0123456789abcdef")


class ControlPlaneConfigurationError(ValueError):
    """The host-local responder identity or kill-switch contract is unsafe."""


class ControlPlaneStateError(RuntimeError):
    """A required external state is absent or has an invalid bounded shape."""


@dataclass(frozen=True)
class ControlPlaneConfig:
    responder_pubkey: str
    dorax_pubkey: str
    host_kill_switch: str


@dataclass(frozen=True)
class PauseState:
    """Model-remediation pause derived solely from the host kill-switch file."""

    host_paused: bool
    host_state: str

    @property
    def model_remediation_paused(self) -> bool:
        return self.host_paused

    def as_dict(self) -> dict[str, Any]:
        return {
            "host_paused": self.host_paused,
            "host_state": self.host_state,
            "model_remediation_paused": self.model_remediation_paused,
            "would_execute": False,
        }


@dataclass(frozen=True)
class ControlPlaneEvidence:
    activation_mode: str
    containment: tuple[WouldContainDecision, ...]
    pause: PauseState
    provider_available: bool | None
    provider_state: str
    responder_cycles: tuple[Any, ...]
    would_execute: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "activation_mode": self.activation_mode,
            "containment": {
                "decisions": [decision.as_evidence() for decision in self.containment],
                "projection": "deterministic_monitoring_only",
                "would_execute": False,
            },
            "pause": self.pause.as_dict(),
            "provider_available": self.provider_available,
            "provider_state": self.provider_state,
            "responder_cycles": [cycle.as_dict() for cycle in self.responder_cycles],
            "would_execute": False,
        }


def _valid_pubkey(value: Any) -> bool:
    return type(value) is str and len(value) == 64 and all(char in _HEX for char in value)


def _read_private_file(path: str, maximum: int = MAX_CONFIG_BYTES) -> str:
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ControlPlaneConfigurationError("control-plane path must be absolute")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ControlPlaneConfigurationError("control-plane file is unreadable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ControlPlaneConfigurationError("control-plane file must be an owner-only regular file")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    if not raw or len(raw) > maximum:
        raise ControlPlaneConfigurationError("control-plane file is empty or exceeds bound")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ControlPlaneConfigurationError("control-plane file is not UTF-8") from exc


def load_control_plane_config(environ: Mapping[str, str] | None = None) -> ControlPlaneConfig:
    """Load exact identities only from a dedicated mode-0600 host-local file."""
    environment = os.environ if environ is None else environ
    path = environment.get("RALPH_INCIDENT_CONTROL_ENV", "")
    raw = _read_private_file(path)
    values: dict[str, str] = {}
    seen: set[str] = set()
    for line in raw.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ControlPlaneConfigurationError("control-plane config is malformed")
        key, value = line.split("=", 1)
        if key in seen:
            raise ControlPlaneConfigurationError("control-plane config is incomplete or over-permissive")
        seen.add(key)
        if key in _RETIRED_CONFIG:
            continue
        if key not in _REQUIRED_CONFIG or not value.strip():
            raise ControlPlaneConfigurationError("control-plane config is incomplete or over-permissive")
        values[key] = value.strip()
    if set(values) != _REQUIRED_CONFIG:
        raise ControlPlaneConfigurationError("control-plane config is incomplete or over-permissive")
    responder = values["RALPH_RESPONDER_PUBKEY"]
    dorax = values["RALPH_DORAX_PUBKEY"]
    if not all(_valid_pubkey(key) for key in (responder, dorax)):
        raise ControlPlaneConfigurationError("control-plane public key is invalid")
    if responder == dorax:
        raise ControlPlaneConfigurationError("control-plane identities must be distinct")
    return ControlPlaneConfig(responder, dorax, values["RALPH_RESPONDER_HOST_KILL_SWITCH"])


def _host_pause(path: str) -> tuple[bool, str]:
    """Fail closed for model remediation when local switch state is missing."""
    try:
        value = _read_private_file(path, maximum=64)
    except ControlPlaneConfigurationError:
        return True, "host_kill_switch_unavailable"
    # Exact match only: this file is the sole pause source (#2121), so no
    # whitespace normalisation beyond one optional trailing newline.
    if value in ("resume", "resume\n"):
        return False, "host_resumed"
    if value in ("pause", "pause\n"):
        return True, "host_paused"
    return True, "host_kill_switch_invalid"


class MonitoringControlPlane:
    """Runtime seam whose only side effects are existing containment and lease evidence."""

    def __init__(self, connection_factory: Callable[[], Any], config: ControlPlaneConfig):
        self._connection_factory = connection_factory
        self._config = config

    def coordinate_dorax(
        self,
        request: DoraXEscalationRequest,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> DoraXFailoverEvidence:
        """Bind configured exact identities before the existing inert failover contract."""
        if type(request) is not DoraXEscalationRequest:
            return DoraXFailoverEvidence(
                ACTIVATION_MODE, DORAX_OWNER_ID, None, None, None, None, None,
                False, False, None, None, None, False, "invalid_escalation_request", None,
            )
        bound = request.bind_trusted_identities(
            self._config.responder_pubkey,
            self._config.dorax_pubkey,
        )
        return coordinate_dorax_failover(IncidentLeaseCoordinator(self._connection_factory), bound, clock=clock)

    def run(
        self,
        *,
        run_responder: Callable[[Callable[[], Any], int, int], list[Any]],
        limit: int,
        ttl_seconds: int,
        provider_available: bool | None,
    ) -> ControlPlaneEvidence:
        """Keep evidence/containment live even when paused or unavailable.

        The host kill-switch file is the sole pause source and fails closed:
        missing, unsafe, oversize, or anything but exactly ``resume`` keeps
        model remediation paused.  Containment and responder lease evidence
        still run every cycle.
        """
        host_paused, host_state = _host_pause(self._config.host_kill_switch)
        pause = PauseState(host_paused, host_state)
        # Containment is deliberately evaluated before responder lease/evidence;
        # it never calls a provider, model, or action adapter.
        containment = tuple(run_containment(self._connection_factory, limit))
        cycles = tuple(run_responder(self._connection_factory, limit, ttl_seconds))
        provider_state = (
            "provider_available" if provider_available is True else
            "provider_unavailable" if provider_available is False else "provider_unknown"
        )
        return ControlPlaneEvidence(
            ACTIVATION_MODE, containment, pause, provider_available,
            provider_state, cycles,
        )


def render_evidence(evidence: ControlPlaneEvidence) -> str:
    """Render bounded, secret-free journal evidence."""
    result = evidence.as_dict()
    result["generated_at"] = datetime.now(timezone.utc).isoformat()
    encoded = json.dumps(result, allow_nan=False, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > 1_000_000:
        raise ControlPlaneStateError("control-plane evidence exceeds bound")
    return encoded
