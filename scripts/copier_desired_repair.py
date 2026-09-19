#!/usr/bin/env python3
"""Detect and idempotently repair copier drift from Ralph desired state (#1617).

Desired routes come from eligible Ralph seats plus attested exclusions — never
from CopyTrading.xml. Observed tabs are typed CopierTab values (XML is only a
parser input for current armed state). Repair writes exact follower ``onoff``
nodes and never issues a global order-cancel webhook.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from copier_coverage_reconcile import (
    CopierExclusion,
    CopierRouteDiff,
    CopierStatePlan,
    CopierTab,
    ExclusionEvidence,
    Seat,
    _ACCOUNT_ELEMENT,
    _same_contract,
    build_desired_state,
    parse_copier_tabs,
    plan_copier_state,
    resolve_executor_contracts,
    symbol_root_from_copier_instrument,
)

_APPLY_ACTIONS = frozenset({"arm_follower", "disarm_follower"})
_SIM_PREFIX = re.compile(r"^Sim", re.IGNORECASE)
DETECTION_SLA_SECONDS = 30


@dataclass(frozen=True)
class RepairCycleResult:
    plan: CopierStatePlan
    repaired_xml: str | None
    repaired_actions: tuple[str, ...]
    elapsed_seconds: float
    converged_after: bool

    @property
    def within_sla(self) -> bool:
        return self.elapsed_seconds <= DETECTION_SLA_SECONDS


def load_exclusion_evidence(raw: str, *, now: datetime | None = None) -> ExclusionEvidence:
    """Parse attested exclusions. Omission cannot mean exclude-none."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("exclusion attestation is not JSON") from exc
    if type(payload) is not dict:
        raise ValueError("exclusion attestation is malformed")
    source = payload.get("source")
    attested_raw = payload.get("attested_at")
    entries_raw = payload.get("entries", [])
    if not isinstance(source, str) or not source.strip():
        raise ValueError("exclusion attestation has no source")
    if not isinstance(attested_raw, str) or not attested_raw.strip():
        raise ValueError("exclusion attestation has no timestamp")
    try:
        attested_at = datetime.fromisoformat(attested_raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("exclusion attestation timestamp is malformed") from exc
    if attested_at.tzinfo is None:
        raise ValueError("exclusion attestation timestamp must be timezone-aware")
    if type(entries_raw) is not list:
        raise ValueError("exclusion attestation entries are malformed")
    entries: list[CopierExclusion] = []
    for item in entries_raw:
        if type(item) is not dict:
            raise ValueError("exclusion attestation entry is malformed")
        try:
            entries.append(CopierExclusion(
                str(item["master"]), str(item["instrument_root"]),
                str(item["resolved_contract"]), str(item["follower"]), str(item["reason"]),
            ))
        except KeyError as exc:
            raise ValueError("exclusion attestation entry is missing identity") from exc
    return ExclusionEvidence(source.strip(), tuple(entries), declared=True, attested_at=attested_at)


def contracts_from_tabs(tabs: Sequence[CopierTab]) -> dict[tuple[str, str], str]:
    """Use observed tab contracts as the current-contract map for desired state."""
    contracts: dict[tuple[str, str], str] = {}
    for tab in tabs:
        root = symbol_root_from_copier_instrument(tab.instrument)
        if not root:
            raise ValueError("observed copier tab has a blank instrument root")
        key = (tab.master.strip(), root)
        if key in contracts and contracts[key] != tab.instrument.strip():
            raise ValueError(f"ambiguous current contract for {key}")
        contracts[key] = tab.instrument.strip()
    return contracts


def _exact_follower_nodes(root: ElementTree.Element, diff: CopierRouteDiff) -> list[ElementTree.Element]:
    matches: list[ElementTree.Element] = []
    for node in root.iter("ApexCopierRootNode"):
        controls = node.find("Controls")
        if controls is None:
            continue
        master = (controls.findtext("account") or "").strip()
        instrument = (controls.findtext("instrument") or "").strip()
        if master != diff.route.master.strip():
            continue
        if symbol_root_from_copier_instrument(instrument) != diff.route.instrument_root:
            continue
        if not _same_contract(instrument, diff.route.resolved_contract):
            continue
        for account_node in node:
            if not _ACCOUNT_ELEMENT.fullmatch(account_node.tag):
                continue
            account = (account_node.findtext("account") or "").strip()
            if account.casefold() != diff.route.follower.strip().casefold():
                continue
            matches.append(account_node)
    return matches


def apply_exact_onoff_repairs(xml_text: str, plan: CopierStatePlan, *, simulation_only: bool = True) -> str:
    """Set exact follower onoff nodes. Never cancels orders or creates tabs."""
    if type(plan) is not CopierStatePlan:
        raise ValueError("repair plan is malformed")
    if not xml_text or not xml_text.strip():
        raise ValueError("copier XML is empty")
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise ValueError(f"copier XML is unparseable: {exc}") from exc
    applied = 0
    for diff in plan.diffs:
        if type(diff) is not CopierRouteDiff or diff.action not in _APPLY_ACTIONS:
            continue
        if simulation_only and not (
            _SIM_PREFIX.match(diff.route.master) and _SIM_PREFIX.match(diff.route.follower)
        ):
            raise ValueError("refusing non-simulation copier repair")
        nodes = _exact_follower_nodes(root, diff)
        if len(nodes) != 1:
            raise ValueError(f"exact follower node is missing or ambiguous for {diff.route.key}")
        onoff = nodes[0].find("onoff")
        if onoff is None:
            onoff = ElementTree.SubElement(nodes[0], "onoff")
        onoff.text = "true" if diff.action == "arm_follower" else "false"
        applied += 1
    applyable = [diff for diff in plan.diffs if diff.action in _APPLY_ACTIONS]
    if applyable and applied != len(applyable):
        raise ValueError("repair did not apply every exact arm/disarm action")
    return ElementTree.tostring(root, encoding="unicode")


def run_repair_cycle(
    seats: Sequence[Seat],
    xml_text: str,
    exclusions: ExclusionEvidence,
    *,
    apply: bool,
    simulation_only: bool = True,
    now: datetime | None = None,
) -> RepairCycleResult:
    """Detect drift and optionally apply exact onoff repairs in one shot."""
    started = time.monotonic()
    clock = now if now is not None else datetime.now(timezone.utc)
    tabs = parse_copier_tabs(xml_text)
    # The order-path resolver is the sole forward contract authority.  Observed
    # copier XML is evidence to compare against desired state, never an input to
    # desired state itself; otherwise a stale tab certifies its own stale month.
    desired = build_desired_state(
        seats,
        resolve_executor_contracts(seats, ref_date=clock),
        exclusions,
        observed_at=clock,
    )
    plan = plan_copier_state(desired, tabs)
    repaired_xml = None
    repaired_actions: tuple[str, ...] = ()
    if apply:
        applyable = tuple(diff.action for diff in plan.diffs if diff.action in _APPLY_ACTIONS)
        if applyable:
            repaired_xml = apply_exact_onoff_repairs(xml_text, plan, simulation_only=simulation_only)
            repaired_actions = applyable
            tabs = parse_copier_tabs(repaired_xml)
            plan_after = plan_copier_state(desired, tabs)
            # Arm/disarm is only one supported mutation class.  A missing tab,
            # wrong contract, absent follower, or manual-review diff is still
            # unconverged and must keep the timer/wrapper failed closed.
            converged = plan_after.converged
            elapsed = time.monotonic() - started
            return RepairCycleResult(plan_after, repaired_xml, repaired_actions, elapsed, converged)
    elapsed = time.monotonic() - started
    return RepairCycleResult(plan, repaired_xml, repaired_actions, elapsed, plan.converged)


def _load_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml-file", required=True)
    parser.add_argument("--exclusions-file", required=True)
    parser.add_argument("--seats-json", required=True, help="fixture seats JSON; production wiring uses load_db_state")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--allow-funded", action="store_true")
    parser.add_argument("--write-xml", default="")
    args = parser.parse_args(argv)
    if args.apply and not args.write_xml:
        raise SystemExit("apply requires --write-xml so repaired XML cannot be discarded")
    seats_raw = json.loads(_load_text(args.seats_json))
    seats = [Seat(**item) for item in seats_raw]
    xml_text = _load_text(args.xml_file)
    exclusions = load_exclusion_evidence(_load_text(args.exclusions_file))
    result = run_repair_cycle(
        seats, xml_text, exclusions, apply=args.apply, simulation_only=not args.allow_funded,
    )
    payload = {
        "converged": result.converged_after,
        "within_sla": result.within_sla,
        "elapsed_seconds": round(result.elapsed_seconds, 6),
        "repaired_actions": list(result.repaired_actions),
        "diffs": [
            {"status": diff.status, "action": diff.action, "master": diff.route.master,
             "follower": diff.route.follower, "contract": diff.route.resolved_contract}
            for diff in result.plan.diffs
        ],
    }
    print(json.dumps(payload, sort_keys=True))
    if args.apply and args.write_xml and result.repaired_xml is not None:
        Path(args.write_xml).write_text(result.repaired_xml, encoding="utf-8")
    # Detection speed is not convergence.  Missing tabs, wrong contracts, or
    # unsupported repairs must remain a non-zero timer result even when the
    # comparison itself completed inside the 30-second SLA.
    return 0 if result.within_sla and result.converged_after else 2


if __name__ == "__main__":
    raise SystemExit(main())
