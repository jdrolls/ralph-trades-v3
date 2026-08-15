from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))

from alert_envelope import (  # noqa: E402
    build_alert_envelope,
    parse_alert_envelope,
    serialize_alert_envelope,
    validate_alert_envelope,
)


def test_builds_monitoring_only_envelope_with_safe_defaults():
    envelope = build_alert_envelope(
        alert_type="stale_tick",
        subject_id="MNQ",
        severity="critical",
        source="live-executor",
        details={"age_seconds": 91},
        alert_event_id="00000000-0000-4000-8000-000000000001",
        host="ralph-live",
        detected_at="2026-08-13T21:00:00Z",
    )

    assert envelope == {
        "schema_version": 1,
        "alert_event_id": "00000000-0000-4000-8000-000000000001",
        "alert_type": "stale_tick",
        "subject_id": "MNQ",
        "severity": "CRITICAL",
        "source": "live-executor",
        "host": "ralph-live",
        "detected_at": "2026-08-13T21:00:00Z",
        "remediation_class": "unknown",
        "affected_scope": {"kind": "unknown"},
        "dedup_key": "stale_tick:MNQ",
        "mode": "monitoring_only",
        "details": {"age_seconds": 91},
    }


def test_round_trip_is_canonical_and_preserves_details():
    envelope = build_alert_envelope(
        alert_type="copier",
        subject_id="seat-1",
        severity="WARNING",
        source="watchdog",
        details={"schema_version": 99, "nested": {"armed": False}},
    )

    raw = serialize_alert_envelope(envelope)

    assert raw == json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    assert parse_alert_envelope(raw) == envelope
    assert envelope["schema_version"] == 1
    assert envelope["details"]["schema_version"] == 99


def test_scrubs_sensitive_detail_keys_recursively():
    envelope = build_alert_envelope(
        alert_type="auth_failure",
        subject_id="service",
        severity="CRITICAL",
        source="watchdog",
        details={
            "token": "top-secret",
            "nested": {"API_KEY": "also-secret", "safe": "kept"},
            "items": [{"password": "hidden"}],
        },
    )

    assert envelope["details"] == {
        "token": "[redacted]",
        "nested": {"API_KEY": "[redacted]", "safe": "kept"},
        "items": [{"password": "[redacted]"}],
    }


@pytest.mark.parametrize(
    "detected_at",
    [
        "2026-08-13T21:00:00",
        "2026-08-13 21:00:00Z",
        "2026-08-13T21:00:00+0000",
        "not-a-timestamp",
    ],
)
def test_rejects_detected_at_without_canonical_iso8601_timezone(detected_at):
    envelope = build_alert_envelope(
        alert_type="stale_tick",
        subject_id="MNQ",
        severity="CRITICAL",
        source="watchdog",
    )
    envelope["detected_at"] = detected_at

    with pytest.raises(ValueError, match="ISO-8601 with a timezone"):
        validate_alert_envelope(envelope)


def test_rejects_action_capable_or_invalid_envelopes():
    envelope = build_alert_envelope(
        alert_type="close_failed",
        subject_id="account",
        severity="CRITICAL",
        source="live-executor",
    )
    envelope["mode"] = "execute"
    with pytest.raises(ValueError, match="monitoring_only"):
        serialize_alert_envelope(envelope)

    envelope["mode"] = "monitoring_only"
    envelope["alert_event_id"] = "not-a-uuid"
    with pytest.raises(ValueError, match="UUID"):
        serialize_alert_envelope(envelope)
