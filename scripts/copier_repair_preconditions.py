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
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from copier_coverage_reconcile import (
    CopierExclusion,
    CopierRoute,
    CopierStatePlan,
    DesiredCopierState,
    ExclusionEvidence,
)

_HEX = re.compile(r"^[0-9a-f]{64}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
_MAX_OBSERVATION_AGE_SECONDS = 60
_MAX_EXCLUSION_AGE_SECONDS = 300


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
        entries.append({
            "master": item.master.strip(), "instrument_root": item.instrument_root.strip().upper(),
            "resolved_contract": item.resolved_contract.strip(), "follower": item.follower.strip(),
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
        entries.append({
            "master": item.master.strip(), "instrument_root": item.instrument_root.strip().upper(),
            "resolved_contract": item.resolved_contract.strip(), "follower": item.follower.strip(),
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


@dataclass(frozen=True)
class CopierObservationProvenance:
    """A trusted live-state observation independent of any XML corroboration."""

    source: str
    observation_id: str
    observed_at: datetime
    topology_digest: str
    xml_sha256: str | None = None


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
        }


def bind_copier_repair_precondition(
    *,
    copier_id: str,
    durable_intent_id: str,
    desired: DesiredCopierState,
    exclusions: ExclusionEvidence,
    plan: CopierStatePlan,
    observation: CopierObservationProvenance,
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
    if not isinstance(observation.source, str) or not observation.source.strip() or observation.source.strip().casefold() == "xml":
        raise ValueError("XML is corroboration only; trusted observation source is required")
    if not isinstance(observation.observation_id, str) or not _TOKEN.fullmatch(observation.observation_id.strip()):
        raise ValueError("observation identity is malformed")
    if not isinstance(observation.topology_digest, str) or not _HEX.fullmatch(observation.topology_digest):
        raise ValueError("observed topology digest is malformed")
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
    desired_digest = desired_topology_digest(desired)
    exclusion_digest = exclusion_attestation_digest(exclusions)
    repair_digest = plan_digest(plan)
    if desired.exclusion_source != exclusions.source.strip():
        raise ValueError("desired exclusion source does not match attestation")
    if _desired_exclusion_values(desired) != _exclusion_values(exclusions):
        raise ValueError("desired exclusions do not match attestation")
    if type(plan) is not CopierStatePlan or plan.excluded != desired.exclusions:
        raise ValueError("repair plan exclusions do not match desired state")
    for digest in (desired_digest, exclusion_digest, repair_digest):
        if not _HEX.fullmatch(digest):
            raise ValueError("computed copier evidence digest is malformed")
    return CopierRepairPrecondition(
        copier_id.strip(), durable_intent_id.strip(), desired_digest, exclusion_digest, repair_digest,
        observation.topology_digest, observation.source.strip(), observation.observation_id.strip(),
        observed_at, observation.xml_sha256, evidence_id.strip(),
    )


def validate_copier_repair_precondition(
    binding: CopierRepairPrecondition,
    *,
    copier_id: str,
    durable_intent_id: str,
    desired: DesiredCopierState,
    exclusions: ExclusionEvidence,
    plan: CopierStatePlan,
    now: datetime,
) -> bool:
    """Recompute every binding digest and freshness check before capability use."""
    if type(binding) is not CopierRepairPrecondition:
        return False
    try:
        expected = bind_copier_repair_precondition(
            copier_id=copier_id, durable_intent_id=durable_intent_id, desired=desired,
            exclusions=exclusions, plan=plan,
            observation=CopierObservationProvenance(
                binding.observation_source, binding.observation_id, binding.observed_at,
                binding.observed_topology_digest, binding.xml_sha256,
            ), evidence_id=binding.evidence_id, now=now,
        )
    except (TypeError, ValueError):
        return False
    return expected == binding
