#!/usr/bin/env python3
"""Fail-closed Apex Copier tab coverage reconciler (#1380).

The pure parser and evaluator are intentionally independent of SSH and Postgres so
that an unreadable NinjaTrader workspace can never look like a clean evaluation.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from datetime import date, datetime, timedelta, timezone
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Collection, Mapping, Optional, Sequence


_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENGINE_DIR = _REPO_ROOT / "engine"
if str(_ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR))

from src.live.stale_tick_detector import canonical_nt_contract

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

# #2200: entitlement resolution is shared with the reject learner, never re-implemented.
from product_permissions import (  # noqa: E402
    ProductPermissions,
    db_session as _product_permissions_session,
    load_product_permissions,
    resolve_permission,
)


_ACCOUNT_ELEMENT = re.compile(r"^Account\d+$")
_TRUE = "true"


@dataclass(frozen=True)
class CopierFollower:
    account: str
    on: bool


@dataclass(frozen=True)
class CopierTab:
    master: str
    instrument: str
    followers: tuple[CopierFollower, ...]


@dataclass(frozen=True)
class Seat:
    live_strategy_id: str
    master: str
    instrument_id: str
    pfa_id: str
    follower: str
    firm: str
    status: str
    eval_start_date: Optional[object]
    role: Optional[str] = None
    execution_status: Optional[str] = None
    account_active: Optional[bool] = None

    @property
    def instrument_root(self) -> str:
        return symbol_root_from_instrument_id(self.instrument_id)


@dataclass(frozen=True)
class FirmInstrumentPolicy:
    firm: str
    symbol: str
    state: str


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str
    severity: str


@dataclass(frozen=True)
class Evaluation:
    critical: tuple[Finding, ...]
    warning: tuple[Finding, ...]
    seats: int
    tabs: int


@dataclass(frozen=True)
class CopierExclusion:
    """One deliberate, exact route exclusion.

    Exclusions are evidence, rather than a property inferred from the observed
    XML.  The contract is included deliberately: excluding a rolled contract
    must not suppress the next contract for the same master/follower pair.
    """

    master: str
    instrument_root: str
    resolved_contract: str
    follower: str
    reason: str


@dataclass(frozen=True)
class ExclusionEvidence:
    """Attested source for deliberate exclusions, including an explicit empty set."""

    source: str
    entries: tuple[CopierExclusion, ...] = ()
    declared: bool = True
    attested_at: Optional[datetime] = None


@dataclass(frozen=True)
class CopierRoute:
    master: str
    instrument_root: str
    resolved_contract: str
    follower: str
    firm: str
    live_strategy_id: str
    pfa_id: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (
            self.master.strip(), self.instrument_root,
            self.resolved_contract, self.follower.strip().casefold(),
        )


@dataclass(frozen=True)
class DesiredCopierState:
    routes: tuple[CopierRoute, ...]
    exclusions: tuple[CopierExclusion, ...]
    exclusion_source: str


@dataclass(frozen=True)
class CopierRouteDiff:
    route: CopierRoute
    status: str
    detail: str
    action: str


@dataclass(frozen=True)
class CopierStatePlan:
    diffs: tuple[CopierRouteDiff, ...]
    excluded: tuple[CopierExclusion, ...]

    @property
    def converged(self) -> bool:
        return not self.diffs


def normalize_account(name: str) -> str:
    """Normalize the deliberate NT spelling divergence (e.g. Apex3 vs Apex-3)."""
    return re.sub(r"[-_]", "", name.strip().lower())


def symbol_root_from_instrument_id(value: str) -> str:
    """Return the root before the first DB instrument-id dot."""
    return value.strip().split(".", 1)[0].upper()


def symbol_root_from_copier_instrument(value: str) -> str:
    """Return the first whitespace-delimited token from an NT contract string."""
    parts = value.split()
    return parts[0].upper() if parts else ""


def _is_on(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.strip().lower() == _TRUE


# Keep this exact four-status universe aligned with ``load_db_state``'s SQL
# predicate.  The planner is a money-path preflight: statuses not returned by
# the authoritative loader must fail closed rather than broaden eligibility in
# Python (notably pa_pending/payout_received are not currently copier seats).
_ELIGIBLE_PFA_STATUSES = frozenset({"eval", "eval_passed", "pa_active", "funded"})
# DETECTION vs MUTATION split (#2099).  ``load_db_state`` deliberately does NOT
# filter on execution_status: the executor trades any enabled live seat it is
# authorized for (operator_direct grants admit 'pending' seats), so every such
# seat is a money seat for coverage alarms and the --check-seat gate.  This
# narrower set is enforced only by ``build_desired_state``, which feeds the
# automated copier repair (copier_desired_repair.py) — automation must not arm
# or mutate a route for a seat lacking execution evidence.  Callers feeding
# loader output into the planner must filter to this set first.
_ELIGIBLE_EXECUTION_STATUSES = frozenset({"execution_verified", "grandfathered"})

# Apex V4.0 evaluations expire 30 calendar days after eval_start_date, with no
# resets (docs/RALPH_5.0_PRD.md).  Expiry lives only in the operator's head: no
# job ages out evals and the loader keeps an expired 'eval' seat eligible
# forever, so a dead seat can sit in desired state paging coverage alarms long
# after the account died (#1808).  Surface the age as warnings instead — a
# teardown prompt, not a money-path alarm (the coverage checks remain the
# alarm path).  Only Apex has the hard calendar expiry; other firms' evals
# (e.g. Tradeify) are one-time purchases with no time pressure.
_APEX_EVAL_LIFETIME_DAYS = 30
_APEX_EVAL_EXPIRY_HEADSTART_DAYS = 5
_APEX_EVAL_AGE_STATUSES = frozenset({"eval"})


def _coerce_eval_start_date(value: object) -> Optional[date]:
    """Best-effort conversion of the DB eval_start_date fact to a date.

    The loader passes the raw SQLAlchemy value (a ``datetime.date`` for the
    ``date`` column), but seats are also built directly in tests and repair
    tooling with ISO strings.  Anything unparseable returns None so the age
    check degrades to the existing missing/malformed handling rather than
    turning the whole reconcile into a fail-closed error.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _apex_eval_expiry_finding(seat: Seat, today: Optional[date]) -> Optional[Finding]:
    """Warn when an Apex eval seat is approaching or past its 30-day expiry."""
    if today is None or seat.firm.strip().lower() != "apex":
        return None
    if seat.status.strip().lower() not in _APEX_EVAL_AGE_STATUSES:
        return None
    start = _coerce_eval_start_date(seat.eval_start_date)
    if start is None:
        return None
    seat_detail = (
        f"pfa_id={seat.pfa_id} follower={seat.follower} firm={seat.firm} "
        f"master={seat.master} instrument={seat.instrument_root}"
    )
    expiry = start + timedelta(days=_APEX_EVAL_LIFETIME_DAYS)
    days_left = (expiry - today).days
    if days_left > _APEX_EVAL_EXPIRY_HEADSTART_DAYS:
        return None
    window = (
        f"eval_start={start.isoformat()} + {_APEX_EVAL_LIFETIME_DAYS}d = {expiry.isoformat()}"
    )
    if days_left > 0:
        return Finding(
            "eval_expiry_approaching",
            f"{seat_detail} apex eval expires in {days_left}d ({window}); "
            f"plan teardown or confirm renewal",
            "WARNING",
        )
    # days_left == 0 is the expiry date itself: the 30-calendar-day lifetime
    # ends today, so the seat is treated as expired from here on (#1808).
    days_past = -days_left
    when = "today" if days_past == 0 else f"{days_past}d ago"
    return Finding(
        "eval_expired_pending_teardown",
        f"{seat_detail} apex eval expired {when} ({window}); close the "
        f"account so the seat leaves desired state (#1808)",
        "WARNING",
    )


