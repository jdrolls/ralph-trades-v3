"""Pure signed post-action protocol for the reserved #1617 copier route.

This is a new, distinct protocol from the v1 pre-action observation. It has no
database, transport, Windows, key-loading, or capability-enablement behavior.
Only a complete signed post-action snapshot can produce ``COMPLETE``; an
authenticated unknown outcome remains ``UNKNOWN`` and cannot be coerced into
success.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import hmac
import json
import re
from typing import TypeAlias
from uuid import UUID


PROTOCOL_VERSION = "copier-observer-post-action-v2"
COPIER_ID = "test-only:1617:SimRalph-test:ES:SimRalph-147"
MASTER = "SimRalph-Test"
INSTRUMENT = "ES 12-26"
FOLLOWER = "SimRalph-147"
MAX_NON_TARGET_FOLLOWERS = 1023
MAX_RECEIPT_AGE_SECONDS = 60
MAX_CLAIM_TO_CAPTURE_SECONDS = 30
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_NONCE = re.compile(r"^[0-9a-f]{32}$")


class PostActionOutcome(str, Enum):
    COMPLETE = "complete"
    UNKNOWN = "unknown"


class PostActionUnknownReason(str, Enum):
    DISPATCH_OUTCOME_UNKNOWN = "dispatch_outcome_unknown"
    POST_ACTION_CAPTURE_UNAVAILABLE = "post_action_capture_unavailable"
    POST_ACTION_STATE_MISMATCH = "post_action_state_mismatch"


class PostActionReceiptError(ValueError):
    """Fixed protocol rejection; input strings and exception text are not echoed."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _fail(code: str) -> None:
    raise PostActionReceiptError(code)


def _valid_token(value: object) -> bool:
    return type(value) is str and _TOKEN.fullmatch(value) is not None


def _valid_digest(value: object) -> bool:
    return type(value) is str and _HEX64.fullmatch(value) is not None


def _utc(value: object) -> datetime | None:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, order=True)
class NonTargetFollowerState:
    """One non-target source account, represented only by a keyed opaque token."""

    identity_hmac: str
    state: str = "OFF"


@dataclass(frozen=True)
class _AttemptBinding:
    copier_id: str
    durable_intent_id: UUID
    execution_claim_id: UUID
    attempt_claimed_at: datetime
    pre_action_observation_id: str
    grant_id: UUID
    lease_id: UUID
    lease_generation: int
    nonce: str
    action_plan_digest: str
    desired_topology_digest: str
    exclusion_attestation_digest: str
    observer_key_id: str
    observer_id: str
    observer_host: str
    observer_session_id: str
    native_pid: int
    native_process_start_ticks: int
    native_root_hwnd: int
    native_session_id: int
    action_receipt_sha256: str | None
    replay_id: str
    signature: str | None = None


@dataclass(frozen=True)
class CopierPostActionReceiptV2(_AttemptBinding):
    """Authenticated complete state after the exact reserved route repair."""

    action_completed_at: datetime = datetime.min.replace(tzinfo=timezone.utc)
    capture_started_at: datetime = datetime.min.replace(tzinfo=timezone.utc)
    capture_completed_at: datetime = datetime.min.replace(tzinfo=timezone.utc)
    target_master: str = MASTER
    target_instrument: str = INSTRUMENT
    target_follower: str = FOLLOWER
    target_ratio: str = "1"
    target_cross_state: str = "OFF"
    target_state: str = "ON"
    other_followers: tuple[NonTargetFollowerState, ...] = ()
    source_roster_count: int = 0
    source_roster_digest: str = ""
    post_topology_digest: str = ""
    complete: bool = True
    captured_after_completion: bool = True


@dataclass(frozen=True)
class CopierPostActionUnknownV2(_AttemptBinding):
    """Signed unresolved attempt; carries no complete snapshot or success state."""

    observed_at: datetime = datetime.min.replace(tzinfo=timezone.utc)
    reason: PostActionUnknownReason = PostActionUnknownReason.DISPATCH_OUTCOME_UNKNOWN
    complete: bool = False


PostActionReceiptV2: TypeAlias = CopierPostActionReceiptV2 | CopierPostActionUnknownV2


@dataclass(frozen=True)
class PostActionObserverKey:
    key_id: str
    secret: bytes
    observer_id: str
    host: str
    session_id: str


