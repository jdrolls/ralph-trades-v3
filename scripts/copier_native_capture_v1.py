"""Closed protocol for signed native copier pre-action captures (#1617).

This protocol records bounded read-only evidence from the pinned in-process
NinjaTrader observer. It does not establish write authority or prove an action
completed. Native capture keys are provisioned out of band; there is no default
key, loader, DB connection, or executor in this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
from typing import Any
from uuid import UUID


PROTOCOL = "ralph-copier-native-capture-v1"
COPIER_ID = "test-only:1617:SimRalph-test:ES:SimRalph-147"
MASTER = "SimRalph-Test"
INSTRUMENT = "ES 12-26"
FOLLOWER = "SimRalph-147"
APEX_ASSEMBLY_SHA256 = "21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47"
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}\Z")
_FIELDS = frozenset({
    "protocol", "phase", "copier_id", "durable_intent_id", "execution_claim_id",
    "pre_action_observation_id", "grant_id", "lease_id", "lease_generation", "nonce",
    "action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest",
    "observer_key_id", "observer_id", "observer_host", "observer_session_id",
    "native_pid", "native_process_start_ticks", "native_root_hwnd", "native_session_id",
    "captured_at", "replay_id", "apex_assembly_sha256", "status", "inventory_stable",
    "observer_addon_sha256", "observer_addon_mvid", "observer_source_sha256",
    "activation_receipt_digest",
    "target_master_present", "reserved_master_count", "target_tab_selected", "filter_empty",
    "instrument_exact", "expected_source_count", "row_count", "row_source_set_exact",
    "follower_found", "follower_ratio_one", "follower_cross_off", "follower_copy_off",
    "source_roster_digest", "authoritative_topology", "signature",
})
_MVID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


class NativeCaptureError(ValueError):
    """A fixed safe failure code; never includes arbitrary input text."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _fail(code: str) -> None:
    raise NativeCaptureError(code)


def _utc(value: Any) -> datetime | None:
    if type(value) is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    if type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00", value):
        try:
            return datetime.fromisoformat(value).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _digest(value: Any) -> bool:
    return type(value) is str and _HEX64.fullmatch(value) is not None


def native_roster_digest(native_names: tuple[str, ...] | list[str], secret: bytes, *,
                         durable_intent_id: UUID, execution_claim_id: UUID, nonce: str) -> str:
    """Return the AddOn's keyed digest for an exact native Account.All roster.

    Account names are never returned or serialized. This is only a digest
    primitive; it does not prove that a roster came from NinjaTrader.
    """
    if (type(secret) is not bytes or len(secret) != 32 or type(native_names) not in (tuple, list)
            or not 1 <= len(native_names) <= 1024
            or any(type(name) is not str or not name or not name.isascii()
                   or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in name) for name in native_names)
            or len(set(native_names)) != len(native_names)
            or type(durable_intent_id) is not UUID or type(execution_claim_id) is not UUID
            or type(nonce) is not str or not _NONCE.fullmatch(nonce)):
        _fail("roster_input")
    if FOLLOWER not in native_names:
        _fail("roster_target")
    members = [{"identity": FOLLOWER, "kind": "target"}]
    prefix = ("copier-observer-post-action-v2/other-identity\0" + str(durable_intent_id) + "\0"
              + str(execution_claim_id) + "\0" + nonce + "\0").encode("ascii")
    members.extend({"identity": hmac.new(secret, prefix + name.encode("ascii"),
                                           hashlib.sha256).hexdigest(), "kind": "other"}
                   for name in native_names if name != FOLLOWER)
    members.sort(key=lambda member: (member["kind"], member["identity"]))
    payload = {"members": members, "version": "copier-observer-post-action-v2"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def native_other_identity_hmac(native_name: str, secret: bytes, *, durable_intent_id: UUID,
                                execution_claim_id: UUID, nonce: str) -> str:
    """Return the exact attempt-scoped opaque member identity used by v2."""
    if (type(native_name) is not str or not native_name or not native_name.isascii()
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in native_name)
            or type(secret) is not bytes or len(secret) != 32
            or type(durable_intent_id) is not UUID or type(execution_claim_id) is not UUID
            or type(nonce) is not str or not _NONCE.fullmatch(nonce)):
        _fail("roster_input")
    prefix = ("copier-observer-post-action-v2/other-identity\0" + str(durable_intent_id) + "\0"
              + str(execution_claim_id) + "\0" + nonce + "\0").encode("ascii")
    return hmac.new(secret, prefix + native_name.encode("ascii"), hashlib.sha256).hexdigest()