def _route_contract(value: object, root: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is blank")
    contract = canonical_nt_contract(value)
    if not contract or not contract.startswith(f"{root} "):
        raise ValueError(f"{label} is not a valid resolved {root} contract: {value!r}")
    return contract


def resolve_executor_contract(
    instrument_id: str,
    *,
    ref_date: Optional[datetime] = None,
) -> str:
    """Resolve the exact contract the CrossTrade executor will send next.

    Keep this adapter deliberately thin: ``_instrument_for_nt`` is the shared
    production order-path resolver.  Importing it lazily keeps the parser-only
    module usable without initializing the CrossTrade client stack, while any
    missing or unreadable resolver still raises and makes the caller fail closed.
    """
    if not isinstance(instrument_id, str) or not instrument_id.strip():
        raise ValueError("executor contract authority requires an instrument")
    from src.crosstrade.trading import _instrument_for_nt

    root = symbol_root_from_instrument_id(instrument_id)
    resolved = _instrument_for_nt(instrument_id.strip(), ref_date=ref_date)
    return _route_contract(resolved, root, "executor current contract")


def resolve_executor_contracts(
    seats: Sequence[Seat],
    *,
    ref_date: Optional[datetime] = None,
) -> dict[tuple[str, str], str]:
    """Freeze forward contract authority once for one full reconciliation."""
    resolved: dict[tuple[str, str], str] = {}
    for seat in seats:
        if not isinstance(seat, Seat):
            raise ValueError("contract authority input contains a malformed seat")
        key = (normalize_account(seat.master), seat.instrument_root)
        contract = resolve_executor_contract(seat.instrument_id, ref_date=ref_date)
        previous = resolved.get(key)
        if previous is not None and previous != contract:
            raise ValueError(f"conflicting executor contract authority for {key}")
        resolved[key] = contract
    return resolved


def resolve_front_contracts_for_tabs(
    tabs: Sequence[CopierTab],
    *,
    ref_date: Optional[datetime] = None,
    resolver: Callable[..., str] = resolve_executor_contract,
) -> dict[str, str]:
    """Best-effort production front contract per armed tab root (#2099).

    Annotation only — used to tell an operator whether an unrecognized armed
    tab is also stale.  A root the resolver cannot handle is omitted (the
    finding then reports ``front_contract=unresolved``) rather than turning an
    orphan annotation into a fail-closed abort of the whole reconcile.
    """
    roots = sorted({
        symbol_root_from_copier_instrument(tab.instrument)
        for tab in tabs if any(follower.on for follower in tab.followers)
    } - {""})
    resolved: dict[str, str] = {}
    for root in roots:
        try:
            resolved[root] = resolver(f"{root}.v.0", ref_date=ref_date)
        except Exception:  # noqa: BLE001 — annotation degrades, never aborts
            continue
    return resolved


def _route_exclusion_key(item: CopierExclusion) -> tuple[str, str, str, str]:
    root = item.instrument_root.strip().upper()
    return (
        item.master.strip(), root,
        _route_contract(item.resolved_contract, root, "exclusion contract"),
        item.follower.strip().casefold(),
    )


def build_desired_state(
    seats: Sequence[Seat],
    current_contracts: Mapping[tuple[str, str], str],
    exclusions: ExclusionEvidence | None,
    *,
    observed_at: Optional[datetime] = None,
) -> DesiredCopierState:
    """Build exact desired routes from eligible Ralph seats.

    ``exclusions`` is mandatory evidence.  A caller may attest that the set is
    empty, but omission or an un-attested object can never mean "exclude none".
    No observed XML value is consulted while deriving this state.
    """
    if not isinstance(exclusions, ExclusionEvidence) or exclusions.declared is not True:
        raise ValueError("deliberate exclusion evidence is required")
    if not isinstance(exclusions.source, str) or not exclusions.source.strip():
        raise ValueError("deliberate exclusion evidence has no source")
    attested_at = exclusions.attested_at
    if not isinstance(attested_at, datetime) or attested_at.tzinfo is None:
        raise ValueError("fresh exclusion attestation is required")
    now = observed_at if observed_at is not None else datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("observation time must be timezone-aware")
    age_seconds = (now.astimezone(timezone.utc) - attested_at.astimezone(timezone.utc)).total_seconds()
    if age_seconds < 0 or age_seconds > 300:
        raise ValueError("exclusion attestation is stale")

    if not isinstance(current_contracts, Mapping):
        raise ValueError("authoritative current contract evidence is required")
    normalized_exclusions: list[CopierExclusion] = []
    exclusion_keys: set[tuple[str, str, str, str]] = set()
    for item in exclusions.entries:
        if not isinstance(item, CopierExclusion):
            raise ValueError("deliberate exclusion evidence contains a malformed entry")
        if not all(isinstance(value, str) and value.strip() for value in (
            item.master, item.instrument_root, item.follower, item.reason,
        )):
            raise ValueError("deliberate exclusion evidence contains blank identity/reason")
        root = item.instrument_root.strip().upper()
        contract = _route_contract(item.resolved_contract, root, "exclusion contract")
        canonical = CopierExclusion(
            item.master.strip(), root, contract, item.follower.strip(), item.reason.strip(),
        )
        key = _route_exclusion_key(canonical)
        if key in exclusion_keys:
            raise ValueError(f"duplicate deliberate exclusion for {key}")
        exclusion_keys.add(key)
        normalized_exclusions.append(canonical)

    routes: list[CopierRoute] = []
    route_keys: set[tuple[str, str, str, str]] = set()
    matched_exclusion_keys: set[tuple[str, str, str, str]] = set()
    for seat in seats:
        if not isinstance(seat, Seat):
            raise ValueError("desired-state input contains a malformed seat")
        if seat.account_active is not True:
            raise ValueError(f"seat {seat.live_strategy_id} is not on an active account")
        if seat.role != "live":
            raise ValueError(f"seat {seat.live_strategy_id} is not a live seat")
        if seat.execution_status not in _ELIGIBLE_EXECUTION_STATUSES:
            raise ValueError(f"seat {seat.live_strategy_id} is not execution-verified")
        if seat.status.strip().lower() not in _ELIGIBLE_PFA_STATUSES:
            raise ValueError(f"seat {seat.live_strategy_id} has ineligible follower status")
        if not all(isinstance(value, str) and value.strip() for value in (
            seat.master, seat.instrument_id, seat.follower, seat.firm,
        )):
            raise ValueError(f"seat {seat.live_strategy_id} has blank route identity")
        root = seat.instrument_root
        for exclusion in normalized_exclusions:
            if (
                normalize_account(exclusion.master) == normalize_account(seat.master)
                and exclusion.instrument_root == root
                and normalize_account(exclusion.follower) == normalize_account(seat.follower)
                and (
                    exclusion.master != seat.master.strip()
                    or exclusion.follower.strip().casefold() != seat.follower.strip().casefold()
                )
            ):
                raise ValueError("exclusion identity mismatch: account spelling is not exact")
        if not root:
            raise ValueError(f"seat {seat.live_strategy_id} has blank instrument root")
        # ``resolve_executor_contracts`` canonicalizes the account component so
        # equivalent NT spellings cannot create two contract authorities.  Keep
        # accepting the exact-account fixture shape used by older callers, but
        # prefer the production resolver's canonical key.
        contract_value = current_contracts.get((normalize_account(seat.master), root))
        if contract_value is None:
            contract_value = current_contracts.get((seat.master.strip(), root))
        contract = _route_contract(contract_value, root, "authoritative current contract")
        for exclusion in normalized_exclusions:
            if (
                exclusion.master == seat.master.strip()
                and exclusion.instrument_root == root
                and exclusion.follower.strip().casefold() == seat.follower.strip().casefold()
                and exclusion.resolved_contract != contract
            ):
                raise ValueError("exclusion attestation is stale for the current contract")
        route = CopierRoute(
            seat.master.strip(), root, contract, seat.follower.strip(), seat.firm.strip(),
            seat.live_strategy_id, seat.pfa_id,
        )
        if route.key in route_keys:
            raise ValueError(f"duplicate desired copier route for {route.key}")
        route_keys.add(route.key)
        if route.key in exclusion_keys:
            matched_exclusion_keys.add(route.key)
            continue
        routes.append(route)
    if len(matched_exclusion_keys) != len(normalized_exclusions):
        unmatched = [
            _route_exclusion_key(item) for item in normalized_exclusions
            if _route_exclusion_key(item) not in matched_exclusion_keys
        ]
        raise ValueError(f"deliberate exclusion does not match an eligible seat: {unmatched}")
    return DesiredCopierState(
        tuple(sorted(routes, key=lambda item: item.key)),
        tuple(sorted(normalized_exclusions, key=_route_exclusion_key)),
        exclusions.source.strip(),
    )


def plan_copier_state(
    desired: DesiredCopierState,
    tabs: Sequence[CopierTab],
) -> CopierStatePlan:
    """Compare exact desired routes with observed tabs; produce no side effects."""
    if not isinstance(desired, DesiredCopierState):
        raise ValueError("desired copier state is malformed")
    if not tabs:
        raise ValueError("cannot compare desired state with zero copier tabs")
    for tab in tabs:
        if not isinstance(tab, CopierTab):
            raise ValueError("observed copier state contains a malformed tab")
        if not tab.master.strip() or not tab.instrument.strip():
            raise ValueError("observed copier state contains a blank master/instrument")
        for follower in tab.followers:
            if (
                not isinstance(follower, CopierFollower)
                or not follower.account.strip()
                or type(follower.on) is not bool
            ):
                raise ValueError("observed copier state contains a malformed follower")
    for route in desired.routes:
        if not isinstance(route, CopierRoute):
            raise ValueError("desired copier state contains a malformed route")
        if not all(isinstance(value, str) and value.strip() for value in (
            route.master, route.instrument_root, route.follower, route.firm,
            route.live_strategy_id, route.pfa_id,
        )):
            raise ValueError("desired copier state contains blank route identity")
        if route.instrument_root != route.instrument_root.strip().upper():
            raise ValueError("desired copier state contains a noncanonical instrument root")
        _route_contract(route.resolved_contract, route.instrument_root, "desired contract")
    for exclusion in desired.exclusions:
        if not isinstance(exclusion, CopierExclusion):
            raise ValueError("desired copier state contains a malformed exclusion")
        _route_exclusion_key(exclusion)
    diffs: list[CopierRouteDiff] = []
    for route in desired.routes:
        matching = [
            tab for tab in tabs
            if tab.master.strip() == route.master.strip()
            and symbol_root_from_copier_instrument(tab.instrument) == route.instrument_root
        ]
        normalized_matching = [
            tab for tab in tabs
            if normalize_account(tab.master) == normalize_account(route.master)
            and symbol_root_from_copier_instrument(tab.instrument) == route.instrument_root
        ]
        if any(tab.master.strip() != route.master.strip() for tab in normalized_matching):
            diffs.append(CopierRouteDiff(
                route, "identity_mismatch", "observed master spelling is a normalized near-miss", "manual_review",
            ))
            continue
        if len(matching) > 1:
            raise ValueError(f"ambiguous copier tabs for {route.key}")
        if not matching:
            diffs.append(CopierRouteDiff(route, "missing_tab", "no exact master/instrument tab", "create_tab"))
            continue
        tab = matching[0]
        if not _same_contract(tab.instrument, route.resolved_contract):
            diffs.append(CopierRouteDiff(
                route, "wrong_contract", f"observed={tab.instrument!r} expected={route.resolved_contract!r}",
                "repair_contract",
            ))
            continue
        followers = [
            follower for follower in tab.followers
            if follower.account.strip().casefold() == route.follower.strip().casefold()
        ]
        normalized_followers = [
            follower for follower in tab.followers
            if normalize_account(follower.account) == normalize_account(route.follower)
        ]
        if any(follower.account.strip().casefold() != route.follower.strip().casefold()
               for follower in normalized_followers):
            diffs.append(CopierRouteDiff(
                route, "identity_mismatch", "observed follower spelling is a normalized near-miss", "manual_review",
            ))
            continue
        if len(followers) > 1:
            raise ValueError(f"ambiguous follower entries for {route.key}")
        if not followers:
            diffs.append(CopierRouteDiff(route, "missing_follower", "follower is absent", "add_follower"))
        elif not followers[0].on:
            diffs.append(CopierRouteDiff(route, "follower_off", "exact follower is disarmed", "arm_follower"))
    for exclusion in desired.exclusions:
        normalized_matching = [
            tab for tab in tabs
            if normalize_account(tab.master) == normalize_account(exclusion.master)
            and symbol_root_from_copier_instrument(tab.instrument) == exclusion.instrument_root
        ]
        if any(tab.master.strip() != exclusion.master for tab in normalized_matching):
            route = CopierRoute(exclusion.master, exclusion.instrument_root, exclusion.resolved_contract,
                                exclusion.follower, "", "", "")
            diffs.append(CopierRouteDiff(route, "identity_mismatch", "excluded master spelling is a normalized near-miss", "manual_review"))
            continue
        matching = [
            tab for tab in tabs
            if tab.master.strip() == exclusion.master
            and symbol_root_from_copier_instrument(tab.instrument) == exclusion.instrument_root
            and _same_contract(tab.instrument, exclusion.resolved_contract)
        ]
        if len(matching) > 1:
            raise ValueError(f"ambiguous excluded copier tabs for {_route_exclusion_key(exclusion)}")
        if not matching:
            if normalized_matching:
                route = CopierRoute(exclusion.master, exclusion.instrument_root, exclusion.resolved_contract,
                                    exclusion.follower, "", "", "")
                diffs.append(CopierRouteDiff(route, "identity_mismatch", "excluded master spelling is a normalized near-miss", "manual_review"))
            else:
                route = CopierRoute(exclusion.master, exclusion.instrument_root, exclusion.resolved_contract,
                                    exclusion.follower, "", "", "")
                diffs.append(CopierRouteDiff(route, "excluded_route_missing", "excluded route is absent from observed topology", "manual_review"))
            continue
        followers = [f for f in matching[0].followers if f.account.strip().casefold() == exclusion.follower.strip().casefold()]
        normalized_followers = [
            follower for follower in matching[0].followers
            if normalize_account(follower.account) == normalize_account(exclusion.follower)
        ]
        if any(follower.account.strip().casefold() != exclusion.follower.strip().casefold()
               for follower in normalized_followers):
            route = CopierRoute(exclusion.master, exclusion.instrument_root, exclusion.resolved_contract,
                                exclusion.follower, "", "", "")
            diffs.append(CopierRouteDiff(route, "identity_mismatch", "excluded follower spelling is a normalized near-miss", "manual_review"))
            continue
        if len(followers) > 1:
            raise ValueError(f"ambiguous excluded followers for {_route_exclusion_key(exclusion)}")
        if followers and followers[0].on:
            route = CopierRoute(exclusion.master, exclusion.instrument_root, exclusion.resolved_contract,
                                exclusion.follower, "", "", "")
            diffs.append(CopierRouteDiff(route, "excluded_route_armed", "deliberately excluded follower is armed", "disarm_follower"))
    exact_known_routes = {
        (route.master.strip(), route.instrument_root, route.resolved_contract,
         route.follower.strip().casefold()) for route in desired.routes
    }
    exact_known_routes.update(
        (item.master.strip(), item.instrument_root, item.resolved_contract, item.follower.strip().casefold())
        for item in desired.exclusions
    )
    for tab in tabs:
        root = symbol_root_from_copier_instrument(tab.instrument)
        contract = canonical_nt_contract(tab.instrument)
        if not contract:
            raise ValueError("observed copier tab has an invalid contract")
        for follower in tab.followers:
            identity = (tab.master.strip(), root, contract, follower.account.strip().casefold())
            if follower.on and identity not in exact_known_routes:
                route = CopierRoute(tab.master.strip(), root, contract, follower.account.strip(), "", "", "")
                diffs.append(CopierRouteDiff(route, "orphan_armed_tab", "armed observed follower is outside exact desired topology", "manual_review"))
    return CopierStatePlan(tuple(diffs), desired.exclusions)


def parse_copier_tabs(xml_text: str) -> list[CopierTab]:
    """Parse copier roots, rejecting malformed or empty workspaces loudly."""
    if not xml_text or not xml_text.strip():
        raise ValueError("copier XML is empty")
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise ValueError(f"copier XML is unparseable: {exc}") from exc

    tabs: list[CopierTab] = []
    for node in root.iter("ApexCopierRootNode"):
        controls = node.find("Controls")
        if controls is None:
            raise ValueError("ApexCopierRootNode missing Controls")
        master = (controls.findtext("account") or "").strip()
        instrument = (controls.findtext("instrument") or "").strip()
        if not master or not instrument or not symbol_root_from_copier_instrument(instrument):
            raise ValueError("ApexCopierRootNode has blank master or instrument")
        followers: list[CopierFollower] = []
        for account_node in node:
            if not _ACCOUNT_ELEMENT.fullmatch(account_node.tag):
                continue
            account = (account_node.findtext("account") or "").strip()
            if not account:
                raise ValueError(f"{account_node.tag} has blank follower account")
            followers.append(CopierFollower(account=account, on=_is_on(account_node.findtext("onoff"))))
        tabs.append(CopierTab(master=master, instrument=instrument, followers=tuple(followers)))
    if not tabs:
        raise ValueError("copier XML contains zero ApexCopierRootNode elements")
    return tabs


def _product_permission_finding(
    permissions: ProductPermissions, follower: str, firm: str, root: str, detail: str,
    firm_disallowed: Collection[tuple[str, str]] = (),
) -> Optional[Finding]:
    """#2200: CRITICAL when the follower firm/account is explicitly not entitled.

    Resolution follows the SQL order, #1324 ban included (so a firm-wide permit
    never masks a published ban). Any (firm, product) pair under a #1324 ban is
    already reported as ``firm_disallowed`` and is not paged twice, whatever the
    resolution scope. Unknown (no
    row) is allowed by policy — the same owner decision as the SQL gate.
    """
    resolution = resolve_permission(permissions, firm, follower, root, firm_disallowed)
    banned = {(item_firm.strip().lower(), symbol.strip().upper()) for item_firm, symbol in firm_disallowed}
    if not resolution.denied or (firm.strip().lower(), root.strip().upper()) in banned:
        # The pair already pages as firm_disallowed; never double-page it.
        return None
    return Finding(
        "product_not_permissioned",
        f"{detail} scope={resolution.scope} source={resolution.source}",
        "CRITICAL",
    )


def _matching_tabs(seat: Seat, tabs: Sequence[CopierTab]) -> list[CopierTab]:
    master = normalize_account(seat.master)
    root = seat.instrument_root
    return [
        tab for tab in tabs
        if normalize_account(tab.master) == master
        and symbol_root_from_copier_instrument(tab.instrument) == root
    ]


def _same_contract(left: str, right: str) -> bool:
    left_canonical = canonical_nt_contract(left)
    right_canonical = canonical_nt_contract(right)
    return bool(left_canonical) and left_canonical == right_canonical


def evaluate(
    seats: Sequence[Seat],
    tabs: Sequence[CopierTab],
    policy: Sequence[FirmInstrumentPolicy],
    master_recent_instruments: Mapping[tuple[str, str], str],
    executor_contracts: Mapping[tuple[str, str], str],
    today: Optional[date] = None,
    active_followers: Optional[Collection[str]] = None,
    front_contracts: Optional[Mapping[str, str]] = None,
    product_permissions: Optional[ProductPermissions] = None,
) -> Evaluation:
    """Evaluate all coverage checks without I/O or wall-clock access.

    ``executor_contracts`` must be a frozen snapshot produced from the live
    order-path resolver; historical executions are diagnostics only.
    ``today`` is the caller's clock injection for the Apex eval-age warnings;
    when it is omitted the age checks are skipped entirely.
    ``active_followers`` names every non-blown prop follower (eligible status);
    an armed tab no recognized seat covers that still mirrors to one of them is
    CRITICAL, not a WARNING orphan (#2099).  ``front_contracts`` maps root ->
    production-resolved front contract, used only to annotate such tabs.
    ``product_permissions`` (#2200) adds the entitlement check per seat; None
    skips it (pure callers), an unavailable set is a WARNING, never clean.
    """
    if not tabs:
        raise ValueError("cannot evaluate zero copier tabs")

    critical: list[Finding] = []
    warning: list[Finding] = []
    if product_permissions is not None and not product_permissions.available:
        warning.append(Finding(
            "product_permissions_unavailable", product_permissions.unavailable_reason, "WARNING",
        ))
    disallowed = {
        (item.firm.strip().lower(), item.symbol.strip().upper())
        for item in policy
        if item.state.strip().lower() == "disallowed"
    }
    recent_by_master_root = {
        (normalize_account(master), root.strip().upper()): instrument
        for (master, root), instrument in master_recent_instruments.items()
        if isinstance(master, str) and isinstance(root, str)
        and root.strip() and isinstance(instrument, str) and instrument.strip()
    }
    if not isinstance(executor_contracts, Mapping):
        raise ValueError("executor current contract authority is required")
    current_by_master_root: dict[tuple[str, str], str] = {}
    for (master, root), instrument in executor_contracts.items():
        if not isinstance(master, str) or not isinstance(root, str) or not root.strip():
            raise ValueError("executor current contract authority contains a malformed key")
        canonical_root = root.strip().upper()
        current_by_master_root[(normalize_account(master), canonical_root)] = _route_contract(
            instrument, canonical_root, "executor current contract",
        )
    covered: set[tuple[str, str]] = set()

    for seat in seats:
        root = seat.instrument_root
        matches = _matching_tabs(seat, tabs)
        authority_key = (normalize_account(seat.master), root)
        if authority_key not in current_by_master_root:
            raise ValueError(
                f"executor current contract authority is missing for master={seat.master} "
                f"instrument={root}"
            )
        expected_contract = current_by_master_root[authority_key]
        seat_detail = (
            f"pfa_id={seat.pfa_id} follower={seat.follower} firm={seat.firm} "
            f"master={seat.master} instrument={root}"
        )
        if not matches:
            critical.append(Finding("no_copier_tab", seat_detail, "CRITICAL"))
        else:
            covered.add((normalize_account(seat.master), root))
            follower_on = any(
                follower.account == seat.follower and follower.on
                for tab in matches for follower in tab.followers
            )
            if not follower_on:
                critical.append(Finding("follower_off", seat_detail, "CRITICAL"))

            # The live order-path resolver is the sole forward authority.  A
            # historical fill can explain a mismatch, but can neither certify a
            # stale tab nor make a correctly rolled tab dirty.
            recent = recent_by_master_root.get((normalize_account(seat.master), root))
            wrong_contracts = [
                tab.instrument for tab in matches
                if not _same_contract(tab.instrument, expected_contract)
            ]
            if wrong_contracts:
                history = f" recent_instrument={recent}" if recent else ""
                critical.append(Finding(
                    "contract_month_drift",
                    f"{seat_detail} copier_instrument={wrong_contracts[0]} "
                    f"expected_instrument={expected_contract}{history}",
                    "CRITICAL",
                ))

        if (seat.firm.strip().lower(), root) in disallowed:
            critical.append(Finding("firm_disallowed", seat_detail, "CRITICAL"))
        if product_permissions is not None and product_permissions.available:
            denied = _product_permission_finding(
                product_permissions, seat.follower, seat.firm, root,
                f"live_strategy_id={seat.live_strategy_id} {seat_detail}", disallowed,
            )
            if denied is not None:
                critical.append(denied)
        if seat.status.strip().lower() == "eval":
            if seat.eval_start_date is None:
                warning.append(Finding("missing_eval_start_date", seat_detail, "WARNING"))
            elif _coerce_eval_start_date(seat.eval_start_date) is None:
                warning.append(Finding(
                    "malformed_eval_start_date",
                    f"{seat_detail} eval_start={seat.eval_start_date!r}",
                    "WARNING",
                ))
        expiry_finding = _apex_eval_expiry_finding(seat, today)
        if expiry_finding is not None:
            warning.append(expiry_finding)

    live_follower_keys = {
        normalize_account(name) for name in (active_followers or ())
        if isinstance(name, str) and name.strip()
    }
    for tab in tabs:
        if not any(follower.on for follower in tab.followers):
            continue
        tab_root = symbol_root_from_copier_instrument(tab.instrument)
        key = (normalize_account(tab.master), tab_root)
        if key in covered:
            continue
        armed_accounts = [follower.account for follower in tab.followers if follower.on]
        armed = ",".join(armed_accounts)
        live = [name for name in armed_accounts if normalize_account(name) in live_follower_keys]
        if not live:
            warning.append(Finding(
                "orphan_armed_tab",
                f"master={tab.master} instrument={tab.instrument} followers={armed}",
                "WARNING",
            ))
            continue
        # No recognized seat explains this tab, yet it mirrors to a live prop
        # account: whatever the master trades lands on real money (#2099).
        front = (front_contracts or {}).get(tab_root)
        if not front:
            contract_note = "front_contract=unresolved"
        elif _same_contract(tab.instrument, front):
            contract_note = f"front_contract={canonical_nt_contract(front)}"
        else:
            contract_note = f"stale_contract expected_front={canonical_nt_contract(front)}"
        critical.append(Finding(
            "orphan_armed_live_follower",
            f"master={tab.master} instrument={tab.instrument} live_followers={','.join(live)} "
            f"followers={armed} {contract_note}",
            "CRITICAL",
        ))

    return Evaluation(tuple(critical), tuple(warning), len(seats), len(tabs))


def _row_value(row: object, name: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or name not in mapping:
        raise RuntimeError(f"copier coverage query returned malformed row: missing {name}")
    return mapping[name]


def _required_text(row: object, name: str) -> str:
    value = _row_value(row, name)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"copier coverage query returned blank {name}")
    return value.strip()


def repair_eligible_seats(seats: Sequence[Seat]) -> list[Seat]:
    """Narrow loader seats to those automated copier repair may act on (#2099).

    ``load_db_state`` returns every money seat for detection; the desired-state
    planner refuses seats without execution evidence, so mutation callers must
    pass their seats through this filter first.
    """
    return [seat for seat in seats if seat.execution_status in _ELIGIBLE_EXECUTION_STATUSES]


def load_db_state() -> tuple[
    list[Seat], list[FirmInstrumentPolicy], dict[tuple[str, str], str]
]:
    """Read only the bounded reconciliation facts through the engine DB mechanism.

    Stable three-value contract (``copier-desired-repair-wrapper.sh`` unpacks
    it).  Seats are NOT filtered on execution_status — see
    ``_ELIGIBLE_EXECUTION_STATUSES`` for the detection/mutation split (#2099).
    """
    seats, policies, recent, _ = load_db_state_with_followers()
    return seats, policies, recent


def load_db_state_with_followers() -> tuple[
    list[Seat], list[FirmInstrumentPolicy], dict[tuple[str, str], str], frozenset[str]
]:
    """``load_db_state`` plus the normalized names of every non-blown prop
    follower (eligible status), for the orphan escalation in ``evaluate``."""
    from sqlalchemy import create_engine, text

    seats_sql = text("""
        SELECT ls.id AS ls_id, COALESCE(sa.broker_account_name, sa.name) AS master, w.instrument_id,
               pfa.id AS pfa_id, pfa.account_name AS follower, pfa.firm,
               pfa.status, pfa.eval_start_date, ls.role, ls.execution_status,
               sa.is_active AS account_active
        FROM live_strategies ls
        JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        JOIN winners w ON w.id = ls.winner_id
        JOIN prop_farm_accounts pfa ON pfa.sim_account_id = sa.id
        WHERE ls.is_enabled
          AND sa.is_active = TRUE
          AND ls.role = 'live'
          AND pfa.status IN ('eval', 'eval_passed', 'pa_active', 'funded')
        ORDER BY sa.name
    """)
    active_followers_sql = text("""
        SELECT DISTINCT account_name
        FROM prop_farm_accounts
        WHERE status IN ('eval', 'eval_passed', 'pa_active', 'funded')
          AND account_name IS NOT NULL
          AND BTRIM(account_name) <> ''
    """)
    policy_sql = text("""
        SELECT firm, symbol, state
        FROM firm_instrument_policy
        WHERE state = 'disallowed'
    """)
    recent_sql = text("""
        SELECT DISTINCT ON (
            account,
            UPPER(split_part(split_part(BTRIM(instrument), ' ', 1), '.', 1))
        ) account,
          UPPER(split_part(split_part(BTRIM(instrument), ' ', 1), '.', 1)) AS instrument_root,
          instrument
        FROM nt_executions
        WHERE nt_time >= NOW() - INTERVAL '30 days'
          AND account IS NOT NULL
          AND instrument IS NOT NULL
          AND BTRIM(account) <> ''
          AND BTRIM(instrument) <> ''
        ORDER BY account,
          UPPER(split_part(split_part(BTRIM(instrument), ' ', 1), '.', 1)),
          nt_time DESC, id DESC
    """)
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        # The operator CLI and API already share DATABASE_URL. Using it here
        # avoids loading a second settings stack with potentially different
        # defaults while preserving the established engine helper fallback for
        # standalone/scheduled reconciliation.
        sqlalchemy_url = (
            "postgresql://" + database_url[len("postgres://"):]
            if database_url.startswith("postgres://") else database_url
        )
        engine = create_engine(
            sqlalchemy_url, pool_pre_ping=True,
            connect_args={"connect_timeout": 5},
        )
        try:
            with engine.connect() as db:
                seat_rows = db.execute(seats_sql).fetchall()
                policy_rows = db.execute(policy_sql).fetchall()
                recent_rows = db.execute(recent_sql).fetchall()
                follower_rows = db.execute(active_followers_sql).fetchall()
        finally:
            engine.dispose()
    else:
        from src.database.connection import get_db
        with get_db() as db:
            seat_rows = db.execute(seats_sql).fetchall()
            policy_rows = db.execute(policy_sql).fetchall()
            recent_rows = db.execute(recent_sql).fetchall()
            follower_rows = db.execute(active_followers_sql).fetchall()

    seats = [Seat(
        live_strategy_id=str(_row_value(row, "ls_id")),
        master=_required_text(row, "master"),
        instrument_id=_required_text(row, "instrument_id"),
        pfa_id=str(_row_value(row, "pfa_id")),
        follower=_required_text(row, "follower"),
        firm=_required_text(row, "firm"),
        status=_required_text(row, "status"),
        eval_start_date=_row_value(row, "eval_start_date"),
        role=_required_text(row, "role"),
        execution_status=_required_text(row, "execution_status"),
        account_active=_row_value(row, "account_active"),
    ) for row in seat_rows]
    policies = [FirmInstrumentPolicy(
        firm=_required_text(row, "firm"),
        symbol=_required_text(row, "symbol"),
        state=_required_text(row, "state"),
    ) for row in policy_rows]
    recent: dict[tuple[str, str], str] = {}
    for row in recent_rows:
        account = _required_text(row, "account")
        instrument_root = _required_text(row, "instrument_root").upper()
        instrument = _required_text(row, "instrument")
        recent[(normalize_account(account), instrument_root)] = instrument
    active_followers = frozenset(
        normalize_account(_required_text(row, "account_name")) for row in follower_rows
    )
    return seats, policies, recent, active_followers


def fetch_xml(host: str) -> str:
    command = [
        "ssh", host,
        "Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'",
    ]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"SSH fetch from {host} failed: {exc}") from exc
    if not result.stdout.strip():
        raise RuntimeError(f"SSH fetch from {host} returned empty XML")
    return result.stdout


