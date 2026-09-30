from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from uuid import UUID

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ninjatrader-console"))
import copier_native_capture_v1 as protocol
import collect_native_copier_preaction_capture as collector
from copier_observation_store import DurableCopierObservationStore
from record_computer_use import RecordingError


CONTEXT = collector.NativeCaptureContext(
    UUID("11111111-1111-1111-1111-111111111111"),
    UUID("22222222-2222-2222-2222-222222222222"),
    "observation-1617",
    UUID("33333333-3333-3333-3333-333333333333"),
    UUID("44444444-4444-4444-4444-444444444444"),
    protocol.COPIER_ID,
    "b" * 64, "c" * 64, "d" * 64,
)
IDENTITY = (11732, 3, "639263650860576173", 5899850)


def _request():
    return collector._canonical_request(IDENTITY, CONTEXT, 21, "a" * 32)


def _capture():
    request = _request()
    return {
        "protocol": protocol.PROTOCOL, "phase": "pre_action", "copier_id": protocol.COPIER_ID,
        "durable_intent_id": request["durable_intent_id"],
        "execution_claim_id": request["execution_claim_id"],
        "pre_action_observation_id": request["pre_action_observation_id"],
        "grant_id": request["grant_id"], "lease_id": request["lease_id"],
        "lease_generation": 21, "nonce": request["nonce"],
        "action_plan_digest": request["action_plan_digest"],
        "desired_topology_digest": request["desired_topology_digest"],
        "exclusion_attestation_digest": request["exclusion_attestation_digest"],
        "observer_key_id": "native-key-1617", "observer_id": "ralph-native-copier-observer",
        "observer_host": "nt-windows", "observer_session_id": "administrator-interactive-console",
        "native_pid": IDENTITY[0], "native_process_start_ticks": int(IDENTITY[2]),
        "native_root_hwnd": IDENTITY[3], "native_session_id": IDENTITY[1],
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "replay_id": "native-" + request["nonce"],
        "apex_assembly_sha256": protocol.APEX_ASSEMBLY_SHA256,
        "observer_addon_sha256": "a" * 64,
        "observer_addon_mvid": "11111111-2222-3333-4444-555555555555",
        "observer_source_sha256": "b" * 64,
        "activation_receipt_digest": "c" * 64,
        "status": "reserved_master_candidate", "inventory_stable": True,
        "target_master_present": True, "reserved_master_count": 1,
        "target_tab_selected": True, "filter_empty": True, "instrument_exact": True,
        "expected_source_count": 2, "row_count": 2, "row_source_set_exact": True,
        "follower_found": True, "follower_ratio_one": True,
        "follower_cross_off": True, "follower_copy_off": True,
        "source_roster_digest": "e" * 64, "authoritative_topology": False,
        "signature": "f" * 64,
    }


def test_request_contains_claim_scope_but_no_expected_roster_or_raw_names():
    request = _request()
    assert request["phase"] == "pre_action"
    assert request["copier_id"] == protocol.COPIER_ID
    assert "source_roster_digest" not in request
    assert "expected_source_count" not in request
    assert all("SimOther" not in str(value) and "ES 12-26" not in str(value)
               for value in request.values())
    assert request["nonce"] == "a" * 32
    with pytest.raises(collector.NativeCaptureCollectionError):
        collector._canonical_request(IDENTITY, CONTEXT, 21, "not-a-nonce")


def test_response_must_bind_exact_request_and_pinned_native_identity():
    request = _request()
    capture = protocol.sanitize_native_capture_for_database(_capture())
    collector._bind_to_request(capture, request, IDENTITY)
    changed = dict(capture, native_session_id=4)
    with pytest.raises(collector.NativeCaptureCollectionError, match="response_context"):
        collector._bind_to_request(changed, request, IDENTITY)


@pytest.mark.parametrize("failure_code", ["capture_not_ready", "signer_unavailable"])
def test_fixed_addon_refusal_is_sanitized_failure_and_never_persisted(failure_code):
    request = _request()
    refusal = {
        "protocol": protocol.PROTOCOL, "phase": "pre_action", "nonce": request["nonce"],
        "failure_code": failure_code, "authoritative_topology": False,
    }
    with pytest.raises(collector.NativeCaptureCollectionError, match=failure_code):
        collector._parse_response(json.dumps(refusal).encode(), request, IDENTITY)


def test_response_parser_rejects_duplicate_keys_and_unbound_envelopes():
    request = _request()
    with pytest.raises(collector.NativeCaptureCollectionError, match="response_schema"):
        collector._parse_response(b'{"protocol":"x","protocol":"y"}', request, IDENTITY)
    mismatched = dict(_capture(), nonce="b" * 32, replay_id="native-" + "b" * 32)
    with pytest.raises(collector.NativeCaptureCollectionError, match="response_context"):
        collector._parse_response(json.dumps(mismatched).encode(), request, IDENTITY)


def test_scope_context_is_exact_fixed_reserved_candidate():
    with pytest.raises(ValueError, match="scope"):
        collector.NativeCaptureContext(
            CONTEXT.durable_intent_id, CONTEXT.execution_claim_id, CONTEXT.pre_action_observation_id,
            CONTEXT.grant_id, CONTEXT.lease_id, "other-copier", "b" * 64, "c" * 64, "d" * 64,
        )


def test_collect_rejects_nonstore_before_any_host_preflight(monkeypatch):
    monkeypatch.setattr(collector.recorder, "native_preflight",
                        lambda *args, **kwargs: pytest.fail("host preflight must not run"))
    with pytest.raises(RecordingError):
        collector.collect(IDENTITY, CONTEXT, object())