def sanitize_native_capture_for_database(capture: dict[str, Any]) -> dict[str, Any]:
    """Validate the closed payload shape before DB HMAC/claim verification.

    This routine intentionally does not authenticate or authorize a capture.
    PostgreSQL verifies the signature and all durable bindings in one guarded
    function. The returned mapping contains only fixed schema fields.
    """
    if type(capture) is not dict or set(capture) != _FIELDS:
        _fail("schema")
    for name in ("protocol", "phase", "copier_id", "durable_intent_id", "execution_claim_id",
                 "pre_action_observation_id", "grant_id", "lease_id", "nonce", "action_plan_digest",
                 "desired_topology_digest", "exclusion_attestation_digest", "observer_key_id",
                 "observer_id", "observer_host", "observer_session_id", "captured_at", "replay_id",
                 "apex_assembly_sha256", "observer_addon_sha256", "observer_addon_mvid",
                 "observer_source_sha256", "activation_receipt_digest", "status",
                 "source_roster_digest", "signature"):
        if type(capture[name]) is not str:
            _fail("string_type")
    for name in ("observer_addon_sha256", "observer_source_sha256", "activation_receipt_digest"):
        if not _digest(capture[name]):
            _fail("artifact_digest")
    if (type(capture["observer_addon_mvid"]) is not str
            or not _MVID.fullmatch(capture["observer_addon_mvid"])):
        _fail("artifact_mvid")
    for name in ("lease_generation", "native_pid", "native_process_start_ticks", "native_root_hwnd",
                 "native_session_id", "expected_source_count", "row_count", "reserved_master_count"):
        if type(capture[name]) is not int:
            _fail("numeric_type")
    for name in ("inventory_stable", "target_master_present", "target_tab_selected", "filter_empty",
                 "instrument_exact", "row_source_set_exact", "follower_found", "follower_ratio_one",
                 "follower_cross_off", "follower_copy_off", "authoritative_topology"):
        if type(capture[name]) is not bool:
            _fail("boolean_type")
    if (capture["protocol"] != PROTOCOL or capture["phase"] != "pre_action"
            or capture["copier_id"] != COPIER_ID or capture["status"] != "reserved_master_candidate"
            or capture["apex_assembly_sha256"] != APEX_ASSEMBLY_SHA256
            or capture["authoritative_topology"] is not False
            or capture["signature"] == "" or _HEX64.fullmatch(capture["signature"]) is None):
        _fail("protocol_scope")
    for name in ("action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest",
                 "source_roster_digest"):
        if not _digest(capture[name]):
            _fail("digest")
    for name in ("durable_intent_id", "execution_claim_id", "grant_id", "lease_id"):
        if type(capture[name]) is not str or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", capture[name]):
            _fail("uuid")
    if (capture["lease_generation"] < 1 or capture["native_pid"] < 1
            or capture["native_process_start_ticks"] < 1 or capture["native_root_hwnd"] < 1
            or capture["native_session_id"] < 1 or not 1 <= capture["expected_source_count"] <= 1024
            or capture["row_count"] != capture["expected_source_count"]
            or capture["reserved_master_count"] != 1):
        _fail("numeric_bounds")
    if not all(capture[name] is True for name in (
            "inventory_stable", "target_master_present", "target_tab_selected", "filter_empty",
            "instrument_exact", "row_source_set_exact", "follower_found", "follower_ratio_one",
            "follower_cross_off", "follower_copy_off")):
        _fail("native_scope_not_proven")
    for name in ("pre_action_observation_id", "replay_id", "observer_key_id", "observer_session_id"):
        if not _TOKEN.fullmatch(capture[name]):
            _fail("token")
    if (capture["observer_id"] != "ralph-native-copier-observer"
            or capture["observer_host"] != "nt-windows" or not _NONCE.fullmatch(capture["nonce"])
            or capture["replay_id"] != "native-" + capture["nonce"]):
        _fail("observer_binding")
    if _utc(capture["captured_at"]) is None:
        _fail("captured_at")
    return {field: capture[field] for field in _FIELDS}