def _evaluation_json(evaluation: Evaluation) -> dict[str, object]:
    return {
        "seats": evaluation.seats,
        "tabs": evaluation.tabs,
        "critical": [asdict(item) for item in evaluation.critical],
        "warning": [asdict(item) for item in evaluation.warning],
    }


def _print_evaluation(evaluation: Evaluation, dry_run: bool, include_json: bool) -> None:
    for finding in evaluation.critical:
        if dry_run:
            print(f"DRY-RUN CRITICAL: copier-coverage {finding.code} {finding.detail}")
        else:
            print(f"🚨 ALARM: copier-coverage {finding.code} {finding.detail}")
    for finding in evaluation.warning:
        if dry_run:
            print(f"DRY-RUN WARNING: copier-coverage {finding.code} {finding.detail}")
        else:
            print(f"⚠️ WARN: copier-coverage {finding.code} {finding.detail}")
    print(
        f"SUMMARY: seats={evaluation.seats} tabs={evaluation.tabs} "
        f"critical={len(evaluation.critical)} warning={len(evaluation.warning)}"
    )
    if include_json:
        print(json.dumps(_evaluation_json(evaluation), default=str, sort_keys=True))


def _fatal(message: str, include_json: bool) -> int:
    print(f"🚨 ALARM: copier-coverage ERROR (fail-closed): {message}")
    print("SUMMARY: seats=0 tabs=0 critical=1 warning=0")
    if include_json:
        print(json.dumps({"fatal": message, "exit_code": 2}, sort_keys=True))
    return 2


