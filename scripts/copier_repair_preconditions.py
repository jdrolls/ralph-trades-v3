#!/usr/bin/env python3
"""Pure durable binding for a bounded copier-repair capability.

This module does not read or write NinjaTrader state and does not execute a
repair.  It binds the exact planner output and a separately sourced live
observation to the copier target and durable intent identity.  An XML digest
may corroborate an observation, but XML alone is never an observation source.
The returned immutable record is suitable for a guarded durable precondition
store; callers must persist it before requesting ``copier_repair``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol, Sequence

from copier_coverage_reconcile import (
    CopierExclusion,
    CopierFollower,
    CopierRoute,
    CopierStatePlan,
    CopierTab,
    DesiredCopierState,
    ExclusionEvidence,
    canonical_nt_contract,
)

_HEX = re.compile(r"^[0-9a-f]{64}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_MAX_OBSERVATION_AGE_SECONDS = 10
_MAX_EXCLUSION_AGE_SECONDS = 300
_AUTHENTICATED_OBSERVATION_SOURCES = frozenset({"windows_uia"})


def _utc(value: datetime) -> datetime | None:
    if type(value) is not datetime or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _route_value(route: CopierRoute) -> dict[str, str]:
    if type(route) is not CopierRoute or not all(
        type(value) is str and value.strip()
        for value in (route.master, route.instrument_root, route.resolved_contract, route.follower,
                      route.firm, route.live_strategy_id, route.pfa_id)
    ):
        raise ValueError("copier route identity is malformed")
    return {
        "master": route.master.strip(),
        "instrument_root": route.instrument_root.strip().upper(),
        "resolved_contract": route.resolved_contract.strip(),
        "follower": route.follower.strip(),
        "firm": route.firm.strip(),
        "live_strategy_id": route.live_strategy_id.strip(),
        "pfa_id": route.pfa_id.strip(),
    }


def desired_topology_digest(desired: DesiredCopierState) -> str:
    """Hash every exact desired route identity, including contract and PFA."""
    if type(desired) is not DesiredCopierState:
        raise ValueError("desired copier state is malformed")
    routes = sorted((_route_value(route) for route in desired.routes), key=lambda item: (
        item["master"], item["instrument_root"], item["resolved_contract"], item["follower"],
    ))
    return _digest({"version": "copier-topology-v1", "routes": routes})


def exclusion_attestation_digest(evidence: ExclusionEvidence) -> str:
    """Hash exclusion source, timestamp, reason, and every exact exclusion."""
    if type(evidence) is not ExclusionEvidence or evidence.declared is not True:
        raise ValueError("exclusion attestation is required")
    attested_at = _utc(evidence.attested_at)
    if attested_at is None or not isinstance(evidence.source, str) or not evidence.source.strip():
        raise ValueError("exclusion attestation provenance is malformed")
    entries = _exclusion_values(evidence)
    return _digest({
        "version": "copier-exclusions-v1", "source": evidence.source.strip(),
        "attested_at": attested_at.isoformat(), "entries": entries,
    })


def _exclusion_values(evidence: ExclusionEvidence) -> list[dict[str, str]]:
    """Return the canonical exact exclusion entries used by all bindings."""
    if type(evidence) is not ExclusionEvidence:
        raise ValueError("exclusion attestation is malformed")
    entries: list[dict[str, str]] = []
    for item in evidence.entries:
        if type(item) is not CopierExclusion or not all(
            type(value) is str and value.strip()
            for value in (item.master, item.instrument_root, item.resolved_contract, item.follower, item.reason)
        ):
            raise ValueError("exclusion attestation entry is malformed")
        contract = canonical_nt_contract(item.resolved_contract)
        if not contract or not contract.startswith(f"{item.instrument_root.strip().upper()} "):
            raise ValueError("exclusion attestation contract is malformed")
        entries.append({
            "master": item.master.strip(), "instrument_root": item.instrument_root.strip().upper(),
            "resolved_contract": contract, "follower": item.follower.strip(),
            "reason": item.reason.strip(),
        })
    entries.sort(key=lambda item: (item["master"], item["instrument_root"], item["resolved_contract"], item["follower"]))
    return entries


def _desired_exclusion_values(desired: DesiredCopierState) -> list[dict[str, str]]:
    if type(desired) is not DesiredCopierState:
        raise ValueError("desired copier state is malformed")
    entries: list[dict[str, str]] = []
    for item in desired.exclusions:
        if type(item) is not CopierExclusion or not all(
            type(value) is str and value.strip()
            for value in (item.master, item.instrument_root, item.resolved_contract, item.follower, item.reason)
        ):
            raise ValueError("desired exclusion is malformed")
        contract = canonical_nt_contract(item.resolved_contract)
        if not contract or not contract.startswith(f"{item.instrument_root.strip().upper()} "):
            raise ValueError("desired exclusion contract is malformed")
        entries.append({
            "master": item.master.strip(), "instrument_root": item.instrument_root.strip().upper(),
            "resolved_contract": contract, "follower": item.follower.strip(),
            "reason": item.reason.strip(),
        })
    entries.sort(key=lambda item: (item["master"], item["instrument_root"], item["resolved_contract"], item["follower"]))
    return entries


def plan_digest(plan: CopierStatePlan) -> str:
    """Hash the exact bounded actions and route identities in a planner result."""
    if type(plan) is not CopierStatePlan:
        raise ValueError("copier state plan is malformed")
    diffs = []
    for diff in plan.diffs:
        if type(diff.route) is not CopierRoute or not all(type(value) is str for value in (diff.status, diff.detail, diff.action)):
            raise ValueError("copier state plan contains a malformed diff")
        if diff.status in {"excluded_route_armed", "orphan_armed_tab"} and diff.action in {"disarm_follower", "manual_review"}:
            route = {
                "master": diff.route.master.strip(),
                "instrument_root": diff.route.instrument_root.strip().upper(),
                "resolved_contract": diff.route.resolved_contract.strip(),
                "follower": diff.route.follower.strip(),
                "kind": "excluded_route" if diff.status == "excluded_route_armed" else "orphan_route",
            }
            if not all(isinstance(route[key], str) and route[key] for key in route):
                raise ValueError("excluded disarm route identity is malformed")
        else:
            route = _route_value(diff.route)
        diffs.append({"route": route, "status": diff.status, "detail": diff.detail, "action": diff.action})
    diffs.sort(key=lambda item: (item["route"]["master"], item["route"]["instrument_root"], item["route"]["follower"], item["status"], item["action"]))
    excluded = []
    for item in plan.excluded:
        if type(item) is not CopierExclusion or not all(
            type(value) is str and value.strip()
            for value in (item.master, item.instrument_root, item.resolved_contract, item.follower, item.reason)
        ):
            raise ValueError("copier state plan contains a malformed exclusion")
        excluded.append({
            "master": item.master.strip(), "instrument_root": item.instrument_root.strip().upper(),
            "resolved_contract": item.resolved_contract.strip(), "follower": item.follower.strip(),
            "reason": item.reason.strip(),
        })
    excluded.sort(key=lambda item: (item["master"], item["instrument_root"], item["resolved_contract"], item["follower"]))
    return _digest({"version": "copier-plan-v1", "diffs": diffs, "excluded": excluded})


def observed_topology_digest(tabs: Sequence[CopierTab]) -> str:
    """Hash the exact typed observed copier topology, including on/off state."""
    if type(tabs) not in (tuple, list) or not tabs:
        raise ValueError("observed copier topology is empty or malformed")
    values: list[dict[str, Any]] = []
    for tab in tabs:
        if type(tab) is not CopierTab or not isinstance(tab.master, str) or not tab.master.strip() \
                or not isinstance(tab.instrument, str) or not tab.instrument.strip():
            raise ValueError("observed copier tab is malformed")
        followers: list[dict[str, Any]] = []
        for follower in tab.followers:
            if type(follower) is not CopierFollower or not isinstance(follower.account, str) \
                    or not follower.account.strip() or type(follower.on) is not bool:
                raise ValueError("observed copier follower is malformed")
            followers.append({"account": follower.account.strip(), "on": follower.on})
        values.append({"master": tab.master.strip(), "instrument": tab.instrument.strip(), "followers": followers})
    values.sort(key=lambda item: (item["master"], item["instrument"], str(item["followers"])))
    return _digest({"version": "copier-observation-v1", "tabs": values})


def _recompute_plan(desired: DesiredCopierState, tabs: Sequence[CopierTab]) -> CopierStatePlan:
    """Recompute actions from the reviewed planner; caller plans are untrusted."""
    from copier_coverage_reconcile import plan_copier_state

    return plan_copier_state(desired, tabs)


@dataclass(frozen=True)
class CopierObservationProvenance:
    """A trusted live-state observation independent of any XML corroboration."""

    source: str
    observation_id: str
    observed_at: datetime
    topology_digest: str
    xml_sha256: str | None = None
    key_id: str | None = None
    observer_id: str | None = None
    host: str | None = None
    session_id: str | None = None
    replay_key: str | None = None
    claim_id: str | None = None
    signature: str | None = None
    desired_topology_digest: str | None = None
    exclusion_attestation_digest: str | None = None
    repair_plan_digest: str | None = None


class CopierObservationVerifier(Protocol):
    """Verify an authenticated observer receipt bound to exact typed tabs."""

    def verify(
        self,
        *,
        copier_id: str,
        observation: CopierObservationProvenance,
        tabs: Sequence[CopierTab],
        durable_intent_id: str,
    ) -> bool:
        """Validate signed/durable provenance; labels and XML are not auth."""
        ...


@dataclass(frozen=True)
class ObserverKeyBinding:
    """Pinned observer key and the host/session scope it may attest."""

    key_id: str
    secret: bytes
    observer_id: str
    host: str
    session_id: str


class HmacObserverReceiptVerifier:
    """Verify signed observer receipts and reject replayed claims in-process.

    Production must construct this registry from the separately provisioned
    observer-key store.  It deliberately has no fallback key or source-label
    trust.  Durable replay persistence belongs to the capability store; the
    in-process set closes duplicate use within one verifier lifetime.
    """

    def __init__(self, keys: Sequence[ObserverKeyBinding]) -> None:
        self._keys = {item.key_id: item for item in keys}
        if len(self._keys) != len(tuple(keys)) or any(
            type(item) is not ObserverKeyBinding or len(item.secret) < 32
            for item in keys
        ):
            raise ValueError("observer key registry is malformed")
        self._used_replays: set[tuple[str, str]] = set()

    def verify(self, *, copier_id: str, observation: CopierObservationProvenance,
               tabs: Sequence[CopierTab], durable_intent_id: str) -> bool:
        key = self._keys.get(observation.key_id)
        if key is None or not isinstance(observation.signature, str):
            return False
        if (observation.observer_id, observation.host, observation.session_id) != (
            key.observer_id, key.host, key.session_id
        ):
            return False
        if observation.replay_key is None or observation.claim_id is None:
            return False
        replay = (observation.observer_id, observation.replay_key)
        if replay in self._used_replays:
            return False
        if observation.topology_digest != observed_topology_digest(tabs):
            return False
        payload = _observer_payload(copier_id, durable_intent_id, observation)
        expected = hmac.new(key.secret, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, observation.signature):
            return False
        self._used_replays.add(replay)
        return True


def _observer_payload(copier_id: str, durable_intent_id: str,
                      observation: CopierObservationProvenance) -> bytes:
    value = {
        "version": "copier-observer-receipt-v1", "copier_id": copier_id,
        "durable_intent_id": durable_intent_id, "key_id": observation.key_id,
        "observer_id": observation.observer_id, "host": observation.host,
        "session_id": observation.session_id, "replay_key": observation.replay_key,
        "claim_id": observation.claim_id, "observation_id": observation.observation_id,
        # PostgreSQL canonicalizes timestamptz to UTC with six fractional
        # digits.  Always emit the same representation, including `.000000`
        # for whole-second observations, so Python and the durable verifier
        # sign identical bytes.
        "observed_at": _utc(observation.observed_at).isoformat(timespec="microseconds"),
        "desired_topology_digest": observation.desired_topology_digest,
        "exclusion_attestation_digest": observation.exclusion_attestation_digest,
        "observation_source": observation.source,
        "repair_plan_digest": observation.repair_plan_digest,
        "topology_digest": observation.topology_digest,
        "version": "copier-observer-receipt-v1",
        "xml_sha256": observation.xml_sha256,
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_observer_receipt(copier_id: str, durable_intent_id: str,
                          observation: CopierObservationProvenance, secret: bytes) -> str:
    """Create the canonical HMAC for tests or the reviewed observer producer."""
    if type(secret) is not bytes or len(secret) < 32 or _utc(observation.observed_at) is None:
        raise ValueError("observer signing inputs are malformed")
    return hmac.new(secret, _observer_payload(copier_id, durable_intent_id, observation), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class CopierRepairPrecondition:
    """Immutable record to persist before a typed copier-repair request."""

    copier_id: str
    durable_intent_id: str
    desired_topology_digest: str
    exclusion_attestation_digest: str
    repair_plan_digest: str
    observed_topology_digest: str
    observation_source: str
    observation_id: str
    observed_at: datetime
    xml_sha256: str | None
    evidence_id: str
    observer_key_id: str | None = None
    observer_id: str | None = None
    observer_host: str | None = None
    observer_session_id: str | None = None
    observer_replay_key: str | None = None
    observer_claim_id: str | None = None
    observer_signature: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "copier_id": self.copier_id,
            "durable_intent_id": self.durable_intent_id,
            "desired_topology_digest": self.desired_topology_digest,
            "exclusion_attestation_digest": self.exclusion_attestation_digest,
            "repair_plan_digest": self.repair_plan_digest,
            "observed_topology_digest": self.observed_topology_digest,
            "observation_source": self.observation_source,
            "observation_id": self.observation_id,
            "observed_at": self.observed_at.astimezone(timezone.utc).isoformat(),
            "xml_sha256": self.xml_sha256,
            "evidence_id": self.evidence_id,
            "observer_key_id": self.observer_key_id,
            "observer_id": self.observer_id,
            "observer_host": self.observer_host,
            "observer_session_id": self.observer_session_id,
            "observer_replay_key": self.observer_replay_key,
            "observer_claim_id": self.observer_claim_id,
            "observer_signature": self.observer_signature,
        }


def bind_copier_repair_precondition(
    *,
    copier_id: str,
    durable_intent_id: str,
    desired: DesiredCopierState,
    exclusions: ExclusionEvidence,
    plan: CopierStatePlan,
    tabs: Sequence[CopierTab],
    observation: CopierObservationProvenance,
    observer_verifier: CopierObservationVerifier,
    evidence_id: str,
    now: datetime,
) -> CopierRepairPrecondition:
    """Validate and bind exact planner and observation evidence.

    The caller must supply a non-XML trusted observation.  This function only
    validates values and returns a record; it has no persistence or execution
    side effect.
    """
    now_utc = _utc(now)
    observed_at = _utc(observation.observed_at) if type(observation) is CopierObservationProvenance else None
    if now_utc is None or observed_at is None:
        raise ValueError("copier precondition times must be timezone-aware")
    if not isinstance(copier_id, str) or not _TOKEN.fullmatch(copier_id.strip()):
        raise ValueError("copier identity is malformed")
    if not isinstance(durable_intent_id, str) or not _TOKEN.fullmatch(durable_intent_id.strip()):
        raise ValueError("durable intent identity is malformed")
    if not isinstance(evidence_id, str) or not _TOKEN.fullmatch(evidence_id.strip()):
        raise ValueError("copier evidence identity is malformed")
    if not isinstance(observation.source, str) or observation.source.strip() not in _AUTHENTICATED_OBSERVATION_SOURCES:
        raise ValueError("XML is corroboration only; trusted observation source is required")
    if not isinstance(observation.observation_id, str) or not _TOKEN.fullmatch(observation.observation_id.strip()):
        raise ValueError("observation identity is malformed")
    observed_digest = observed_topology_digest(tabs)
    if observation.topology_digest != observed_digest:
        raise ValueError("observed topology digest does not match typed observation")
    if observation.xml_sha256 is not None and (not isinstance(observation.xml_sha256, str) or not _HEX.fullmatch(observation.xml_sha256)):
        raise ValueError("XML corroboration digest is malformed")
    observation_age = (now_utc - observed_at).total_seconds()
    if observation_age < 0 or observation_age > _MAX_OBSERVATION_AGE_SECONDS:
        raise ValueError("copier observation is stale")
    attested_at = _utc(exclusions.attested_at) if type(exclusions) is ExclusionEvidence else None
    if attested_at is None:
        raise ValueError("exclusion attestation is malformed")
    exclusion_age = (now_utc - attested_at).total_seconds()
    if exclusion_age < 0 or exclusion_age > _MAX_EXCLUSION_AGE_SECONDS:
        raise ValueError("exclusion attestation is stale")
    recomputed_plan = _recompute_plan(desired, tabs)
    if plan_digest(plan) != plan_digest(recomputed_plan):
        raise ValueError("repair plan does not match observed topology")
    desired_digest = desired_topology_digest(desired)
    exclusion_digest = exclusion_attestation_digest(exclusions)
    repair_digest = plan_digest(plan)
    if desired.exclusion_source != exclusions.source.strip():
        raise ValueError("desired exclusion source does not match attestation")
    if _desired_exclusion_values(desired) != _exclusion_values(exclusions):
        raise ValueError("desired exclusions do not match attestation")
    if type(plan) is not CopierStatePlan or plan.excluded != desired.exclusions:
        raise ValueError("repair plan exclusions do not match desired state")
    if (observation.desired_topology_digest, observation.exclusion_attestation_digest,
            observation.repair_plan_digest) != (desired_digest, exclusion_digest, repair_digest):
        raise ValueError("authenticated observer receipt is not bound to authorization digests")
    if not hasattr(observer_verifier, "verify"):
        raise ValueError("authenticated observer verifier is required")
    try:
        verified = observer_verifier.verify(
            copier_id=copier_id.strip(), observation=observation, tabs=tuple(tabs),
            durable_intent_id=durable_intent_id.strip(),
        )
    except Exception as exc:
        raise ValueError("authenticated observer receipt verification failed") from exc
    if type(verified) is not bool or verified is not True:
        raise ValueError("authenticated observer receipt verification failed")
    for digest in (desired_digest, exclusion_digest, repair_digest):
        if not _HEX.fullmatch(digest):
            raise ValueError("computed copier evidence digest is malformed")
    return CopierRepairPrecondition(
        copier_id.strip(), durable_intent_id.strip(), desired_digest, exclusion_digest, repair_digest,
        observed_digest, observation.source.strip(), observation.observation_id.strip(),
        observed_at, observation.xml_sha256, evidence_id.strip(), observation.key_id,
        observation.observer_id, observation.host, observation.session_id,
        observation.replay_key, observation.claim_id, observation.signature,
    )


def validate_copier_repair_precondition(
    binding: CopierRepairPrecondition,
    *,
    copier_id: str,
    durable_intent_id: str,
    desired: DesiredCopierState,
    exclusions: ExclusionEvidence,
    plan: CopierStatePlan,
    tabs: Sequence[CopierTab],
    observer_verifier: CopierObservationVerifier,
    now: datetime,
) -> bool:
    """Recompute every binding digest and freshness check before capability use."""
    if type(binding) is not CopierRepairPrecondition:
        return False
    try:
        expected = bind_copier_repair_precondition(
            copier_id=copier_id, durable_intent_id=durable_intent_id, desired=desired,
            exclusions=exclusions, plan=plan, tabs=tabs,
            observation=CopierObservationProvenance(
                binding.observation_source, binding.observation_id, binding.observed_at,
                binding.observed_topology_digest, binding.xml_sha256,
                binding.observer_key_id, binding.observer_id, binding.observer_host,
                binding.observer_session_id, binding.observer_replay_key,
                binding.observer_claim_id, binding.observer_signature,
                binding.desired_topology_digest, binding.exclusion_attestation_digest,
                binding.repair_plan_digest,
            ), observer_verifier=observer_verifier, evidence_id=binding.evidence_id, now=now,
        )
    except (TypeError, ValueError):
        return False
    return expected == binding