@dataclass(frozen=True)
class NativeCaptureKey:
    key_id: str
    secret: bytes
    observer_id: str
    host: str
    observer_session_id: str
    expected_addon_sha256: str
    expected_addon_mvid: str
    expected_source_sha256: str
    expected_activation_receipt_digest: str


def canonical_native_capture(capture: dict[str, Any]) -> bytes:
    """Canonical ASCII JSON bytes; callers must provide the full closed schema."""
    if type(capture) is not dict or set(capture) != _FIELDS:
        _fail("schema")
    value = dict(capture)
    value.pop("signature")
    moment = _utc(value.get("captured_at"))
    if moment is None:
        _fail("captured_at")
    value["captured_at"] = moment.isoformat(timespec="microseconds")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def validate_native_capture(capture: dict[str, Any], *, now: datetime,
                            expected_intent_id: UUID, expected_claim_id: UUID,
                            expected_pre_action_observation_id: str,
                            expected_grant_id: UUID, expected_lease_id: UUID,
                            expected_lease_generation: int, expected_nonce: str,
                            expected_action_plan_digest: str,
                            expected_desired_topology_digest: str,
                            expected_exclusion_attestation_digest: str,
                            expected_native_pid: int, expected_native_process_start_ticks: int,
                            expected_native_root_hwnd: int, expected_native_session_id: int,
                            expected_source_count: int,
                            expected_source_roster_digest: str,
                            keys: tuple[NativeCaptureKey, ...] | list[NativeCaptureKey],
                            used_replays: set[tuple[str, str]]) -> dict[str, Any]:
    """Verify signature and compare every field to independently held context.

    The caller must obtain expected context from its durable capability and
    computer-use lease stores. The source-roster commitment must come from an
    independently authenticated pre-action plan; a caller must not pass back
    the list/digest from this same capture as the expected value.
    """
    if type(capture) is not dict or set(capture) != _FIELDS:
        _fail("schema")
    if (capture["protocol"] != PROTOCOL or capture["phase"] != "pre_action"
            or capture["copier_id"] != COPIER_ID or capture["status"] != "reserved_master_candidate"
            or capture["apex_assembly_sha256"] != APEX_ASSEMBLY_SHA256):
        _fail("protocol_scope")
    for name, expected in (("durable_intent_id", expected_intent_id),
                           ("execution_claim_id", expected_claim_id),
                           ("grant_id", expected_grant_id), ("lease_id", expected_lease_id)):
        if type(expected) is not UUID or capture[name] != str(expected):
            _fail("claim_binding")
    if (type(expected_native_pid) is not int or expected_native_pid < 1
            or type(expected_native_process_start_ticks) is not int or expected_native_process_start_ticks < 1
            or type(expected_native_root_hwnd) is not int or expected_native_root_hwnd < 1
            or type(expected_native_session_id) is not int or expected_native_session_id < 1
            or type(expected_lease_generation) is not int or expected_lease_generation < 1
            or type(expected_source_count) is not int or not 1 <= expected_source_count <= 1024
            or not _digest(expected_source_roster_digest)):
        _fail("expected_context")
    if (capture["pre_action_observation_id"] != expected_pre_action_observation_id
            or not isinstance(expected_pre_action_observation_id, str)
            or not _TOKEN.fullmatch(expected_pre_action_observation_id)
            or capture["lease_generation"] != expected_lease_generation
            or capture["nonce"] != expected_nonce
            or not isinstance(expected_nonce, str) or not _NONCE.fullmatch(expected_nonce)
            or capture["action_plan_digest"] != expected_action_plan_digest
            or capture["desired_topology_digest"] != expected_desired_topology_digest
            or capture["exclusion_attestation_digest"] != expected_exclusion_attestation_digest
            or capture["native_pid"] != expected_native_pid
            or capture["native_process_start_ticks"] != expected_native_process_start_ticks
            or capture["native_root_hwnd"] != expected_native_root_hwnd
            or capture["native_session_id"] != expected_native_session_id
            or capture["expected_source_count"] != expected_source_count
            or capture["source_roster_digest"] != expected_source_roster_digest):
        _fail("context_mismatch")
    for field in ("action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest",
                  "source_roster_digest"):
        if not _digest(capture[field]):
            _fail("digest")
    for field in ("durable_intent_id", "execution_claim_id", "pre_action_observation_id", "grant_id",
                  "lease_id", "nonce", "observer_key_id", "observer_id", "observer_host",
                  "observer_session_id", "replay_id", "apex_assembly_sha256", "status"):
        if type(capture[field]) is not str:
            _fail("string_type")
    if (type(capture["lease_generation"]) is not int or capture["lease_generation"] < 1
            or type(capture["native_pid"]) is not int or capture["native_pid"] < 1
            or type(capture["native_process_start_ticks"]) is not int or capture["native_process_start_ticks"] < 1
            or type(capture["native_root_hwnd"]) is not int or capture["native_root_hwnd"] < 1
            or type(capture["native_session_id"]) is not int or capture["native_session_id"] < 1
            or type(capture["expected_source_count"]) is not int
            or not 1 <= capture["expected_source_count"] <= 1024
            or type(capture["row_count"]) is not int
            or not 1 <= capture["row_count"] <= 1024
            or type(capture["reserved_master_count"]) is not int
            or capture["reserved_master_count"] != 1):
        _fail("numeric_type")
    booleans = ("inventory_stable", "target_master_present", "target_tab_selected", "filter_empty",
                "instrument_exact", "row_source_set_exact", "follower_found", "follower_ratio_one",
                "follower_cross_off", "follower_copy_off", "authoritative_topology")
    if any(type(capture[field]) is not bool for field in booleans):
        _fail("boolean_type")
    if (capture["authoritative_topology"] is not False or capture["inventory_stable"] is not True
            or capture["target_master_present"] is not True or capture["reserved_master_count"] != 1
            or capture["target_tab_selected"] is not True or capture["filter_empty"] is not True
            or capture["instrument_exact"] is not True or capture["row_source_set_exact"] is not True
            or capture["expected_source_count"] != capture["row_count"]
            or capture["follower_found"] is not True or capture["follower_ratio_one"] is not True
            or capture["follower_cross_off"] is not True or capture["follower_copy_off"] is not True):
        _fail("native_scope_not_proven")
    if type(capture["reserved_master_count"]) is not int or capture["reserved_master_count"] != 1:
        _fail("master_count")
    sampled = _utc(now)
    observed = _utc(capture["captured_at"])
    if sampled is None or observed is None or observed > sampled or (sampled - observed).total_seconds() > 10:
        _fail("freshness")
    replay_id = capture["replay_id"]
    key_id = capture["observer_key_id"]
    if not isinstance(replay_id, str) or not _TOKEN.fullmatch(replay_id):
        _fail("replay_id")
    matches = [key for key in keys if type(key) is NativeCaptureKey and key.key_id == key_id]
    if len(matches) != 1:
        _fail("unknown_key")
    key = matches[0]
    if (type(key.secret) is not bytes or len(key.secret) < 32
            or (capture["observer_id"], capture["observer_host"], capture["observer_session_id"])
            != (key.observer_id, key.host, key.observer_session_id)
            or capture["observer_addon_sha256"] != key.expected_addon_sha256
            or capture["observer_addon_mvid"] != key.expected_addon_mvid
            or capture["observer_source_sha256"] != key.expected_source_sha256
            or capture["activation_receipt_digest"] != key.expected_activation_receipt_digest):
        _fail("key_binding")
    replay = (key.observer_id, replay_id)
    if replay in used_replays:
        _fail("replay")
    signature = capture["signature"]
    if type(signature) is not str or not _HEX64.fullmatch(signature):
        _fail("signature")
    expected_signature = hmac.new(key.secret, canonical_native_capture(capture), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_signature, signature):
        _fail("signature")
    used_replays.add(replay)
    # Rebuild a sanitized fixed mapping; never forward unknown UI data.
    return {field: capture[field] for field in sorted(_FIELDS)}


def sign_native_capture(capture: dict[str, Any], secret: bytes) -> str:
    """Test/native producer helper; production key custody is intentionally external."""
    if type(secret) is not bytes or len(secret) < 32:
        _fail("key_material")
    unsigned = dict(capture)
    unsigned["signature"] = ""
    if set(unsigned) != _FIELDS:
        _fail("schema")
    return hmac.new(secret, canonical_native_capture(unsigned), hashlib.sha256).hexdigest()