def _gate_evaluation(
    master: str,
    symbol: str,
    seats: Sequence[Seat],
    tabs: Sequence[CopierTab],
    policies: Sequence[FirmInstrumentPolicy],
    executor_contract: str,
    follower: Optional[str] = None,
    firm: Optional[str] = None,
    product_permissions: Optional[ProductPermissions] = None,
) -> Evaluation:
    """Evaluate exact contract coverage plus C1/C2/C3 for a deploy target.

    The gate's whole purpose is to run BEFORE a money-path row is enabled, so it
    must not depend on an enabled `live_strategies` row existing. An explicit
    ``--check-follower``/``--check-firm`` pair supplies the (follower, firm) that
    an enabled seat would otherwise have provided. When neither an explicit pair
    nor a matching enabled seat is available, only C1 could be evaluated — the
    gate reports `insufficient_input` and BLOCKS rather than silently passing on
    a check it never actually performed.

    #2200: with ``product_permissions`` supplied, each target must also be
    entitled to the product; an unreadable entitlement table BLOCKS the gate.
    """
    normalized = normalize_account(master)
    root = symbol_root_from_instrument_id(symbol)
    expected_contract = _route_contract(
        executor_contract, root, "executor current contract",
    )
    matching = [
        tab for tab in tabs
        if normalize_account(tab.master) == normalized
        and symbol_root_from_copier_instrument(tab.instrument) == root
    ]
    critical: list[Finding] = []
    if not matching:
        critical.append(Finding(
            "no_copier_tab", f"master={master} instrument={root}", "CRITICAL"
        ))
    else:
        wrong_contracts = [
            tab.instrument for tab in matching
            if not _same_contract(tab.instrument, expected_contract)
        ]
        if wrong_contracts:
            critical.append(Finding(
                "contract_month_drift",
                f"master={master} instrument={root} copier_instrument={wrong_contracts[0]} "
                f"expected_instrument={expected_contract}",
                "CRITICAL",
            ))
    disallowed = {
        (item.firm.strip().lower(), item.symbol.strip().upper())
        for item in policies if item.state.strip().lower() == "disallowed"
    }

    # (follower, firm, detail) triples to evaluate C2/C3 against.
    targets: list[tuple[str, str, str]] = []
    if follower and firm:
        targets.append((
            follower.strip(), firm.strip(),
            f"follower={follower.strip()} firm={firm.strip()} master={master} instrument={root}",
        ))
    else:
        for seat in seats:
            if normalize_account(seat.master) == normalized and seat.instrument_root == root:
                targets.append((seat.follower, seat.firm, (
                    f"pfa_id={seat.pfa_id} follower={seat.follower} firm={seat.firm} "
                    f"master={seat.master} instrument={root}"
                )))

    if not targets:
        critical.append(Finding(
            "insufficient_input",
            f"master={master} instrument={root} — no enabled money-path seat matched and no "
            f"--check-follower/--check-firm supplied; only C1 could be evaluated. Re-run with "
            f"--check-follower <broker-account> --check-firm <firm>.",
            "CRITICAL",
        ))

    for target_follower, target_firm, detail in targets:
        if matching and not any(
            tab_follower.account == target_follower and tab_follower.on
            for tab in matching for tab_follower in tab.followers
        ):
            critical.append(Finding("follower_off", detail, "CRITICAL"))
        if (target_firm.strip().lower(), root) in disallowed:
            critical.append(Finding("firm_disallowed", detail, "CRITICAL"))
        if product_permissions is not None and product_permissions.available:
            denied = _product_permission_finding(
                product_permissions, target_follower, target_firm, root, detail, disallowed,
            )
            if denied is not None:
                critical.append(denied)
    if product_permissions is not None and not product_permissions.available:
        critical.append(Finding(
            "product_permissions_unavailable", product_permissions.unavailable_reason, "CRITICAL",
        ))
    return Evaluation(tuple(critical), (), len(targets), len(tabs))