@dataclass(frozen=True)
class PostActionVerification:
    outcome: PostActionOutcome
    receipt: PostActionReceiptV2


def _binding_payload(receipt: PostActionReceiptV2) -> dict[str, object]:
    return {
        "action_plan_digest": receipt.action_plan_digest,
        "action_receipt_sha256": receipt.action_receipt_sha256,
        "copier_id": receipt.copier_id,
        "durable_intent_id": str(receipt.durable_intent_id),
        "execution_claim_id": str(receipt.execution_claim_id),
        "attempt_claimed_at": _utc(receipt.attempt_claimed_at).isoformat(timespec="microseconds"),
        "exclusion_attestation_digest": receipt.exclusion_attestation_digest,
        "grant_id": str(receipt.grant_id),
        "lease_generation": receipt.lease_generation,
        "lease_id": str(receipt.lease_id),
        "nonce": receipt.nonce,
        "observer_host": receipt.observer_host,
        "observer_id": receipt.observer_id,
        "observer_key_id": receipt.observer_key_id,
        "observer_session_id": receipt.observer_session_id,
        "native_pid": receipt.native_pid,
        "native_process_start_ticks": receipt.native_process_start_ticks,
        "native_root_hwnd": receipt.native_root_hwnd,
        "native_session_id": receipt.native_session_id,
        "pre_action_observation_id": receipt.pre_action_observation_id,
        "protocol_version": PROTOCOL_VERSION,
        "replay_id": receipt.replay_id,
        "desired_topology_digest": receipt.desired_topology_digest,
    }


