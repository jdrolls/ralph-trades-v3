#!/usr/bin/env python3
"""Bounded monitoring-only responder, containment, and DoraX control-plane seam.

This is intentionally a composition boundary, not an action adapter.  It
keeps trusted intake, durable incident projection, deterministic containment,
lease coordination, and optional DoraX failover on the existing incident
contracts.  Every returned record states ``would_execute=False``.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from uuid import UUID
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from incident_buzz_consumer import (
    BuzzConsumerConfig,
    BuzzConsumerReport,
    BuzzRelayUnavailableError,
    _page,
)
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
MAX_PAUSE_EVENTS = 100
_PAUSE = "RALPH_RESPONDER_PAUSE_V1"
_RESUME = "RALPH_RESPONDER_RESUME_V1"
_REQUIRED_CONFIG = frozenset({
    "RALPH_RESPONDER_PUBKEY",
    "RALPH_ALERT_AUTHOR_PUBKEY",
    "RALPH_DORAX_PUBKEY",
    "RALPH_OWNER_PUBKEY",
    "RALPH_RESPONDER_HOST_KILL_SWITCH",
})
_HEX = frozenset("0123456789abcdef")


class ControlPlaneConfigurationError(ValueError):
    """The host-local responder identity or kill-switch contract is unsafe."""


class ControlPlaneStateError(RuntimeError):
    """A required external state is absent or has an invalid bounded shape."""


@dataclass(frozen=True)
class ControlPlaneConfig:
    responder_pubkey: str
    alert_author_pubkey: str
    dorax_pubkey: str
    owner_pubkey: str
    host_kill_switch: str


@dataclass(frozen=True)
class PauseState:
    owner_paused: bool
    host_paused: bool
    owner_state: str
    host_state: str

    @property
    def model_remediation_paused(self) -> bool:
        return self.owner_paused or self.host_paused

    def as_dict(self) -> dict[str, Any]:
        return {
            "host_paused": self.host_paused,
            "host_state": self.host_state,
            "model_remediation_paused": self.model_remediation_paused,
            "owner_paused": self.owner_paused,
            "owner_state": self.owner_state,
            "would_execute": False,
        }


@dataclass(frozen=True)
class ControlPlaneEvidence:
    activation_mode: str
    buzz: BuzzConsumerReport
    containment: tuple[WouldContainDecision, ...]
    pause: PauseState
    provider_available: bool | None
    provider_state: str
    responder_cycles: tuple[Any, ...]
    would_execute: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "activation_mode": self.activation_mode,
            "buzz": {
                "accepted_count": self.buzz.accepted_count,
                "events_seen": self.buzz.events_seen,
                "pages": self.buzz.pages,
                "rejected_count": self.buzz.rejected_count,
                "state": self.buzz.state,
                "would_execute": False,
            },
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
    for line in raw.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ControlPlaneConfigurationError("control-plane config is malformed")
        key, value = line.split("=", 1)
        if key not in _REQUIRED_CONFIG or key in values or not value.strip():
            raise ControlPlaneConfigurationError("control-plane config is incomplete or over-permissive")
        values[key] = value.strip()
    if set(values) != _REQUIRED_CONFIG:
        raise ControlPlaneConfigurationError("control-plane config is incomplete or over-permissive")
    responder = values["RALPH_RESPONDER_PUBKEY"]
    alert_author = values["RALPH_ALERT_AUTHOR_PUBKEY"]
    dorax = values["RALPH_DORAX_PUBKEY"]
    owner = values["RALPH_OWNER_PUBKEY"]
    if not all(_valid_pubkey(key) for key in (responder, alert_author, dorax, owner)):
        raise ControlPlaneConfigurationError("control-plane public key is invalid")
    if len({responder, alert_author, dorax, owner}) != 4:
        raise ControlPlaneConfigurationError("control-plane identities must be distinct")
    return ControlPlaneConfig(
        responder, alert_author, dorax, owner, values["RALPH_RESPONDER_HOST_KILL_SWITCH"],
    )


def _host_pause(path: str) -> tuple[bool, str]:
    """Fail closed for model remediation when local switch state is missing."""
    try:
        value = _read_private_file(path, maximum=64).strip()
    except ControlPlaneConfigurationError:
        return True, "host_kill_switch_unavailable"
    if value == "resume":
        return False, "host_resumed"
    if value == "pause":
        return True, "host_paused"
    return True, "host_kill_switch_invalid"


def _valid_channel(value: Any) -> bool:
    if type(value) is not str:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def owner_pause_state(events: Sequence[Any] | None, owner_pubkey: str, channel: str) -> tuple[bool, str]:
    """Select the latest exact owner kind-9 pause/resume command, fail closed."""
    if (
        not _valid_pubkey(owner_pubkey)
        or not _valid_channel(channel)
        or type(events) not in (tuple, list)
        or len(events) > MAX_PAUSE_EVENTS
    ):
        return True, "owner_pause_state_unavailable"
    selected: tuple[int, str, str] | None = None
    for event in events:
        if type(event) is not dict or frozenset(event) != {"id", "pubkey", "created_at", "kind", "tags", "content"}:
            continue
        event_id, author, created_at, kind, tags, content = (
            event["id"], event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]
        )
        if (
            not _valid_pubkey(event_id) or author != owner_pubkey
            or type(created_at) is not int or isinstance(created_at, bool)
            or kind != 9
            or type(tags) is not list or len(tags) != 1
            or type(tags[0]) is not list or len(tags[0]) != 2
            or tags[0][0] != "h" or tags[0][1] != channel
            or content not in (_PAUSE, _RESUME)
        ):
            continue
        candidate = (created_at, event_id, content)
        if selected is None or candidate[:2] > selected[:2]:
            selected = candidate
    if selected is None:
        return True, "owner_pause_state_missing"
    return selected[2] == _PAUSE, "owner_paused" if selected[2] == _PAUSE else "owner_resumed"


def read_owner_pause_state(config: BuzzConsumerConfig, owner_pubkey: str, *, now: Callable[[], float]) -> tuple[bool, str]:
    """Read one bounded Buzz page; unavailable transport pauses model work only."""
    if not _valid_channel(config.channel):
        return True, "owner_pause_state_unavailable"
    end = int(now())
    try:
        events = _page(config, since=end - 120, before=end + 1)
    except Exception:
        return True, "owner_pause_state_unavailable"
    return owner_pause_state(events, owner_pubkey, config.channel)


class MonitoringControlPlane:
    """Runtime seam whose only side effects are existing intake and lease evidence."""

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
        buzz_config: BuzzConsumerConfig | None,
        consume_buzz: Callable[[Callable[[], Any]], BuzzConsumerReport],
        run_responder: Callable[[Callable[[], Any], int, int], list[Any]],
        limit: int,
        ttl_seconds: int,
        provider_available: bool | None,
        now: Callable[[], float],
    ) -> ControlPlaneEvidence:
        """Keep intake/evidence/containment live even when paused or unavailable.

        A ``None`` buzz_config means trusted Buzz intake is retired for this
        host: the cycle skips intake, records the disabled state fail-closed,
        and still runs containment and responder lease evidence.  A relay
        transport failure degrades the cycle the same way instead of failing
        the monitoring unit — an external feed outage must not turn a
        monitoring-only responder into a per-cycle page storm (#1747).
        """
        if buzz_config is None:
            # No channel exists to carry owner commands, so no resume command
            # can be observed: keep the fail-closed paused evidence.
            owner_paused, owner_state = True, "buzz_intake_disabled"
            buzz = BuzzConsumerReport(state="disabled")
        else:
            if buzz_config.trusted_author != self._config.alert_author_pubkey:
                raise ControlPlaneStateError("alert-author Buzz trust binding mismatch")
            owner_paused, owner_state = read_owner_pause_state(buzz_config, self._config.owner_pubkey, now=now)
            buzz = BuzzConsumerReport(state="ok")
        host_paused, host_state = _host_pause(self._config.host_kill_switch)
        pause = PauseState(owner_paused, host_paused, owner_state, host_state)
        # Containment is deliberately evaluated before responder lease/evidence;
        # it never calls a provider, model, or action adapter.
        containment = tuple(run_containment(self._connection_factory, limit))
        if buzz_config is not None:
            try:
                buzz = consume_buzz(self._connection_factory)
            except BuzzRelayUnavailableError:
                # Relay outage (or unusable page): degrade, keep the cycle's
                # containment and responder work, and record it fail-closed.
                # Durable-correlation transport errors still escape loudly.
                buzz = BuzzConsumerReport(state="unavailable")
        cycles = tuple(run_responder(self._connection_factory, limit, ttl_seconds))
        provider_state = (
            "provider_available" if provider_available is True else
            "provider_unavailable" if provider_available is False else "provider_unknown"
        )
        return ControlPlaneEvidence(
            ACTIVATION_MODE, buzz, containment, pause, provider_available,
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
