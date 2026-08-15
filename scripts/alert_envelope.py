#!/usr/bin/env python3
"""Canonical machine-readable envelope for Ralph monitoring alerts."""
from __future__ import annotations

import argparse
import json
import socket
import re
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 1
MONITORING_MODE = "monitoring_only"
UNKNOWN_REMEDIATION_CLASS = "unknown"
UNKNOWN_SCOPE = {"kind": "unknown"}
SENSITIVE_KEY_PARTS = (
    "authorization",
    "cookie",
    "passwd",
    "password",
    "token",
    "api_key",
    "apikey",
    "secret",
    "bearer",
)

ISO8601_WITH_TIMEZONE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)

REQUIRED_FIELDS = {
    "schema_version",
    "alert_event_id",
    "alert_type",
    "subject_id",
    "severity",
    "source",
    "host",
    "detected_at",
    "remediation_class",
    "affected_scope",
    "dedup_key",
    "mode",
    "details",
}


def _scrub_details(value: Any) -> Any:
    if isinstance(value, dict):
        scrubbed: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(part in normalized for part in SENSITIVE_KEY_PARTS):
                scrubbed[str(key)] = "[redacted]"
            else:
                scrubbed[str(key)] = _scrub_details(item)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_details(item) for item in value]
    return value


def build_alert_envelope(
    *,
    alert_type: str,
    subject_id: str,
    severity: str,
    source: str,
    details: dict[str, Any] | None = None,
    alert_event_id: str | None = None,
    host: str | None = None,
    detected_at: str | None = None,
    remediation_class: str = UNKNOWN_REMEDIATION_CLASS,
    affected_scope: dict[str, Any] | None = None,
    dedup_key: str | None = None,
) -> dict[str, Any]:
    """Build and validate a monitoring-only v1 alert envelope."""
    envelope = {
        "schema_version": SCHEMA_VERSION,
        "alert_event_id": alert_event_id or str(uuid.uuid4()),
        "alert_type": alert_type,
        "subject_id": subject_id,
        "severity": severity.strip().upper(),
        "source": source,
        "host": host or socket.gethostname(),
        "detected_at": detected_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "remediation_class": remediation_class,
        "affected_scope": dict(affected_scope or UNKNOWN_SCOPE),
        "dedup_key": dedup_key or f"{alert_type}:{subject_id}",
        "mode": MONITORING_MODE,
        "details": _scrub_details(dict(details or {})),
    }
    validate_alert_envelope(envelope)
    return envelope


def parse_alert_timestamp(raw: str) -> datetime:
    """Parse the canonical detected_at representation as a UTC-aware datetime."""
    if not ISO8601_WITH_TIMEZONE.fullmatch(raw):
        raise ValueError("alert envelope detected_at must be ISO-8601 with a timezone")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("alert envelope detected_at must be ISO-8601 with a timezone") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("alert envelope detected_at must be ISO-8601 with a timezone")
    return parsed.astimezone(timezone.utc)


def validate_alert_envelope(envelope: dict[str, Any]) -> datetime:
    """Reject malformed or action-capable envelopes at the notification boundary."""
    missing = REQUIRED_FIELDS - envelope.keys()
    if missing:
        raise ValueError(f"alert envelope missing fields: {', '.join(sorted(missing))}")
    if envelope["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"unsupported alert envelope schema_version: {envelope['schema_version']!r}")
    if envelope["mode"] != MONITORING_MODE:
        raise ValueError("alert envelope mode must be monitoring_only")
    for field in (
        "alert_type",
        "subject_id",
        "severity",
        "source",
        "host",
        "detected_at",
        "remediation_class",
        "dedup_key",
    ):
        if not isinstance(envelope[field], str) or not envelope[field].strip():
            raise ValueError(f"alert envelope {field} must be a non-empty string")
    try:
        uuid.UUID(envelope["alert_event_id"])
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("alert envelope alert_event_id must be a UUID") from exc
    detected_at = parse_alert_timestamp(envelope["detected_at"])
    if not isinstance(envelope["affected_scope"], dict) or not envelope["affected_scope"].get("kind"):
        raise ValueError("alert envelope affected_scope must be an object with kind")
    if not isinstance(envelope["details"], dict):
        raise ValueError("alert envelope details must be an object")
    return detected_at


def sanitize_and_parse_alert_envelope(envelope: dict[str, Any]) -> tuple[dict[str, Any], datetime]:
    """Validate once, redact details, and retain the parsed occurrence time."""
    detected_at = validate_alert_envelope(envelope)
    sanitized = dict(envelope)
    sanitized["details"] = _scrub_details(envelope["details"])
    return sanitized, detected_at


def sanitize_alert_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Return a validated envelope with recursive secret redaction applied."""
    sanitized, _ = sanitize_and_parse_alert_envelope(envelope)
    return sanitized


def serialize_alert_envelope(envelope: dict[str, Any]) -> str:
    return json.dumps(sanitize_alert_envelope(envelope), sort_keys=True, separators=(",", ":"))


def parse_alert_envelope(raw: str) -> dict[str, Any]:
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("alert envelope must be a JSON object")
    return sanitize_alert_envelope(parsed)


def _parse_object(raw: str | None, field: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{field} must be a JSON object")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a Ralph v1 monitoring alert envelope")
    parser.add_argument("--sanitize", action="store_true")
    parser.add_argument("--envelope")
    parser.add_argument("--type", dest="alert_type")
    parser.add_argument("--subject", dest="subject_id")
    parser.add_argument("--severity")
    parser.add_argument("--source")
    parser.add_argument("--details")
    parser.add_argument("--event-id")
    parser.add_argument("--host")
    parser.add_argument("--detected-at")
    parser.add_argument("--remediation-class", default=UNKNOWN_REMEDIATION_CLASS)
    parser.add_argument("--affected-scope")
    parser.add_argument("--dedup-key")
    args = parser.parse_args(argv)
    try:
        if args.sanitize:
            if not args.envelope:
                parser.error("--sanitize requires --envelope")
            print(serialize_alert_envelope(parse_alert_envelope(args.envelope)))
            return 0
        if not all((args.alert_type, args.subject_id, args.severity, args.source)):
            parser.error("--type, --subject, --severity, and --source are required")
        envelope = build_alert_envelope(
            alert_type=args.alert_type,
            subject_id=args.subject_id,
            severity=args.severity,
            source=args.source,
            details=_parse_object(args.details, "details"),
            alert_event_id=args.event_id,
            host=args.host,
            detected_at=args.detected_at,
            remediation_class=args.remediation_class,
            affected_scope=_parse_object(args.affected_scope, "affected_scope"),
            dedup_key=args.dedup_key,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        parser.error(str(exc))
    print(serialize_alert_envelope(envelope))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
