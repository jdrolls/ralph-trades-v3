#!/usr/bin/env python3
"""Read-only desired-state proposal for the reserved #1617 sim route.

This seam is intentionally separate from the production seat loader.  It can
describe only the reviewed test candidate ``SimRalph-test`` -> ``SimRalph-147``
on ES; it cannot create accounts, rows, copier state, orders, grants, or leases.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from copier_coverage_reconcile import (
    CopierExclusion,
    CopierRoute,
    DesiredCopierState,
    ExclusionEvidence,
    resolve_executor_contract,
    _route_contract,
    _route_exclusion_key,
)

MASTER = "SimRalph-test"
# CrossTrade's strict /accounts envelope exposes the same reserved test seat
# under this exact native spelling. This is a one-route identity mapping, not
# a case-insensitive account authorization rule.
NATIVE_MASTER = "SimRalph-Test"
FOLLOWER = "SimRalph-147"
INSTRUMENT_ID = "ES.v.0"
INSTRUMENT_ROOT = "ES"
FOLLOWER_SIM_ACCOUNT_ID = 168
TEST_ROUTE_ID = "test-only:1617:SimRalph-test:ES:SimRalph-147"
TEST_ACCOUNT_ID = "test-only:sim-account-168"
MAX_EVIDENCE_AGE_SECONDS = 300


@dataclass(frozen=True)
class ReservedTestFacts:
    """Database facts required before proposing the reserved route."""

    master_id: int
    master_name: str
    master_broker_account_name: str
    master_role: str
    master_active: bool
    master_enabled_strategy_count: int
    master_open_position_count: int
    master_working_order_count: int
    master_prop_account_count: int
    follower_id: int
    follower_role: str
    follower_active: bool
    follower_tradovate_account_id: str
    strategy_count: int
    enabled_strategy_count: int
    position_history_count: int
    open_position_count: int
    working_order_count: int
    historical_order_count: int
    execution_count: int
    prop_account_count: int
    instrument_id: str
    instrument_symbol: str
    instrument_active: bool


def _utc(value: object) -> datetime | None:
    if type(value) is not datetime or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _mapping(row: Any) -> dict[str, Any]:
    mapping = getattr(row, "_mapping", None)
    if mapping is None:
        raise ValueError("reserved test route query returned malformed row")
    return dict(mapping)


def _required_bool(row: dict[str, Any], key: str) -> bool:
    value = row.get(key)
    if type(value) is not bool:
        raise ValueError(f"reserved test route fact {key} is not boolean")
    return value


def _required_int(row: dict[str, Any], key: str) -> int:
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"reserved test route fact {key} is not a nonnegative integer")
    return value


def _required_text(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if type(value) is not str or not value:
        raise ValueError(f"reserved test route fact {key} is not a nonempty string")
    return value


def _fetch_facts(session: Any) -> ReservedTestFacts:
    """Read all candidate facts in the caller's read-only transaction."""
    session.execute(text("SET TRANSACTION READ ONLY"))
    result = session.execute(text("""
        WITH target_follower AS (
            SELECT id
              FROM sim_accounts
             WHERE name = :follower
        ), strategy_counts AS (
            SELECT ls.sim_account_id,
                   count(*) AS strategy_count,
                   count(*) FILTER (WHERE is_enabled) AS enabled_strategy_count
              FROM live_strategies ls
              JOIN target_follower tf ON tf.id = ls.sim_account_id
             GROUP BY ls.sim_account_id
        ), position_counts AS (
            SELECT ls.sim_account_id,
                   count(lp.id) AS position_history_count,
                   count(lp.id) FILTER (WHERE lp.closed_at IS NULL) AS open_position_count
              FROM live_strategies ls
              JOIN target_follower tf ON tf.id = ls.sim_account_id
              LEFT JOIN live_positions lp ON lp.live_strategy_id = ls.id
             GROUP BY ls.sim_account_id
        ), order_counts AS (
            SELECT ls.sim_account_id,
                   count(lo.id) AS historical_order_count,
                   count(lo.id) FILTER (WHERE lo.status IS NULL OR lo.status NOT IN
                       ('Filled','Cancelled','Rejected','Expired','Discarded')) AS working_order_count
              FROM live_strategies ls
              JOIN target_follower tf ON tf.id = ls.sim_account_id
              LEFT JOIN live_orders lo ON lo.live_strategy_id = ls.id
             GROUP BY ls.sim_account_id
        ), prop_counts AS (
            SELECT pfa.sim_account_id, count(*) AS prop_account_count
              FROM prop_farm_accounts pfa
              JOIN target_follower tf ON tf.id = pfa.sim_account_id
             GROUP BY pfa.sim_account_id
        )
        SELECT master.id AS master_id, master.name AS master_name,
               master.broker_account_name AS master_broker_account_name,
               master.role AS master_role, master.is_active AS master_active,
               follower.id AS follower_id, follower.role AS follower_role,
               follower.is_active AS follower_active,
               follower.tradovate_account_id AS follower_tradovate_account_id,
               (SELECT count(*) FROM live_strategies mls
                 WHERE mls.sim_account_id = master.id AND mls.is_enabled) AS master_enabled_strategy_count,
               (SELECT count(*) FROM live_positions mlp
                  JOIN live_strategies mls ON mls.id = mlp.live_strategy_id
                 WHERE mls.sim_account_id = master.id AND mlp.closed_at IS NULL) AS master_open_position_count,
               (SELECT count(*) FROM live_orders mlo
                  JOIN live_strategies mls ON mls.id = mlo.live_strategy_id
                 WHERE mls.sim_account_id = master.id
                   AND (mlo.status IS NULL OR mlo.status NOT IN
                       ('Filled','Cancelled','Rejected','Expired','Discarded'))) AS master_working_order_count,
               (SELECT count(*) FROM prop_farm_accounts mpfa
                 WHERE mpfa.sim_account_id = master.id) AS master_prop_account_count,
               COALESCE(sc.strategy_count, 0) AS strategy_count,
               COALESCE(sc.enabled_strategy_count, 0) AS enabled_strategy_count,
               COALESCE(pc.position_history_count, 0) AS position_history_count,
               COALESCE(pc.open_position_count, 0) AS open_position_count,
               COALESCE(oc.working_order_count, 0) AS working_order_count,
               COALESCE(oc.historical_order_count, 0) AS historical_order_count,
               (
                   SELECT count(*)
                     FROM nt_executions ne
                    WHERE lower(trim(ne.account)) IN (
                        lower(trim(follower.name)),
                        NULLIF(lower(trim(follower.broker_account_name)), ''),
                        CASE
                            WHEN NULLIF(trim(follower.tradovate_account_id), '') IS NOT NULL
                             AND trim(follower.tradovate_account_id) <> '0'
                            THEN lower(trim(follower.tradovate_account_id))
                        END
                    )
               ) AS execution_count,
               COALESCE(pfc.prop_account_count, 0) AS prop_account_count,
               instrument.id AS instrument_id, instrument.symbol AS instrument_symbol,
               instrument.active AS instrument_active
          FROM sim_accounts master
          JOIN target_follower tf ON TRUE
          JOIN sim_accounts follower ON follower.id = tf.id
          JOIN instruments instrument ON instrument.id = :instrument_id
          LEFT JOIN strategy_counts sc ON sc.sim_account_id = follower.id
          LEFT JOIN position_counts pc ON pc.sim_account_id = follower.id
          LEFT JOIN order_counts oc ON oc.sim_account_id = follower.id
          LEFT JOIN prop_counts pfc ON pfc.sim_account_id = follower.id
         WHERE master.name = :master
    """), {"master": MASTER, "follower": FOLLOWER, "instrument_id": INSTRUMENT_ID})
    rows = result.fetchall()
    if len(rows) != 1:
        raise ValueError("reserved test route requires exactly one master, follower, and ES instrument")
    row = _mapping(rows[0])
    return ReservedTestFacts(
        master_id=_required_int(row, "master_id"),
        master_name=_required_text(row, "master_name"),
        master_broker_account_name=_required_text(row, "master_broker_account_name"),
        master_role=str(row.get("master_role") or ""),
        master_active=_required_bool(row, "master_active"),
        master_enabled_strategy_count=_required_int(row, "master_enabled_strategy_count"),
        master_open_position_count=_required_int(row, "master_open_position_count"),
        master_working_order_count=_required_int(row, "master_working_order_count"),
        master_prop_account_count=_required_int(row, "master_prop_account_count"),
        follower_id=_required_int(row, "follower_id"),
        follower_role=str(row.get("follower_role") or ""),
        follower_active=_required_bool(row, "follower_active"),
        follower_tradovate_account_id=_required_text(row, "follower_tradovate_account_id"),
        strategy_count=_required_int(row, "strategy_count"),
        enabled_strategy_count=_required_int(row, "enabled_strategy_count"),
        position_history_count=_required_int(row, "position_history_count"),
        open_position_count=_required_int(row, "open_position_count"),
        working_order_count=_required_int(row, "working_order_count"),
        historical_order_count=_required_int(row, "historical_order_count"),
        execution_count=_required_int(row, "execution_count"),
        prop_account_count=_required_int(row, "prop_account_count"),
        instrument_id=str(row.get("instrument_id") or ""),
        instrument_symbol=str(row.get("instrument_symbol") or ""),
        instrument_active=_required_bool(row, "instrument_active"),
    )