def canonical_post_action_payload(receipt: PostActionReceiptV2) -> bytes:
    """Canonical UTF-8 JSON for HMAC interoperability with a native observer.

    Keys sort lexicographically, JSON is compact, non-ASCII characters remain
    UTF-8, and timestamps are UTC with exactly six fractional digits. The
    signature field is intentionally excluded.
    """
    if type(receipt) is CopierPostActionReceiptV2:
        _validate_complete(receipt)
    elif type(receipt) is CopierPostActionUnknownV2:
        _validate_unknown(receipt)
    else:
        _fail("receipt_type")
    common = _binding_payload(receipt)
    if type(receipt) is CopierPostActionReceiptV2:
        common["action_completed_at"] = _utc(receipt.action_completed_at).isoformat(timespec="microseconds")
        common["capture_started_at"] = _utc(receipt.capture_started_at).isoformat(timespec="microseconds")
        common["capture_completed_at"] = _utc(receipt.capture_completed_at).isoformat(timespec="microseconds")
        other = [{"identity_hmac": row.identity_hmac, "state": row.state}
                 for row in receipt.other_followers]
        common.update({
            "phase": "post_action",
            "kind": "complete",
            "target": {"master": receipt.target_master, "instrument": receipt.target_instrument,
                       "follower": receipt.target_follower, "ratio": receipt.target_ratio,
                       "cross_state": receipt.target_cross_state, "state": receipt.target_state},
            "other_followers": other,
            "source_roster_count": receipt.source_roster_count,
            "source_roster_digest": receipt.source_roster_digest,
            "post_topology_digest": receipt.post_topology_digest,
            "complete": receipt.complete,
            "captured_after_completion": receipt.captured_after_completion,
        })
    elif type(receipt) is CopierPostActionUnknownV2:
        common.update({"phase": "post_action", "kind": "unknown",
                      "observed_at": _utc(receipt.observed_at).isoformat(timespec="microseconds"),
                      "reason": receipt.reason.value, "complete": receipt.complete})
    else:
        _fail("receipt_type")
    return json.dumps(common, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _validate_binding(receipt: PostActionReceiptV2) -> None:
    if type(receipt.copier_id) is not str or receipt.copier_id != COPIER_ID:
        _fail("copier_identity")
    if any(type(value) is not UUID for value in (
        receipt.durable_intent_id, receipt.execution_claim_id, receipt.grant_id, receipt.lease_id,
    )):
        _fail("uuid_binding")
    if not _valid_token(receipt.pre_action_observation_id) or not _valid_token(receipt.replay_id):
        _fail("attempt_identity")
    if type(receipt.lease_generation) is not int or receipt.lease_generation < 1:
        _fail("lease_generation")
    if _utc(receipt.attempt_claimed_at) is None:
        _fail("attempt_claimed_at")
    if type(receipt.nonce) is not str or _NONCE.fullmatch(receipt.nonce) is None:
        _fail("nonce")
    if any(not _valid_digest(v) for v in (
        receipt.action_plan_digest, receipt.desired_topology_digest,
        receipt.exclusion_attestation_digest,
    )):
        _fail("digest")
    if receipt.action_receipt_sha256 is None:
        if (type(receipt) is not CopierPostActionUnknownV2
                or receipt.reason is not PostActionUnknownReason.DISPATCH_OUTCOME_UNKNOWN):
            _fail("action_receipt_digest")
    elif not _valid_digest(receipt.action_receipt_sha256):
        _fail("action_receipt_digest")
    if any(not _valid_token(v) for v in (
        receipt.observer_key_id, receipt.observer_id, receipt.observer_host, receipt.observer_session_id,
    )):
        _fail("observer_identity")
    if any(type(value) is not int or value < 1 for value in (
        receipt.native_pid, receipt.native_process_start_ticks, receipt.native_root_hwnd,
        receipt.native_session_id,
    )):
        _fail("native_process_identity")
    if type(receipt) is CopierPostActionUnknownV2 and _utc(receipt.observed_at) is None:
        _fail("timestamp")
    if type(receipt) is CopierPostActionReceiptV2 and any(
        _utc(value) is None for value in (
            receipt.action_completed_at, receipt.capture_started_at, receipt.capture_completed_at,
        )
    ):
        _fail("capture_timestamps")
    if receipt.signature is not None and (type(receipt.signature) is not str or _HEX64.fullmatch(receipt.signature) is None):
        _fail("signature")


def _validate_complete(receipt: CopierPostActionReceiptV2) -> None:
    _validate_binding(receipt)
    if any(type(value) is not str for value in (
        receipt.target_master, receipt.target_instrument, receipt.target_follower,
        receipt.target_ratio, receipt.target_cross_state, receipt.target_state,
    )) or (receipt.target_master, receipt.target_instrument, receipt.target_follower, receipt.target_state) != (
        MASTER, INSTRUMENT, FOLLOWER, "ON",
    ):
        _fail("target_state")
    if receipt.target_ratio != "1" or receipt.target_cross_state != "OFF":
        _fail("target_controls")
    if receipt.complete is not True or receipt.captured_after_completion is not True:
        _fail("incomplete_snapshot")
    claim_at = _utc(receipt.attempt_claimed_at)
    action_at = _utc(receipt.action_completed_at)
    capture_start = _utc(receipt.capture_started_at)
    capture_end = _utc(receipt.capture_completed_at)
    if action_at < claim_at or capture_start < action_at or capture_end < capture_start:
        _fail("capture_precedes_completion")
    if (capture_end - claim_at).total_seconds() > MAX_CLAIM_TO_CAPTURE_SECONDS:
        _fail("claim_capture_deadline")
    if type(receipt.action_receipt_sha256) is not str or not _valid_digest(receipt.action_receipt_sha256):
        _fail("action_receipt_digest")
    if type(receipt.other_followers) is not tuple or len(receipt.other_followers) > MAX_NON_TARGET_FOLLOWERS:
        _fail("follower_bounds")
    if any(type(row) is not NonTargetFollowerState or not _valid_digest(row.identity_hmac)
           or type(row.state) is not str or row.state != "OFF" for row in receipt.other_followers):
        _fail("nontarget_state")
    identities = [row.identity_hmac for row in receipt.other_followers]
    if identities != sorted(identities) or len(set(identities)) != len(identities):
        _fail("nontarget_identity_set")
    count = len(receipt.other_followers) + 1
    if type(receipt.source_roster_count) is not int or receipt.source_roster_count != count:
        _fail("source_roster_count")
    expected_roster = post_action_roster_digest(receipt.other_followers)
    if receipt.source_roster_digest != expected_roster:
        _fail("source_roster_digest")
    if not _valid_digest(receipt.post_topology_digest):
        _fail("post_topology_digest")
    expected_topology = post_action_topology_digest(receipt.other_followers)
    if receipt.post_topology_digest != expected_topology:
        _fail("post_topology_digest")


def _validate_unknown(receipt: CopierPostActionUnknownV2) -> None:
    _validate_binding(receipt)
    if type(receipt.reason) is not PostActionUnknownReason:
        _fail("unknown_reason")
    if receipt.complete is not False:
        _fail("unknown_complete")


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def post_action_roster_digest(other_followers: tuple[NonTargetFollowerState, ...]) -> str:
    """Digest the target plus the complete opaque non-target source roster."""
    if type(other_followers) is not tuple or any(
        type(row) is not NonTargetFollowerState or not _valid_digest(row.identity_hmac)
        for row in other_followers
    ):
        _fail("roster_shape")
    members = [{"kind": "target", "identity": FOLLOWER}]
    members.extend({"kind": "other", "identity": row.identity_hmac} for row in other_followers)
    members.sort(key=lambda item: (item["kind"], item["identity"]))
    return _digest({"version": PROTOCOL_VERSION, "members": members})


def post_action_topology_digest(other_followers: tuple[NonTargetFollowerState, ...]) -> str:
    """Digest exact target ON state and every opaque non-target OFF state."""
    if type(other_followers) is not tuple or any(
        type(row) is not NonTargetFollowerState or not _valid_digest(row.identity_hmac)
        or type(row.state) is not str or row.state != "OFF"
        for row in other_followers
    ):
        _fail("topology_shape")
    ordered = tuple(sorted(other_followers))
    return _digest({
        "version": PROTOCOL_VERSION,
        "master": MASTER,
        "instrument": INSTRUMENT,
        "target": {"follower": FOLLOWER, "ratio": "1", "cross_state": "OFF", "state": "ON"},
        "other_followers": [{"identity_hmac": row.identity_hmac, "state": row.state} for row in ordered],
    })


def sign_post_action_receipt(receipt: PostActionReceiptV2, secret: bytes) -> str:
    """Return HMAC-SHA256 over the closed canonical v2 payload."""
    if type(secret) is not bytes or len(secret) < 32:
        _fail("key_material")
    if type(receipt) is CopierPostActionReceiptV2:
        _validate_complete(receipt)
    elif type(receipt) is CopierPostActionUnknownV2:
        _validate_unknown(receipt)
    else:
        _fail("receipt_type")
    return hmac.new(secret, canonical_post_action_payload(receipt), hashlib.sha256).hexdigest()


class HmacPostActionReceiptVerifier:
    """In-process verifier with fixed observer binding and replay rejection."""

    def __init__(self, keys: tuple[PostActionObserverKey, ...] | list[PostActionObserverKey]):
        if type(keys) not in (tuple, list):
            _fail("key_registry")
        if any(type(key) is not PostActionObserverKey or type(key.secret) is not bytes or len(key.secret) < 32
               or not all(_valid_token(v) for v in (key.key_id, key.observer_id, key.host, key.session_id))
               for key in keys):
            _fail("key_registry")
        self._keys = {key.key_id: key for key in keys}
        if len(self._keys) != len(keys):
            _fail("key_registry")
        self._used_replays: set[tuple[str, str]] = set()

    def verify(self, receipt: PostActionReceiptV2, *, now: datetime,
               expected_intent_id: UUID, expected_execution_claim_id: UUID,
               expected_attempt_claimed_at: datetime,
               expected_pre_action_observation_id: str, expected_grant_id: UUID,
               expected_lease_id: UUID, expected_lease_generation: int,
               expected_nonce: str, expected_action_plan_digest: str,
               expected_desired_topology_digest: str,
               expected_exclusion_attestation_digest: str,
               expected_action_receipt_sha256: str | None,
               expected_action_completed_at: datetime | None,
               expected_native_pid: int, expected_native_process_start_ticks: int,
               expected_native_root_hwnd: int, expected_native_session_id: int,
               expected_source_roster_count: int,
               expected_source_roster_digest: str) -> PostActionVerification:
        if type(receipt) is CopierPostActionReceiptV2:
            _validate_complete(receipt)
            outcome = PostActionOutcome.COMPLETE
        elif type(receipt) is CopierPostActionUnknownV2:
            _validate_unknown(receipt)
            outcome = PostActionOutcome.UNKNOWN
        else:
            _fail("receipt_type")
        sample = _utc(now)
        claimed_at = _utc(receipt.attempt_claimed_at)
        if (sample is None or claimed_at is None or claimed_at > sample):
            _fail("timestamp_window")
        if type(receipt) is CopierPostActionReceiptV2:
            captured_at = _utc(receipt.capture_completed_at)
            if (captured_at is None or captured_at > sample
                    or (sample - captured_at).total_seconds() > MAX_RECEIPT_AGE_SECONDS):
                _fail("timestamp_window")
            if sample >= claimed_at + timedelta(seconds=MAX_CLAIM_TO_CAPTURE_SECONDS):
                _fail("claim_recovery_deadline")
        else:
            captured_at = _utc(receipt.observed_at)
            if (captured_at is None or captured_at > sample
                    or (sample - captured_at).total_seconds() > MAX_RECEIPT_AGE_SECONDS):
                _fail("timestamp_window")
        if (type(expected_attempt_claimed_at) is not datetime
                or _utc(expected_attempt_claimed_at) != claimed_at
                or type(expected_intent_id) is not UUID
                or type(expected_execution_claim_id) is not UUID
                or type(expected_grant_id) is not UUID or type(expected_lease_id) is not UUID
                or type(expected_lease_generation) is not int or expected_lease_generation < 1
                or type(expected_native_pid) is not int or expected_native_pid < 1
                or type(expected_native_process_start_ticks) is not int or expected_native_process_start_ticks < 1
                or type(expected_native_root_hwnd) is not int or expected_native_root_hwnd < 1
                or type(expected_native_session_id) is not int or expected_native_session_id < 1
                or type(expected_source_roster_count) is not int
                or not 1 <= expected_source_roster_count <= MAX_NON_TARGET_FOLLOWERS + 1
                or not _valid_digest(expected_source_roster_digest)
                or (expected_action_receipt_sha256 is not None
                    and not _valid_digest(expected_action_receipt_sha256))
                or not _valid_digest(expected_action_plan_digest)
                or not _valid_digest(expected_desired_topology_digest)
                or not _valid_digest(expected_exclusion_attestation_digest)
                or type(expected_nonce) is not str or _NONCE.fullmatch(expected_nonce) is None
                or not _valid_token(expected_pre_action_observation_id)):
            _fail("expected_context")
        if type(receipt) is CopierPostActionReceiptV2:
            if (type(expected_action_receipt_sha256) is not str
                    or type(expected_action_completed_at) is not datetime
                    or _utc(expected_action_completed_at) != _utc(receipt.action_completed_at)):
                _fail("executor_receipt_binding")
        elif expected_action_completed_at is not None:
            _fail("expected_context")
        elif (receipt.action_receipt_sha256 is None) != (expected_action_receipt_sha256 is None):
            _fail("executor_receipt_binding")
        if (receipt.durable_intent_id, receipt.execution_claim_id, receipt.pre_action_observation_id,
            receipt.grant_id, receipt.lease_id, receipt.lease_generation, receipt.nonce,
            receipt.action_plan_digest, receipt.desired_topology_digest,
            receipt.exclusion_attestation_digest, receipt.attempt_claimed_at,
            receipt.action_receipt_sha256, receipt.native_pid, receipt.native_process_start_ticks,
            receipt.native_root_hwnd, receipt.native_session_id) != (
            expected_intent_id, expected_execution_claim_id, expected_pre_action_observation_id,
            expected_grant_id, expected_lease_id, expected_lease_generation, expected_nonce,
            expected_action_plan_digest, expected_desired_topology_digest,
            expected_exclusion_attestation_digest, expected_attempt_claimed_at,
            expected_action_receipt_sha256, expected_native_pid, expected_native_process_start_ticks,
            expected_native_root_hwnd, expected_native_session_id,
        ):
            _fail("attempt_binding")
        if type(receipt) is CopierPostActionReceiptV2 and (
            receipt.source_roster_count != expected_source_roster_count
            or receipt.source_roster_digest != expected_source_roster_digest
        ):
            _fail("expected_source_roster")
        key = self._keys.get(receipt.observer_key_id)
        if key is None or (receipt.observer_id, receipt.observer_host, receipt.observer_session_id) != (
            key.observer_id, key.host, key.session_id,
        ):
            _fail("observer_binding")
        replay = (key.observer_id, receipt.replay_id)
        if replay in self._used_replays or receipt.signature is None:
            _fail("replay_or_signature")
        expected_signature = sign_post_action_receipt(receipt, key.secret)
        if not hmac.compare_digest(expected_signature, receipt.signature):
            _fail("signature_mismatch")
        self._used_replays.add(replay)
        return PostActionVerification(outcome=outcome, receipt=receipt)