def _gate_route_payload(
    master: str,
    symbol: str,
    follower: Optional[str],
    tabs: Sequence[CopierTab],
    executor_contract: str,
) -> Optional[dict[str, object]]:
    """Return the one observed route evaluated by pre-deploy gate mode.

    The operator-activation CLI needs the exact current contract as part of its
    durable result. Keep that value sourced from the executor's production
    resolver; the parsed NinjaTrader workspace remains the observed side of the
    exact comparison. Ambiguous normalized master matches fail closed.
    """
    root = symbol_root_from_instrument_id(symbol)
    matching = [
        tab for tab in tabs
        if normalize_account(tab.master) == normalize_account(master)
        and symbol_root_from_copier_instrument(tab.instrument) == root
    ]
    if not matching:
        return None
    if len(matching) != 1:
        raise ValueError(
            f"ambiguous copier tabs for master={master} instrument={root}"
        )
    tab = matching[0]
    observed_contract = canonical_nt_contract(tab.instrument)
    if not observed_contract:
        raise ValueError(
            f"copier tab has an invalid contract for master={master} instrument={root}"
        )
    canonical_contract = _route_contract(
        executor_contract, root, "executor current contract",
    )
    follower_state: Optional[bool] = None
    if follower:
        follower_matches = [
            item for item in tab.followers
            if item.account == follower.strip()
        ]
        if len(follower_matches) > 1:
            raise ValueError(
                f"ambiguous copier followers for master={master} instrument={root} "
                f"follower={follower.strip()}"
            )
        if follower_matches:
            follower_state = follower_matches[0].on
    return {
        "requested_master": master.strip(),
        "observed_master": tab.master.strip(),
        "instrument_root": root,
        "observed_instrument": tab.instrument.strip(),
        "resolved_contract": canonical_contract,
        "follower": follower.strip() if follower else None,
        "follower_on": follower_state,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile enabled money-path seats against Apex Copier tabs (#1380).")
    parser.add_argument("--xml-file", type=Path)
    parser.add_argument("--nt-host", default="nt-windows")
    parser.add_argument("--check-seat")
    parser.add_argument("--check-instrument")
    parser.add_argument("--check-follower", help="broker follower account for pre-deploy gate mode")
    parser.add_argument("--check-firm", help="prop firm for pre-deploy gate mode")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if bool(args.check_seat) != bool(args.check_instrument):
        return _fatal("--check-seat and --check-instrument must be supplied together", args.json)
    if bool(args.check_follower) != bool(args.check_firm):
        return _fatal("--check-follower and --check-firm must be supplied together", args.json)
    if (args.check_follower or args.check_firm) and not args.check_seat:
        return _fatal("--check-follower/--check-firm require gate mode (--check-seat/--check-instrument)", args.json)
    try:
        observed_at = datetime.now(timezone.utc)
        xml_text = args.xml_file.read_text(encoding="utf-8") if args.xml_file else fetch_xml(args.nt_host)
        tabs = parse_copier_tabs(xml_text)
        seats, policies, recent, active_followers = load_db_state_with_followers()
        with _product_permissions_session() as permissions_db:
            product_permissions = load_product_permissions(permissions_db)
        if args.check_seat:
            executor_contract = resolve_executor_contract(
                args.check_instrument, ref_date=observed_at,
            )
            evaluation = _gate_evaluation(
                args.check_seat, args.check_instrument, seats, tabs, policies,
                executor_contract,
                follower=args.check_follower, firm=args.check_firm,
                product_permissions=product_permissions,
            )
            route = _gate_route_payload(
                args.check_seat, args.check_instrument, args.check_follower, tabs,
                executor_contract,
            )
            verdict = "mirrorable" if not evaluation.critical else "blocked"
            for finding in evaluation.critical:
                print(f"🚨 GATE-BLOCK: copier-coverage {finding.code} {finding.detail}")
            print(
                f"GATE: copier-coverage {verdict} master={args.check_seat} "
                f"instrument={symbol_root_from_instrument_id(args.check_instrument)} "
                f"checked={evaluation.seats} critical={len(evaluation.critical)}"
            )
            if args.json:
                payload = _evaluation_json(evaluation)
                payload.update({"verdict": verdict, "route": route})
                print(json.dumps(payload, default=str, sort_keys=True))
            return 0 if not evaluation.critical else 1
        executor_contracts = resolve_executor_contracts(seats, ref_date=observed_at)
        evaluation = evaluate(
            seats, tabs, policies, recent, executor_contracts,
            today=observed_at.date(),
            active_followers=active_followers,
            front_contracts=resolve_front_contracts_for_tabs(tabs, ref_date=observed_at),
            product_permissions=product_permissions,
        )
    except Exception as exc:
        return _fatal(str(exc), args.json)

    _print_evaluation(evaluation, args.dry_run, args.json)
    return 1 if evaluation.critical else 0


if __name__ == "__main__":
    raise SystemExit(main())