def _validate_exclusions(exclusions: ExclusionEvidence, now: datetime) -> tuple[CopierExclusion, ...]:
    if type(exclusions) is not ExclusionEvidence or exclusions.declared is not True:
        raise ValueError("explicit exclusion evidence is required")
    now_utc = _utc(now)
    attested_at = _utc(exclusions.attested_at)
    if now_utc is None or attested_at is None:
        raise ValueError("fresh exclusion attestation is required")
    age = (now_utc - attested_at).total_seconds()
    if age < 0 or age > MAX_EVIDENCE_AGE_SECONDS:
        raise ValueError("exclusion attestation is stale")
    if not isinstance(exclusions.source, str) or not exclusions.source.strip():
        raise ValueError("exclusion evidence source is required")
    canonical: list[CopierExclusion] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in exclusions.entries:
        if type(item) is not CopierExclusion:
            raise ValueError("exclusion entry is malformed")
        if item.instrument_root.strip().upper() != INSTRUMENT_ROOT:
            raise ValueError("test-route exclusion has a mismatched instrument root")
        contract = _route_contract(item.resolved_contract, INSTRUMENT_ROOT, "test exclusion contract")
        value = CopierExclusion(item.master.strip(), INSTRUMENT_ROOT, contract,
                                item.follower.strip(), item.reason.strip())
        if not all((value.master, value.follower, value.reason)):
            raise ValueError("exclusion entry has blank identity or reason")
        key = _route_exclusion_key(value)
        if key in seen:
            raise ValueError("duplicate test-route exclusion")
        seen.add(key)
        canonical.append(value)
    return tuple(sorted(canonical, key=_route_exclusion_key))


