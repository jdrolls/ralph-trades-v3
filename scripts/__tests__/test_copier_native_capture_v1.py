from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import copier_native_capture_v1 as native


INTENT = UUID("11111111-1111-1111-1111-111111111111")
CLAIM = UUID("55555555-5555-5555-5555-555555555555")
GRANT = UUID("22222222-2222-2222-2222-222222222222")
LEASE = UUID("33333333-3333-3333-3333-333333333333")
NOW = datetime(2026, 9, 30, 10, 0, tzinfo=timezone.utc)
KEY = native.NativeCaptureKey("native-1", b"k" * 32, "nt-observer", "nt-windows", "admin-console",
                              "a" * 64, "11111111-2222-3333-4444-555555555555", "b" * 64, "c" * 64)


def capture(**overrides):
    value = {
        "protocol": native.PROTOCOL, "phase": "pre_action", "copier_id": native.COPIER_ID,
        "durable_intent_id": str(INTENT), "execution_claim_id": str(CLAIM),
        "pre_action_observation_id": "observation-1617", "grant_id": str(GRANT),
        "lease_id": str(LEASE), "lease_generation": 21, "nonce": "a" * 32,
        "action_plan_digest": "b" * 64, "desired_topology_digest": "c" * 64,
        "exclusion_attestation_digest": "d" * 64, "observer_key_id": KEY.key_id,
        "observer_id": KEY.observer_id, "observer_host": KEY.host,
        "observer_session_id": KEY.observer_session_id, "native_pid": 11732,
        "native_process_start_ticks": 639263650860576173, "native_root_hwnd": 5899850,
        "native_session_id": 3, "captured_at": NOW - timedelta(seconds=1),
        "replay_id": "capture-replay-1", "apex_assembly_sha256": native.APEX_ASSEMBLY_SHA256,
        "observer_addon_sha256": KEY.expected_addon_sha256,
        "observer_addon_mvid": KEY.expected_addon_mvid,
        "observer_source_sha256": KEY.expected_source_sha256,
        "activation_receipt_digest": KEY.expected_activation_receipt_digest,
        "status": "reserved_master_candidate", "inventory_stable": True,
        "target_master_present": True, "reserved_master_count": 1,
        "target_tab_selected": True, "filter_empty": True, "instrument_exact": True,
        "expected_source_count": 2, "row_count": 2, "row_source_set_exact": True,
        "follower_found": True, "follower_ratio_one": True, "follower_cross_off": True,
        "follower_copy_off": True, "source_roster_digest": "e" * 64,
        "authoritative_topology": False, "signature": "",
    }
    value.update(overrides)
    value["signature"] = native.sign_native_capture(value, KEY.secret)
    return value


def verify(value, *, expected_roster="e" * 64, replays=None):
    return native.validate_native_capture(
        value, now=NOW, expected_intent_id=INTENT, expected_claim_id=CLAIM,
        expected_pre_action_observation_id="observation-1617", expected_grant_id=GRANT,
        expected_lease_id=LEASE, expected_lease_generation=21, expected_nonce="a" * 32,
        expected_action_plan_digest="b" * 64, expected_desired_topology_digest="c" * 64,
        expected_exclusion_attestation_digest="d" * 64, expected_native_pid=11732,
        expected_native_process_start_ticks=639263650860576173, expected_native_root_hwnd=5899850,
        expected_native_session_id=3, expected_source_count=2,
        expected_source_roster_digest=expected_roster, keys=(KEY,), used_replays=replays if replays is not None else set(),
    )


def test_native_capture_requires_independent_expected_context_and_signed_complete_inventory():
    record = capture()
    validated = verify(record)
    assert validated["authoritative_topology"] is False
    assert validated["source_roster_digest"] == "e" * 64


@pytest.mark.parametrize("change", [
    {"durable_intent_id": str(GRANT)}, {"execution_claim_id": str(GRANT)},
    {"pre_action_observation_id": "other"}, {"lease_generation": 22},
    {"nonce": "f" * 32}, {"native_pid": 11733}, {"native_session_id": 4},
    {"source_roster_digest": "f" * 64}, {"row_source_set_exact": False},
    {"filter_empty": False}, {"authoritative_topology": True},
    {"apex_assembly_sha256": "f" * 64},
])
def test_native_capture_rejects_binding_or_completeness_changes(change):
    with pytest.raises(native.NativeCaptureError):
        verify(capture(**change))


def test_expected_roster_is_independent_and_replay_is_one_use():
    record = capture()
    with pytest.raises(native.NativeCaptureError, match="context_mismatch"):
        verify(record, expected_roster="f" * 64)
    used = set()
    verify(record, replays=used)
    with pytest.raises(native.NativeCaptureError, match="replay"):
        verify(record, replays=used)


def test_native_capture_rejects_bool_integer_aliases_and_stale_or_future_capture():
    with pytest.raises(native.NativeCaptureError):
        verify(capture(lease_generation=True))
    with pytest.raises(native.NativeCaptureError):
        verify(capture(row_count=True))
    with pytest.raises(native.NativeCaptureError):
        verify(capture(captured_at=NOW + timedelta(seconds=1)))
    with pytest.raises(native.NativeCaptureError):
        verify(capture(captured_at=NOW - timedelta(seconds=11)))


def test_native_capture_rejects_extra_fields_without_echoing_them():
    malformed = capture()
    malformed["raw_ui_name"] = "never accepted"
    with pytest.raises(native.NativeCaptureError) as error:
        verify(malformed)
    assert "never accepted" not in str(error.value)


def test_native_roster_digest_is_attempt_scoped_stable_and_hides_account_names():
    import copier_post_action_receipt_v2 as post_action
    digest = native.native_roster_digest(
        ["SimRalph-147", "SimOther"], b"k" * 32,
        durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="a" * 32,
    )
    other = native.native_other_identity_hmac(
        "SimOther", b"k" * 32, durable_intent_id=INTENT,
        execution_claim_id=CLAIM, nonce="a" * 32)
    assert digest == post_action.post_action_roster_digest((
        post_action.NonTargetFollowerState(other),))
    assert other == "b76efc93d1d09c8cf58f92d7978e5e655827aee00775eecc258c611f8074fe10"
    assert digest == "c819264e29a804f846c21485152eada0206eaab7a57065fbeb7d70d70eae1bfe"
    assert digest == native.native_roster_digest(
        ["SimOther", "SimRalph-147"], b"k" * 32,
        durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="a" * 32,
    )
    assert digest != native.native_roster_digest(
        ["SimRalph-147", "SimOther"], b"k" * 32,
        durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="b" * 32,
    )
    target_only = native.native_roster_digest(
        ["SimRalph-147"], b"k" * 32,
        durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="a" * 32)
    assert target_only == post_action.post_action_roster_digest(())
    assert "SimRalph" not in digest
    with pytest.raises(native.NativeCaptureError):
        native.native_roster_digest(
            ["SimRalph-147", "Simé"], b"k" * 32,
            durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="a" * 32,
        )
