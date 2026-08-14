"""Pure monitoring-only boundary for one trusted normalized Buzz event."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from alert_envelope import sanitize_and_parse_alert_envelope, serialize_alert_envelope
from incident_observer import AlertFire, IntakeReport

_HEX_PUBKEY = re.compile(r"^[0-9a-f]{64}$")
MARKER_PREFIX = "`RALPH_ALERT_ENVELOPE_V1 "
MAX_EVENT_FIELDS = 16
MAX_CONTENT_BYTES = 65_536
MAX_MARKER_BYTES = 16_384
MAX_DURABLE_ENVELOPE_BYTES = 16_384


@dataclass(frozen=True)
class BuzzIntakeEvidence:
    """Bounded, non-secret evidence for an accepted monitoring-only event."""

    buzz_event_id: str
    buzz_pubkey: str
    alert_event_id: str
    alert_fire_id: int
    activation_mode: str = "monitoring_only"
    would_execute: bool = False


@dataclass(frozen=True)
class BuzzIntakeResult:
    """Immutable result of validating and optionally correlating one event."""

    status: str
    reason: str
    evidence: BuzzIntakeEvidence | None = None


class BuzzIntakeContractError(RuntimeError):
    """The immediate-intake seam violated its exact one-fire contract."""

    def __init__(self) -> None:
        super().__init__("immediate intake must return one successful IntakeReport")


DurableFireLookup = Callable[[str], AlertFire | None]
ImmediateIntake = Callable[[AlertFire], IntakeReport]


def _is_successful_immediate_intake(report: Any) -> bool:
    """Require the exact one-fire success report from the runner seam."""
    return (
        type(report) is IntakeReport
        and type(report.scanned_count) is int
        and report.scanned_count == 1
        and type(report.accepted_count) is int
        and report.accepted_count == 1
        and type(report.legacy_unprocessable_count) is int
        and report.legacy_unprocessable_count == 0
        and type(report.invalid_envelope_count) is int
        and report.invalid_envelope_count == 0
    )


def _has_credible_durable_metadata(fire: AlertFire) -> bool:
    """Validate the persisted-row identity before admitting it to intake."""
    if type(fire.fire_id) is not int or fire.fire_id <= 0 or not isinstance(fire.fired_at, datetime):
        return False
    try:
        return fire.fired_at.tzinfo is not None and fire.fired_at.utcoffset() is not None
    except Exception:
        return False


def _rejected(reason: str) -> BuzzIntakeResult:
    return BuzzIntakeResult(status="rejected", reason=reason)


def _is_canonical_pubkey(value: Any) -> bool:
    return isinstance(value, str) and _HEX_PUBKEY.fullmatch(value) is not None


def _trusted_author_set(trusted_authors: Any) -> frozenset[str] | None:
    if isinstance(trusted_authors, (str, bytes)) or not isinstance(trusted_authors, Collection):
        return None
    try:
        authors = frozenset(trusted_authors)
    except Exception:
        return None
    if not authors or any(not _is_canonical_pubkey(author) for author in authors):
        return None
    return authors


def _event_identity(event: Any) -> tuple[str, str, str] | None:
    if not isinstance(event, Mapping):
        return None
    try:
        if len(event) > MAX_EVENT_FIELDS:
            return None
        event_id = event["id"]
        pubkey = event["pubkey"]
        created_at = event["created_at"]
        kind = event["kind"]
        content = event["content"]
    except Exception:
        return None
    if (
        not _is_canonical_pubkey(event_id)
        or not _is_canonical_pubkey(pubkey)
        or isinstance(created_at, bool)
        or not isinstance(created_at, int)
        or isinstance(kind, bool)
        or not isinstance(kind, int)
        or kind != 9
        or not isinstance(content, str)
    ):
        return None
    try:
        if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
            return None
    except UnicodeEncodeError:
        return None
    return event_id, pubkey, content


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _canonical_marker(content: str) -> tuple[str, dict[str, Any]] | None:
    """Extract the one final canonical marker without inspecting human prose."""
    if content.count(MARKER_PREFIX) != 1:
        return None
    suffix = content[content.index(MARKER_PREFIX) + len(MARKER_PREFIX) :]
    if not suffix.endswith("`"):
        return None
    raw = suffix[:-1]
    try:
        if not raw or len(raw.encode("utf-8")) > MAX_MARKER_BYTES:
            return None
        envelope = json.loads(raw, parse_constant=_reject_json_constant)
    except (UnicodeEncodeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(envelope, dict):
        return None
    try:
        canonical = serialize_alert_envelope(envelope)
    except (TypeError, ValueError, OverflowError):
        return None
    if raw != canonical:
        return None
    return canonical, envelope


def _canonical_durable_envelope(payload: Any) -> str | None:
    if isinstance(payload, str):
        try:
            if len(payload.encode("utf-8")) > MAX_DURABLE_ENVELOPE_BYTES:
                return None
            payload = json.loads(payload, parse_constant=_reject_json_constant)
        except (UnicodeEncodeError, ValueError, json.JSONDecodeError):
            return None
    if not isinstance(payload, dict):
        return None
    try:
        sanitized, _occurred_at = sanitize_and_parse_alert_envelope(payload)
        canonical = serialize_alert_envelope(sanitized)
    except (TypeError, ValueError, OverflowError):
        return None
    if len(canonical.encode("utf-8")) > MAX_DURABLE_ENVELOPE_BYTES:
        return None
    return canonical


def intake_trusted_buzz_event(
    event: Any,
    *,
    trusted_authors: Collection[str],
    lookup_fire: DurableFireLookup,
    intake_immediately: ImmediateIntake,
) -> BuzzIntakeResult:
    """Validate, correlate, and immediately ingest one trusted Buzz delivery.

    The callbacks are deliberately the only capabilities supplied: lookup must
    return an already-persisted ``AlertFire``, and intake receives that exact
    object only after all validation and canonical correlation succeeds.
    """
    authors = _trusted_author_set(trusted_authors)
    if authors is None:
        return _rejected("invalid_trusted_authors")
    identity = _event_identity(event)
    if identity is None:
        return _rejected("invalid_event")
    buzz_event_id, pubkey, content = identity
    if pubkey not in authors:
        return _rejected("untrusted_author")
    marker = _canonical_marker(content)
    if marker is None:
        return _rejected("invalid_marker")
    buzz_canonical, buzz_envelope = marker
    alert_event_id = buzz_envelope["alert_event_id"]
    fire = lookup_fire(alert_event_id)
    if fire is None:
        return _rejected("missing_durable_fire")
    if type(fire) is not AlertFire or not _has_credible_durable_metadata(fire):
        return _rejected("invalid_durable_fire")
    durable_canonical = _canonical_durable_envelope(fire.payload)
    if durable_canonical is None:
        return _rejected("invalid_durable_payload")
    try:
        durable_event_id = json.loads(durable_canonical)["alert_event_id"]
    except (KeyError, TypeError, json.JSONDecodeError):
        return _rejected("invalid_durable_payload")
    if durable_event_id != alert_event_id:
        return _rejected("durable_event_id_mismatch")
    if durable_canonical != buzz_canonical:
        return _rejected("durable_envelope_mismatch")
    intake_report = intake_immediately(fire)
    if not _is_successful_immediate_intake(intake_report):
        raise BuzzIntakeContractError()
    return BuzzIntakeResult(
        status="accepted",
        reason="accepted",
        evidence=BuzzIntakeEvidence(
            buzz_event_id=buzz_event_id,
            buzz_pubkey=pubkey,
            alert_event_id=alert_event_id,
            alert_fire_id=fire.fire_id,
        ),
    )