def _build_reserved_test_desired_state(
    facts: ReservedTestFacts,
    exclusions: ExclusionEvidence,
    *,
    now: datetime,
) -> DesiredCopierState:
    """Validate fetched DB facts and produce a proposal-only desired state.

    Internal helper: callers must use ``load_reserved_test_desired_state`` so
    facts come from the read-only database query.
    """
    if type(facts) is not ReservedTestFacts:
        raise ValueError("reserved test route facts are malformed")
    if facts.master_id != 22 or facts.follower_id != FOLLOWER_SIM_ACCOUNT_ID:
        raise ValueError("reserved follower database identity changed")
    if facts.master_name != MASTER or facts.master_broker_account_name != MASTER:
        raise ValueError("reserved master database identity changed")
    if facts.master_role != "test" or not facts.master_active:
        raise ValueError("reserved master is not the active test account")
    if facts.follower_role != "bench" or not facts.follower_active:
        raise ValueError("reserved follower is not an active bench account")
    if any(value != 0 for value in (
        facts.master_enabled_strategy_count, facts.master_open_position_count,
        facts.master_working_order_count, facts.master_prop_account_count,
    )):
        raise ValueError("reserved master is allocated or has runtime activity")
    if facts.follower_tradovate_account_id != "0":
        raise ValueError("reserved follower has a broker allocation")
    if any(value != 0 for value in (
        facts.enabled_strategy_count, facts.position_history_count, facts.open_position_count,
        facts.working_order_count, facts.historical_order_count,
        facts.execution_count, facts.prop_account_count,
    )):
        raise ValueError("reserved follower is allocated or has runtime history")
    if facts.strategy_count != 2:
        raise ValueError("reserved follower strategy inventory changed")
    if facts.instrument_id != INSTRUMENT_ID or facts.instrument_symbol != "ES" or not facts.instrument_active:
        raise ValueError("active ES instrument authority is unavailable")

    contract = resolve_executor_contract(INSTRUMENT_ID, ref_date=now)
    contract = _route_contract(contract, INSTRUMENT_ROOT, "executor ES contract")
    entries = _validate_exclusions(exclusions, now)
    route = CopierRoute(NATIVE_MASTER, INSTRUMENT_ROOT, contract, FOLLOWER, "test",
                        TEST_ROUTE_ID, TEST_ACCOUNT_ID)
    route_key = route.key
    unmatched = [item for item in entries if _route_exclusion_key(item) != route_key]
    if unmatched:
        raise ValueError("test-route exclusion does not match the reserved route")
    if any(_route_exclusion_key(item) == route_key for item in entries):
        routes: tuple[CopierRoute, ...] = ()
    else:
        routes = (route,)
    return DesiredCopierState(routes, entries, exclusions.source.strip())


def load_reserved_test_desired_state(session: Any, exclusions: ExclusionEvidence, *, now: datetime) -> DesiredCopierState:
    """Read facts in a read-only transaction and build the isolated proposal."""
    return _build_reserved_test_desired_state(_fetch_facts(session), exclusions, now=now)
