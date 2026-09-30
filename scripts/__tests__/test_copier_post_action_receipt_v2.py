"""Pure tests for the distinct authenticated copier post-action v2 protocol."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import copier_post_action_receipt_v2 as v2


NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
SECRET = b"post-action-test-only-key-1617-0123456789"
INTENT = UUID("00000000-0000-0000-0000-000000000161")
CLAIM = UUID("00000000-0000-0000-0000-000000000162")
GRANT = UUID("00000000-0000-0000-0000-000000000163")
LEASE = UUID("00000000-0000-0000-0000-000000000164")
DIGEST = "a" * 64


def key() -> v2.PostActionObserverKey:
    return v2.PostActionObserverKey("observer-key-1", SECRET, "observer-1", "host-1", "session-3")


def common() -> dict[str, object]:
    return {
        "copier_id": v2.COPIER_ID,
        "durable_intent_id": INTENT,
        "execution_claim_id": CLAIM,
        "pre_action_observation_id": "pre-obs-1617",
        "grant_id": GRANT,
        "lease_id": LEASE,
        "lease_generation": 7,
        "nonce": "1" * 32,
        "action_plan_digest": DIGEST,
        "desired_topology_digest": "b" * 64,
        "exclusion_attestation_digest": "c" * 64,
        "observer_key_id": "observer-key-1",
        "observer_id": "observer-1",
        "observer_host": "host-1",
        "observer_session_id": "session-3",
        "action_receipt_sha256": "d" * 64,
        "replay_id": "attempt-1617-1",
        "observed_at": NOW,
    }


def complete(*, others=()) -> v2.CopierPostActionReceiptV2:
    other_followers = tuple(sorted(others))
    return v2.CopierPostActionReceiptV2(
        **common(), other_followers=other_followers,
        source_roster_count=len(other_followers) + 1,
        source_roster_digest=v2.post_action_roster_digest(other_followers),
        post_topology_digest=v2.post_action_topology_digest(other_followers),
    )


def unknown() -> v2.CopierPostActionUnknownV2:
    return v2.CopierPostActionUnknownV2(**common())


def verifier() -> v2.HmacPostActionReceiptVerifier:
    return v2.HmacPostActionReceiptVerifier((key(),))


def verify(v, receipt):
    return v.verify(
        receipt, now=NOW, expected_intent_id=INTENT,
        expected_execution_claim_id=CLAIM,
        expected_pre_action_observation_id="pre-obs-1617",
        expected_grant_id=GRANT, expected_lease_id=LEASE,
        expected_lease_generation=7, expected_nonce="1" * 32,
        expected_action_plan_digest=DIGEST,
        expected_desired_topology_digest="b" * 64,
        expected_exclusion_attestation_digest="c" * 64,
    )


def test_complete_v2_binds_exact_attempt_and_full_off_except_target_snapshot():
    receipt = complete(others=(v2.NonTargetFollowerState("e" * 64),
                               v2.NonTargetFollowerState("f" * 64)))
    signed = replace(receipt, signature=v2.sign_post_action_receipt(receipt, SECRET))

    result = verify(verifier(), signed)

    assert result.outcome is v2.PostActionOutcome.COMPLETE
    assert result.receipt is signed
    assert signed.target_state == "ON"
    assert all(row.state == "OFF" for row in signed.other_followers)
    assert signed.source_roster_count == 3


@pytest.mark.parametrize("changes,code", [
    ({"copier_id": "other-route"}, "copier_identity"),
    ({"target_follower": "other-follower"}, "target_state"),
    ({"target_state": "OFF"}, "target_state"),
    ({"target_ratio": "2"}, "target_controls"),
    ({"target_cross_state": "ON"}, "target_controls"),
    ({"captured_after_completion": False}, "incomplete_snapshot"),
    ({"source_roster_count": 2}, "source_roster_count"),
    ({"source_roster_digest": "0" * 64}, "source_roster_digest"),
    ({"post_topology_digest": "0" * 64}, "post_topology_digest"),
])
def test_complete_receipt_rejects_malformed_or_inconsistent_claims(changes, code):
    receipt = replace(complete(), **changes)
    with pytest.raises(v2.PostActionReceiptError) as exc:
        v2.sign_post_action_receipt(receipt, SECRET)
    assert exc.value.code == code


@pytest.mark.parametrize("changes", [
    {"execution_claim_id": UUID("00000000-0000-0000-0000-000000000999")},
    {"lease_generation": 8},
    {"nonce": "2" * 32},
])
def test_attempt_bindings_must_match_the_independently_expected_claim(changes):
    receipt = complete()
    altered = replace(receipt, **changes)
    signed = replace(altered, signature=v2.sign_post_action_receipt(altered, SECRET))
    with pytest.raises(v2.PostActionReceiptError) as exc:
        verify(verifier(), signed)
    assert exc.value.code == "attempt_binding"


def test_non_target_must_be_off_and_identity_set_must_be_unique_and_sorted():
    valid = complete(others=(v2.NonTargetFollowerState("e" * 64),))
    with pytest.raises(v2.PostActionReceiptError, match="nontarget_state"):
        v2.sign_post_action_receipt(replace(
            valid, other_followers=(v2.NonTargetFollowerState("e" * 64, "ON"),),
        ), SECRET)
    duplicated = (v2.NonTargetFollowerState("e" * 64), v2.NonTargetFollowerState("e" * 64))
    with pytest.raises(v2.PostActionReceiptError) as exc:
        v2.sign_post_action_receipt(complete(others=duplicated), SECRET)
    assert exc.value.code == "nontarget_identity_set"


def test_unknown_is_authenticated_but_never_complete_or_success():
    receipt = unknown()
    signed = replace(receipt, signature=v2.sign_post_action_receipt(receipt, SECRET))

    result = verify(verifier(), signed)

    assert result.outcome is v2.PostActionOutcome.UNKNOWN
    assert type(result.receipt) is v2.CopierPostActionUnknownV2
    assert result.receipt.complete is False
    assert not hasattr(result.receipt, "post_topology_digest")


def test_signature_tampering_binding_mismatch_and_replay_fail_closed():
    receipt = complete()
    signed = replace(receipt, signature=v2.sign_post_action_receipt(receipt, SECRET))
    with pytest.raises(v2.PostActionReceiptError) as exc:
        verify(verifier(), replace(signed, action_receipt_sha256="0" * 64))
    assert exc.value.code == "signature_mismatch"

    instance = verifier()
    verify(instance, signed)
    with pytest.raises(v2.PostActionReceiptError) as exc:
        verify(instance, signed)
    assert exc.value.code == "replay_or_signature"


def test_timestamp_must_be_recent_and_not_future():
    for observed_at in (NOW + timedelta(microseconds=1), NOW - timedelta(seconds=61)):
        receipt = replace(complete(), observed_at=observed_at)
        signed = replace(receipt, signature=v2.sign_post_action_receipt(receipt, SECRET))
        with pytest.raises(v2.PostActionReceiptError) as exc:
            verify(verifier(), signed)
        assert exc.value.code == "timestamp_window"


def test_v2_signature_domain_is_distinct_from_pre_action_protocol():
    signed = v2.sign_post_action_receipt(complete(), SECRET)
    assert signed == "d7a2c4260e03481d531d9be25c72b42649a9033af7b3af725bb6e7c33b32286d"
    assert v2.PROTOCOL_VERSION == "copier-observer-post-action-v2"
    payload = v2.canonical_post_action_payload(complete())
    assert b"phase\":\"post_action\"" in payload
    assert payload.endswith(b"}") and b"signature" not in payload
