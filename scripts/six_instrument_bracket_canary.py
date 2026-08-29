#!/usr/bin/env python3
"""Fail-closed six-leg SimRalph-Test bracket canary (#1593).

This is an evidence fence, not a general CrossTrade-to-NinjaTrader correlator.
CrossTrade's three returned IDs are deliberately recorded as webhook response
fields only; native lifecycle IDs are selected exclusively from post-watermark
NinjaTrader rows.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import math
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ElementTree
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterable, Protocol, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"
for path in (SCRIPT_DIR, ENGINE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from copier_coverage_reconcile import normalize_account, parse_copier_tabs
from simralph_test_ownership import OwnershipError, SimRalphTestOwnership, acquire_simralph_test_ownership
from src.live.stale_tick_detector import canonical_nt_contract

TEST_ACCOUNT = "SimRalph-Test"
SYMBOL_SEQUENCE = ("ES", "MNQ", "GC", "MCL", "ZN", "PL")
ACCEPTANCE_TO_FILL_SECONDS = 2.0
LEG_TIMEOUT_SECONDS = 600.0
BROKER_CALL_TIMEOUT_SECONDS = 30.0
EVIDENCE_READ_TIMEOUT_SECONDS = 30.0
QUIESCENCE_SECONDS = 2.0
SETTLE_POLL_SECONDS = 0.05
TP_TICKS = SL_TICKS = 10


class CanaryFailure(RuntimeError):
    pass


@dataclass(frozen=True)
class Certification:
    id: object
    live_strategy_id: object
    contract: str
    status: str
    certified_at: datetime
    evidence: object = None


@dataclass(frozen=True)
class NativeOrderEvent:
    id: object
    order_id: str
    account: str
    instrument: str
    action: str
    quantity: int
    order_state: str
    order_type: str
    oco_id: str
    nt_time: datetime
    limit_price: float | None = None
    stop_price: float | None = None
    received_at: datetime | None = None
    # CrossTrade caller marker as exported by NinjaTrader; never a native ID.
    order_name: str | None = None


@dataclass(frozen=True)
class NativeExecution:
    id: object
    execution_id: str
    order_id: str
    account: str
    instrument: str
    action: str
    quantity: int
    price: float
    nt_time: datetime


@dataclass(frozen=True)
class Watermarks:
    order_event_id: int
    execution_id: int


@dataclass
class LegReport:
    symbol: str
    instrument_id: str
    contract: str
    order_id_marker: str | None = None
    certification: dict[str, object] | None = None
    maintenance_predicate: dict[str, object] | None = None
    watermarks: dict[str, int] | None = None
    source_rows: dict[str, object] | None = None
    ralph_dispatch_at: str | None = None
    webhook_response_observed_at: str | None = None
    webhook_status: str | None = None
    webhook_error: str | None = None
    nt_acceptance_at: str | None = None
    nt_fill_at: str | None = None
    webhook_received_at: str | None = None
    detection_at: str | None = None
    acceptance_to_fill_ms: float | None = None
    entry_order_id: str | None = None
    entry_execution_id: str | None = None
    tp_order_id: str | None = None
    sl_order_id: str | None = None
    exit_order_id: str | None = None
    exit_execution_id: str | None = None
    expected_topology: dict[str, object] | None = None
    observed_topology: dict[str, object] | None = None
    exit_mode: str = "not_started"
    deadline_seconds: float = LEG_TIMEOUT_SECONDS
    forced_cleanup: bool = False
    cleanup_detail: str | None = None
    failure: str | None = None


@dataclass
class CanaryReport:
    run_uuid: str
    source_version: str
    account: str
    dry_run: bool
    ownership: str = "not_acquired"
    lifecycle_schema: str = "unverified"
    requested: int = 6
    dispatched: int = 0
    passed: int = 0
    failed: int = 0
    natural_tp: int = 0
    natural_sl: int = 0
    forced_cleanup: int = 0
    non_test_mutation_count: int = 0
    final_test_position_count: int | None = None
    final_test_working_order_count: int | None = None
    legs: list[LegReport] = field(default_factory=list)
    failure: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise CanaryFailure(f"malformed or naive {name}")
    return value.astimezone(timezone.utc)


def _contract(value: object, name: str) -> str:
    if not isinstance(value, str) or not (answer := canonical_nt_contract(value)):
        raise CanaryFailure(f"malformed {name} contract")
    return answer


def _exact_test(account: object) -> bool:
    """Recognize every observed spelling of the reserved account.

    The public command-line fence remains literal (``_require_test_account``),
    while observations are normalized so a broker spelling variant cannot evade
    the account-wide safety checks.
    """
    return isinstance(account, str) and normalize_account(account) == normalize_account(TEST_ACCOUNT)


def _require_test_account(account: str) -> None:
    if account != TEST_ACCOUNT:
        raise ValueError(f"only exact literal {TEST_ACCOUNT} is permitted")


def _resolve_contract(symbol: str) -> str:
    from src.crosstrade.trading import _instrument_for_nt
    contract = _instrument_for_nt(f"{symbol}.v.0")
    if _contract(contract, "production resolver").split()[0] != symbol:
        raise CanaryFailure(f"production resolver returned wrong contract for {symbol}")
    return contract


def _tick_round(value: float, tick: float) -> float:
    return round(round(value / tick) * tick, 10)


def _passing_certifications(rows: Iterable[Certification], contract: str, now: datetime) -> tuple[Certification, ...]:
    """Prove every current enabled seat for the resolved contract is certified.

    ``PostgresEvidence.certifications`` returns one latest certification (or a
    synthetic missing-certification row) per enabled seat.  Several seats for a
    contract are normal; accepting only one would silently omit the others.
    """
    exact = _contract(contract, "resolved")
    certifications = tuple(rows)
    if not certifications:
        raise CanaryFailure("missing enabled-seat certification")
    seat_ids: set[object] = set()
    references: set[object] = set()
    for row in certifications:
        if not isinstance(row, Certification):
            raise CanaryFailure("malformed enabled-seat certification")
        if row.live_strategy_id in seat_ids:
            raise CanaryFailure("duplicate enabled-seat certification")
        seat_ids.add(row.live_strategy_id)
        if not isinstance(row.live_strategy_id, int) or isinstance(row.live_strategy_id, bool) or row.live_strategy_id <= 0:
            raise CanaryFailure("malformed enabled-seat certification")
        if row.id is None or row.id in references:
            raise CanaryFailure("missing or duplicate enabled-seat certification reference")
        references.add(row.id)
        if _contract(row.contract, "certification") != exact:
            raise CanaryFailure("wrong-contract enabled-seat certification")
        certified = _utc(row.certified_at, "certification timestamp")
        if row.status != "pass" or not timedelta(0) <= now - certified <= timedelta(minutes=5):
            raise CanaryFailure("missing, stale, or failed enabled-seat certification")
    return certifications


def _assert_copier_isolated(xml_text: str) -> tuple[object, ...]:
    """Prove the reserved account is absent from both parsed and raw copier XML.

    ``parse_copier_tabs`` is the authoritative route parser.  Its schema only
    exposes direct copier tabs, so a second structural pass refuses hidden or
    wrapper account fields which the parser cannot represent.
    """
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise CanaryFailure("cannot parse authoritative copier configuration: empty XML")
    try:
        root = ElementTree.fromstring(xml_text)
        tabs = tuple(parse_copier_tabs(xml_text))
    except Exception as exc:
        raise CanaryFailure(f"cannot parse authoritative copier configuration: {exc}") from exc
    target = normalize_account(TEST_ACCOUNT)
    for tab in tabs:
        if normalize_account(tab.master) == target or any(normalize_account(f.account) == target for f in tab.followers):
            raise CanaryFailure("SimRalph-Test is present in copier configuration")
    # Treat *any* normalized reserved-account value in the document as a route.
    # This deliberately blocks unknown XML shapes rather than assuming they are
    # harmless wrappers around the parser's direct tabs.
    parents = {child: parent for parent in root.iter() for child in parent}
    for node in root.iter():
        tag = node.tag if isinstance(node.tag, str) else ""
        lowered = tag.lower()
        values = [node.text, *node.attrib.values()]
        if any(isinstance(value, str) and normalize_account(value) == target for value in values):
            raise CanaryFailure("SimRalph-Test is present in hidden or unknown copier route")
        if any("account" in str(name).lower() for name in node.attrib):
            raise CanaryFailure("unknown copier account route")
        parent = parents.get(node)
        parent_tag = parent.tag if parent is not None and isinstance(parent.tag, str) else ""
        known_account_value = tag == "account" and (parent_tag == "Controls" or parent_tag.startswith("Account"))
        known_follower = tag.startswith("Account") and parent_tag == "ApexCopierRootNode"
        if ("account" in lowered or lowered in {"master", "follower", "route"}) and not (known_account_value or known_follower):
            raise CanaryFailure("unknown copier account route")
    return tabs


def _copier_fingerprint(tabs: Sequence[object]) -> tuple[tuple[object, ...], ...]:
    return tuple(sorted((normalize_account(getattr(t, "master")), getattr(t, "instrument"), tuple((normalize_account(f.account), f.on) for f in t.followers)) for t in tabs))


async def _bounded(awaitable: object, label: str, timeout: float = BROKER_CALL_TIMEOUT_SECONDS) -> object:
    """Bound an external await so containment is never held hostage by I/O."""
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)  # type: ignore[arg-type]
    except asyncio.TimeoutError as exc:
        raise CanaryFailure(f"{label} timed out") from exc


async def _source_read(callable_: Callable[..., object], *args: object) -> object:
    """Bound synchronous or async evidence adapters after broker dispatch."""
    if inspect.iscoroutinefunction(callable_):
        return await _bounded(callable_(*args), "native evidence read", EVIDENCE_READ_TIMEOUT_SECONDS)
    # DB adapters are synchronous; putting them in a worker means a hung read
    # cannot prevent the event loop from entering account containment.
    result = await _bounded(asyncio.to_thread(callable_, *args), "native evidence read", EVIDENCE_READ_TIMEOUT_SECONDS)
    if inspect.isawaitable(result):
        return await _bounded(result, "native evidence read", EVIDENCE_READ_TIMEOUT_SECONDS)
    return result


async def _strict_snapshot(trader: object) -> tuple[list[object], list[dict[str, Any]]]:
    positions, orders = await asyncio.gather(
        _bounded(trader.get_positions(account_name=None, raise_on_degraded=True), "broker positions"),
        _bounded(trader.get_orders(account_name=None, raise_on_degraded=True), "broker orders"),
    )
    if not isinstance(positions, list) or not isinstance(orders, list) or any(not isinstance(order, dict) for order in orders):
        raise CanaryFailure("malformed strict broker snapshot")
    snapshot = (positions, orders)
    _test_state(snapshot)
    return snapshot


def _test_state(snapshot: tuple[list[object], list[dict[str, Any]]]) -> tuple[int, int]:
    positions, orders = snapshot
    for position in positions:
        account = getattr(position, "account_name", getattr(position, "account", None))
        if not isinstance(account, str):
            raise CanaryFailure("malformed strict position account")
    for order in orders:
        if not isinstance(order.get("account"), str):
            raise CanaryFailure("malformed strict order account")
    return (
        sum(1 for p in positions if _exact_test(getattr(p, "account_name", getattr(p, "account", None)) ) and getattr(p, "net_pos", None) != 0),
        sum(1 for o in orders if _exact_test(o["account"])),
    )


def _non_test_fingerprint(snapshot: tuple[list[object], list[dict[str, Any]]]) -> tuple[str, ...]:
    positions, orders = snapshot
    return tuple(sorted(
        [repr(p) for p in positions if not _exact_test(getattr(p, "account_name", getattr(p, "account", None)))]
        + [json.dumps(o, sort_keys=True, default=str) for o in orders if not _exact_test(o.get("account"))]
    ))


def _assert_no_non_test_native_mutation(
    events: Iterable[NativeOrderEvent], fills: Iterable[NativeExecution],
) -> None:
    """Fence all native lifecycle rows after this leg's watermarks.

    Unlike a snapshot comparison, this cannot miss a non-Test mutation that
    appeared and disappeared between two CrossTrade reads.
    """
    for row in (*events, *fills):
        account = getattr(row, "account", None)
        if not isinstance(account, str):
            raise CanaryFailure("malformed native lifecycle account")
        if not _exact_test(account):
            raise CanaryFailure("non-Test native lifecycle mutation detected")


def _validate_time_pair(accepted: datetime, filled: datetime) -> float:
    start, end = _utc(accepted, "NT acceptance time"), _utc(filled, "NT fill time")
    milliseconds = (end - start).total_seconds() * 1000
    if milliseconds < 0 or milliseconds > ACCEPTANCE_TO_FILL_SECONDS * 1000:
        raise CanaryFailure("NT acceptance-to-fill is outside [0, 2.0] seconds")
    return milliseconds


def _post_watermark_entry(events: Iterable[NativeOrderEvent], fills: Iterable[NativeExecution], watermarks: Watermarks, contract: str, ralph_dispatch_at: datetime, order_id_marker: str) -> tuple[NativeOrderEvent, NativeExecution]:
    target, dispatched = _contract(contract, "resolved"), _utc(ralph_dispatch_at, "Ralph dispatch time")
    if not isinstance(order_id_marker, str) or not order_id_marker:
        raise CanaryFailure("missing native correlation marker")
    candidates = [
        e for e in events
        if e.id > watermarks.order_event_id and _exact_test(e.account)
        and _contract(e.instrument, "order event") == target and e.action == "Buy"
        and e.quantity == 1 and e.order_state == "Accepted" and e.order_type == "Market"
        and isinstance(e.order_id, str) and bool(e.order_id.strip())
        and _utc(e.nt_time, "NT acceptance time") >= dispatched
    ]
    matches = [e for e in candidates if e.order_name == order_id_marker]
    if not matches and candidates:
        raise CanaryFailure("missing exact native correlation marker")
    if len(matches) != 1:
        raise CanaryFailure("missing exact post-dispatch native entry acceptance" if not matches else "duplicate exact post-dispatch native entry acceptance")
    entry = matches[0]
    matching_fills = [
        f for f in fills
        if f.id > watermarks.execution_id and f.order_id == entry.order_id and _exact_test(f.account)
        and _contract(f.instrument, "execution") == target and f.action == "Buy" and f.quantity == 1
        and isinstance(f.execution_id, str) and bool(f.execution_id.strip())
        and _utc(f.nt_time, "entry fill time") >= _utc(entry.nt_time, "NT acceptance time")
    ]
    if not matching_fills:
        linked = [f for f in fills if f.id > watermarks.execution_id and f.order_id == entry.order_id]
        if linked:
            raise CanaryFailure("partial or wrong native entry fill")
        raise CanaryFailure("missing exact native entry fill")
    if len(matching_fills) != 1:
        raise CanaryFailure("duplicate native entry fill")
    _validate_time_pair(entry.nt_time, matching_fills[0].nt_time)
    return entry, matching_fills[0]


def _protective_topology(events: Iterable[NativeOrderEvent], watermarks: Watermarks, contract: str, entry: NativeExecution, tick_size: float) -> tuple[NativeOrderEvent, NativeOrderEvent, dict[str, object]]:
    if not isinstance(tick_size, (int, float)) or isinstance(tick_size, bool) or tick_size <= 0:
        raise CanaryFailure("invalid authoritative tick size")
    target = _contract(contract, "resolved")
    children = [e for e in events if e.id > watermarks.order_event_id and _exact_test(e.account) and _contract(e.instrument, "protective order") == target and e.action == "Sell"]
    entry_time = _utc(entry.nt_time, "entry fill time")
    if any(_utc(e.nt_time, "protective order time") < entry_time or e.quantity != 1 or not isinstance(e.order_id, str) or not e.order_id.strip() or not isinstance(e.oco_id, str) or not e.oco_id.strip() for e in children):
        raise CanaryFailure("malformed protective child")
    by_order: dict[str, list[NativeOrderEvent]] = {}
    for child in children:
        by_order.setdefault(child.order_id, []).append(child)
    if len(by_order) != 2:
        raise CanaryFailure("expected exactly two native protective orders")
    values: list[NativeOrderEvent] = []
    for order_rows in by_order.values():
        if any(row.order_state not in {"Accepted", "Working"} for row in order_rows):
            raise CanaryFailure("protective child rejected or has invalid state")
        values.append(max(order_rows, key=lambda row: row.id))
    if len({e.oco_id for e in values}) != 1:
        raise CanaryFailure("protective orders do not share one nonblank OCO")
    stops = [e for e in values if isinstance(e.order_type, str) and "stop" in e.order_type.lower()]
    limits = [e for e in values if isinstance(e.order_type, str) and "limit" in e.order_type.lower()]
    if len(stops) != 1 or len(limits) != 1:
        raise CanaryFailure("protective orders are not one stop and one limit")
    expected_tp, expected_sl = _tick_round(entry.price + TP_TICKS * tick_size, tick_size), _tick_round(entry.price - SL_TICKS * tick_size, tick_size)
    if limits[0].limit_price != expected_tp or stops[0].stop_price != expected_sl:
        raise CanaryFailure("protective prices do not match authoritative tick topology")
    return limits[0], stops[0], {"oco_id": limits[0].oco_id, "tick_size": tick_size, "tp_price": expected_tp, "sl_price": expected_sl}


def _natural_exit(fills: Iterable[NativeExecution], watermarks: Watermarks, tp: NativeOrderEvent, sl: NativeOrderEvent, contract: str, entry_fill: NativeExecution) -> tuple[str, NativeExecution]:
    target, entry_time = _contract(contract, "resolved"), _utc(entry_fill.nt_time, "entry fill time")
    candidates = [
        f for f in fills if f.id > watermarks.execution_id and f.order_id in {tp.order_id, sl.order_id}
        and _exact_test(f.account) and _contract(f.instrument, "exit execution") == target
        and f.quantity == 1 and f.action == "Sell" and isinstance(f.execution_id, str)
        and bool(f.execution_id.strip()) and _utc(f.nt_time, "exit execution time") >= entry_time
    ]
    if not candidates:
        linked = [f for f in fills if f.id > watermarks.execution_id and f.order_id in {tp.order_id, sl.order_id}]
        if linked:
            raise CanaryFailure("wrong native protective exit")
        raise CanaryFailure("missing native protective exit")
    if len(candidates) != 1:
        raise CanaryFailure("ambiguous native protective exit")
    return ("natural_tp" if candidates[0].order_id == tp.order_id else "natural_sl"), candidates[0]


class EvidenceSource(Protocol):
    def lifecycle_schema_present(self) -> bool: ...
    def certifications(self, contract: str) -> Sequence[Certification]: ...
    def tick_size(self, instrument_id: str) -> float: ...
    def watermarks(self) -> Watermarks: ...
    def events(self, watermark: Watermarks) -> Sequence[NativeOrderEvent]: ...
    def executions(self, watermark: Watermarks) -> Sequence[NativeExecution]: ...


def _sql_text(sql: str) -> object:
    """Production SQLAlchemy statement constructor (intentionally no fallback)."""
    from sqlalchemy import text
    return text(sql)


class PostgresEvidence:
    """Read-only lifecycle evidence with explicit static or per-read session ownership.

    Static-session mode is reserved for hermetic adapter tests.  Production
    mode creates a fresh ``get_db()`` context for each query, so evidence reads
    dispatched through ``asyncio.to_thread()`` never use the advisory-lock
    session owned by the main thread.
    """
    def __init__(
        self,
        session: object | None = None,
        *,
        session_context_factory: Callable[[], ContextManager[object]] | None = None,
        text_factory: Callable[[str], object] | None = None,
    ) -> None:
        if (session is None) == (session_context_factory is None):
            raise ValueError("provide exactly one of session or session_context_factory")
        if session_context_factory is not None and not callable(session_context_factory):
            raise ValueError("session_context_factory must be callable")
        self._session = session
        self._session_context_factory = session_context_factory
        self._text_factory = text_factory or _sql_text

    def _rows(self, sql: str, args: dict[str, object] | None = None) -> list[object]:
        statement, parameters = self._text_factory(sql), args or {}
        if self._session_context_factory is None:
            if self._session is None:  # Constructor invariant; retain fail-closed behavior.
                raise CanaryFailure("missing static evidence session")
            return list(self._session.execute(statement, parameters).fetchall())
        # This factory call and the complete context lifetime occur in the
        # caller's thread.  _source_read routes synchronous production methods
        # into a worker thread, keeping the lock-owning session isolated.
        with self._session_context_factory() as session:
            return list(session.execute(statement, parameters).fetchall())
    @staticmethod
    def _v(row: object, name: str) -> object:
        mapping = getattr(row, "_mapping", None)
        if mapping is None or name not in mapping: raise CanaryFailure(f"malformed lifecycle source row: {name}")
        return mapping[name]
    def lifecycle_schema_present(self) -> bool:
        rows = self._rows("SELECT to_regclass('public.nt_order_events') AS present")
        if len(rows) != 1:
            raise CanaryFailure("malformed lifecycle schema prerequisite result")
        return self._v(rows[0], "present") is not None
    def certifications(self, contract: str) -> Sequence[Certification]:
        exact = _contract(contract, "resolved")
        root = exact.split(" ", 1)[0]
        # The certification table is append-only and per live_strategy_id.  A
        # LATERAL latest-row selection makes every currently enabled seat
        # visible exactly once, including seats with no certification or whose
        # newest certification is for a stale/wrong contract.
        rows = self._rows("""
            SELECT ls.id AS live_strategy_id,
                   c.id, c.contract_symbol, c.status, c.certified_at, c.evidence
              FROM live_strategies AS ls
              JOIN winners AS w ON w.id = ls.winner_id
              JOIN instruments AS i ON i.id = w.instrument_id
              LEFT JOIN LATERAL (
                    SELECT id, contract_symbol, status, certified_at, evidence
                      FROM canonical_contract_certifications
                     WHERE live_strategy_id = ls.id
                     ORDER BY certified_at DESC, id DESC
                     LIMIT 1
              ) AS c ON TRUE
             WHERE ls.is_enabled = TRUE AND i.symbol = :root
             ORDER BY ls.id
        """, {"root": root})
        return [Certification(
            self._v(r, "id"), self._v(r, "live_strategy_id"),
            self._v(r, "contract_symbol"), self._v(r, "status"),
            self._v(r, "certified_at"), self._v(r, "evidence"),
        ) for r in rows]
    def tick_size(self, instrument_id: str) -> float:
        rows=self._rows("SELECT tick_size FROM instruments WHERE id=:id", {"id":instrument_id})
        if len(rows)!=1: raise CanaryFailure("missing authoritative instrument tick size")
        return float(self._v(rows[0],"tick_size"))
    def watermarks(self) -> Watermarks:
        return Watermarks(int(self._v(self._rows("SELECT COALESCE(MAX(id),0) AS id FROM nt_order_events")[0],"id")), int(self._v(self._rows("SELECT COALESCE(MAX(id),0) AS id FROM nt_executions")[0],"id")))
    @staticmethod
    def _price(value: object, field: str, *, required: bool = False) -> float | None:
        if value is None:
            if required:
                raise CanaryFailure(f"missing NT {field}")
            return None
        if isinstance(value, bool):
            raise CanaryFailure(f"malformed NT {field}")
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise CanaryFailure(f"malformed NT {field}") from exc
        if not math.isfinite(result):
            raise CanaryFailure(f"malformed NT {field}")
        return result

    @staticmethod
    def _order_action(value: object) -> str:
        if value in {"Buy", "Sell"}:
            return value
        raise CanaryFailure("malformed NT order_action")

    @staticmethod
    def _execution_action(value: object) -> str:
        # Execution-side NT semantics are position side, not order action.
        # The canary opens one Long and exits it with one Short.
        if value == "Long":
            return "Buy"
        if value == "Short":
            return "Sell"
        raise CanaryFailure("malformed NT execution side")

    def events(self, watermark: Watermarks) -> Sequence[NativeOrderEvent]:
        rows = self._rows("""
            SELECT id, order_id, account, instrument, order_action, quantity,
                   order_state, order_type, oco_id, nt_time, limit_price,
                   stop_price, received_at, order_name
              FROM nt_order_events
             WHERE id > :id
        """, {"id": watermark.order_event_id})
        return [NativeOrderEvent(
            self._v(r, "id"), self._v(r, "order_id"), self._v(r, "account"),
            self._v(r, "instrument"), self._order_action(self._v(r, "order_action")),
            self._v(r, "quantity"), self._v(r, "order_state"),
            self._v(r, "order_type"), self._v(r, "oco_id"), self._v(r, "nt_time"),
            self._price(self._v(r, "limit_price"), "limit price"),
            self._price(self._v(r, "stop_price"), "stop price"),
            self._v(r, "received_at"),
            self._v(r, "order_name"),
        ) for r in rows]

    def executions(self, watermark: Watermarks) -> Sequence[NativeExecution]:
        rows = self._rows("""
            SELECT id, execution_id, order_id, account, instrument, side,
                   quantity, price, nt_time
              FROM nt_executions
             WHERE id > :id
        """, {"id": watermark.execution_id})
        return [NativeExecution(
            self._v(r, "id"), self._v(r, "execution_id"), self._v(r, "order_id"),
            self._v(r, "account"), self._v(r, "instrument"),
            self._execution_action(self._v(r, "side")), self._v(r, "quantity"),
            self._price(self._v(r, "price"), "execution price", required=True),
            self._v(r, "nt_time"),
        ) for r in rows]


def _maintenance_canary_eligible(account: object) -> bool:
    """The only explicit maintenance-canary exception; no normal gate is forged."""
    return account == TEST_ACCOUNT


def _source_revision() -> str:
    """Receipt the revision and explicitly bind dirty content to a hash."""
    content_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    try:
        revision_result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=REPO_ROOT,
            check=True, text=True, capture_output=True, timeout=5,
        )
        revision = revision_result.stdout.strip()
        if len(revision) == 40 and all(char in "0123456789abcdef" for char in revision):
            dirty = subprocess.run(
                ["git", "status", "--porcelain"], cwd=REPO_ROOT,
                check=True, text=True, capture_output=True, timeout=5,
            ).stdout.strip()
            return f"git:{revision}" if not dirty else f"git:{revision}+dirty:sha256:{content_hash}"
    except (OSError, subprocess.SubprocessError):
        pass
    return "sha256:" + content_hash


async def _settled_flat(trader: object) -> tuple[int, int]:
    first = _test_state(await _strict_snapshot(trader))
    if first != (0, 0): raise CanaryFailure("Test account is not flat with zero working orders")
    await asyncio.sleep(0.05)
    second = _test_state(await _strict_snapshot(trader))
    if second != (0, 0): raise CanaryFailure("Test account did not remain flat with zero working orders")
    return second


async def _copier_tabs(reader: Callable[[], str]) -> tuple[object, ...]:
    raw = await _source_read(reader)
    if not isinstance(raw, str):
        raise CanaryFailure("authoritative copier reader returned non-text XML")
    return _assert_copier_isolated(raw)


async def _read_lifecycle(source: EvidenceSource, watermark: Watermarks) -> tuple[Sequence[NativeOrderEvent], Sequence[NativeExecution]]:
    events, executions = await asyncio.gather(
        _source_read(source.events, watermark), _source_read(source.executions, watermark),
    )
    if not isinstance(events, Sequence) or not isinstance(executions, Sequence):
        raise CanaryFailure("malformed native lifecycle evidence response")
    return events, executions


async def _contain_after_dispatch(trader: object, source: EvidenceSource, lease: SimRalphTestOwnership, watermark: Watermarks, leg: LegReport, report: CanaryReport, before_non_test: tuple[str, ...], copier_before: tuple[tuple[object, ...], ...], copier_reader: Callable[[], str]) -> None:
    """Bounded, Test-account-wide containment for every unsettled dispatch outcome."""
    leg.forced_cleanup = True
    report.forced_cleanup += 1
    cleanup_notes: list[str] = []

    async def flatten(reason: str) -> None:
        # Never sweep after losing the advisory lock: a successor may own this
        # shared Test account and its positions must not be touched.
        lease.assert_held()
        flattened = await _bounded(
            trader.flatten_account(
                TEST_ACCOUNT,
                before_each_flatten=lease.assert_held,
                raise_on_degraded=True,
            ),
            "account-wide flatten_account",
        )
        if not isinstance(flattened, dict) or flattened.get("ok") is not True:
            raise CanaryFailure("account-wide flatten_account was not acknowledged")
        cleanup_notes.append(reason)

    await flatten("initial account-wide flatten acknowledged")
    quiescent_until = asyncio.get_running_loop().time() + QUIESCENCE_SECONDS
    while asyncio.get_running_loop().time() < quiescent_until:
        events, fills = await _read_lifecycle(source, watermark)
        try:
            _assert_no_non_test_native_mutation(events, fills)
        except CanaryFailure:
            report.non_test_mutation_count += 1
            raise
        snapshot = await _strict_snapshot(trader)
        if _non_test_fingerprint(snapshot) != before_non_test:
            report.non_test_mutation_count += 1
            raise CanaryFailure("non-Test-account mutation detected during containment")
        # An accepted entry after a rejected/timeout webhook is delayed broker
        # acceptance.  The position/order snapshot determines whether a second
        # flatten is required; we never retry the submission itself.
        delayed_acceptance = any(
            e.id > watermark.order_event_id and _exact_test(e.account)
            and e.action == "Buy" and e.order_state == "Accepted" for e in events
        )
        if delayed_acceptance and _test_state(snapshot) != (0, 0):
            await flatten("re-flattened delayed accepted exposure")
        await asyncio.sleep(min(SETTLE_POLL_SECONDS, max(0.0, quiescent_until - asyncio.get_running_loop().time())))
    # One final evidence/snapshot pass closes the race at the quiescence edge;
    # if it observes delayed exposure, flatten once more before certification.
    events, fills = await _read_lifecycle(source, watermark)
    try:
        _assert_no_non_test_native_mutation(events, fills)
    except CanaryFailure:
        report.non_test_mutation_count += 1
        raise
    final_snapshot = await _strict_snapshot(trader)
    if _non_test_fingerprint(final_snapshot) != before_non_test:
        report.non_test_mutation_count += 1
        raise CanaryFailure("non-Test-account mutation detected during containment")
    delayed_acceptance = any(e.id > watermark.order_event_id and _exact_test(e.account) and e.action == "Buy" and e.order_state == "Accepted" for e in events)
    if delayed_acceptance and _test_state(final_snapshot) != (0, 0):
        await flatten("re-flattened delayed accepted exposure at quiescence edge")
    final_positions, final_orders = await _settled_flat(trader)
    report.final_test_position_count, report.final_test_working_order_count = final_positions, final_orders
    cleanup_notes.append("two settled account-wide flat/zero-working snapshots")
    if _copier_fingerprint(await _copier_tabs(copier_reader)) != copier_before:
        raise CanaryFailure("copier configuration changed during containment")
    leg.cleanup_detail = "; ".join(cleanup_notes)


async def _execute_leg(trader: object, source: EvidenceSource, lease: SimRalphTestOwnership, symbol: str, contract: str, copier_reader: Callable[[], str], report: CanaryReport, poll_seconds: float) -> LegReport:
    marker = f"simralph-canary-{report.run_uuid}-{symbol}"
    leg = LegReport(symbol, f"{symbol}.v.0", contract, order_id_marker=marker)
    deadline = asyncio.get_running_loop().time() + LEG_TIMEOUT_SECONDS
    dispatched = False
    watermark: Watermarks | None = None
    before_non_test: tuple[str, ...] = ()
    copier_before: tuple[tuple[object, ...], ...] = ()
    original: BaseException | None = None
    try:
        lease.assert_held()
        certifications = _passing_certifications(source.certifications(contract), contract, _now())
        leg.certification = {"contract": contract, "references": [
            {"id": cert.id, "live_strategy_id": cert.live_strategy_id, "certified_at": cert.certified_at.isoformat()}
            for cert in certifications
        ]}
        eligible = _maintenance_canary_eligible(TEST_ACCOUNT)
        leg.maintenance_predicate = {"predicate": "exact_simralph_test_maintenance_canary", "account": TEST_ACCOUNT, "eligible": eligible}
        if not eligible:
            raise CanaryFailure("SimRalph-Test maintenance-canary predicate denied")
        copier_before = _copier_fingerprint(await _copier_tabs(copier_reader))
        snapshot = await _strict_snapshot(trader)
        if _test_state(snapshot) != (0, 0):
            raise CanaryFailure("Test account is not flat with zero working orders before dispatch")
        before_non_test = _non_test_fingerprint(snapshot)
        watermark = source.watermarks()
        leg.watermarks = asdict(watermark)
        lease.assert_held()
        dispatch_at = _now()
        leg.ralph_dispatch_at = dispatch_at.isoformat()
        dispatched = True
        report.dispatched += 1
        result = await _bounded(trader.place_bracket(account_name=TEST_ACCOUNT, instrument_id=leg.instrument_id, action="Buy", quantity=1, tp_ticks=TP_TICKS, sl_ticks=SL_TICKS, order_id=marker), "place_bracket")
        leg.webhook_response_observed_at = _now().isoformat()
        leg.webhook_status, leg.webhook_error = getattr(result, "status", None), getattr(result, "error", None)
        if leg.webhook_error or leg.webhook_status not in {"Sent", "Working", "Filled"}:
            raise CanaryFailure("webhook rejected or outcome unknown; no retry")
        while asyncio.get_running_loop().time() <= deadline:
            lease.assert_held()
            events, fills = await _read_lifecycle(source, watermark)
            leg.source_rows = {
                "observed_order_event_ids": [row.id for row in events],
                "observed_order_ids": [row.order_id for row in events],
                "observed_order_names": [row.order_name for row in events],
                "observed_execution_row_ids": [row.id for row in fills],
                "observed_execution_ids": [row.execution_id for row in fills],
            }
            snapshot_now = await _strict_snapshot(trader)
            if _non_test_fingerprint(snapshot_now) != before_non_test:
                report.non_test_mutation_count += 1
                raise CanaryFailure("non-Test-account mutation detected")
            try:
                _assert_no_non_test_native_mutation(events, fills)
            except CanaryFailure:
                report.non_test_mutation_count += 1
                raise
            try:
                entry, fill = _post_watermark_entry(events, fills, watermark, contract, dispatch_at, marker)
                tick_size = await _source_read(source.tick_size, leg.instrument_id)
                tp, sl, topology = _protective_topology(events, watermark, contract, fill, tick_size)  # type: ignore[arg-type]
                mode, exit_fill = _natural_exit(fills, watermark, tp, sl, contract, fill)
            except CanaryFailure as exc:
                # Only missing evidence can be transient.  Every contradictory
                # lifecycle/topology/account condition is terminal at once.
                if str(exc).startswith("missing exact post-dispatch") or str(exc).startswith("missing exact native entry fill") or str(exc).startswith("missing native protective exit"):
                    if asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(max(0.01, poll_seconds))
                        continue
                raise
            leg.entry_order_id, leg.entry_execution_id = entry.order_id, fill.execution_id
            leg.source_rows = {**(leg.source_rows or {}), "entry_order_event_id": entry.id, "entry_execution_row_id": fill.id, "tp_order_event_id": tp.id, "sl_order_event_id": sl.id, "exit_execution_row_id": exit_fill.id}
            leg.tp_order_id, leg.sl_order_id = tp.order_id, sl.order_id
            leg.exit_order_id, leg.exit_execution_id, leg.exit_mode = exit_fill.order_id, exit_fill.execution_id, mode
            leg.nt_acceptance_at, leg.nt_fill_at = _utc(entry.nt_time, "acceptance").isoformat(), _utc(fill.nt_time, "fill").isoformat()
            leg.webhook_received_at = _utc(entry.received_at, "native received").isoformat() if entry.received_at else None
            leg.detection_at, leg.acceptance_to_fill_ms = _now().isoformat(), _validate_time_pair(entry.nt_time, fill.nt_time)
            leg.expected_topology, leg.observed_topology = topology, {"oco_id": tp.oco_id, "tp_price": tp.limit_price, "sl_price": sl.stop_price}
            after = await _strict_snapshot(trader)
            if _test_state(after) != (0, 0):
                raise CanaryFailure("Test account was not flat after natural exit")
            if _non_test_fingerprint(after) != before_non_test:
                report.non_test_mutation_count += 1
                raise CanaryFailure("non-Test-account mutation detected")
            if _copier_fingerprint(await _copier_tabs(copier_reader)) != copier_before:
                raise CanaryFailure("copier configuration changed")
            if mode == "natural_tp": report.natural_tp += 1
            else: report.natural_sl += 1
            return leg
        raise CanaryFailure("fresh ten-minute leg deadline expired")
    except BaseException as exc:
        original = exc
        leg.failure = str(exc) or exc.__class__.__name__
        if dispatched and watermark is not None:
            try:
                await _contain_after_dispatch(trader, source, lease, watermark, leg, report, before_non_test, copier_before, copier_reader)
            except BaseException as cleanup_exc:
                leg.cleanup_detail = f"containment failed: {cleanup_exc}"
                if isinstance(cleanup_exc, CanaryFailure) and "non-Test" in str(cleanup_exc):
                    report.non_test_mutation_count += 1
                leg.failure = f"{leg.failure}; containment failed: {cleanup_exc}"
                # The process-control signal that caused containment remains
                # authoritative even if containment itself reports a failure.
                if not isinstance(original, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                    original = cleanup_exc
        if leg not in report.legs:
            report.legs.append(leg)
        # Process-control exceptions must retain their original meaning after
        # containment.  Converting Ctrl-C or an explicit process exit into a
        # canary failure would prevent the caller from applying its normal
        # shutdown policy.
        if isinstance(original, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise original
        if isinstance(original, CanaryFailure):
            raise original
        raise CanaryFailure(leg.failure) from original


def _build_trader() -> object:
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader
    return CrossTradeTrader(CrossTradeClient())


def _get_db() -> ContextManager[object]:
    from src.database.connection import get_db
    return get_db()


def _read_copier_xml(host: str) -> str:
    result=subprocess.run(["ssh",host,"Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'"],check=True,text=True,capture_output=True,timeout=60)
    return result.stdout


def run(*, account: str = TEST_ACCOUNT, execute: bool = False, trader: object | None = None, evidence_source: EvidenceSource | None = None, ownership_factory: Callable[[], SimRalphTestOwnership] | None = None, copier_reader: Callable[[], str] | None = None, nt_host: str = "nt-windows", poll_seconds: float = .1) -> tuple[int, CanaryReport]:
    _require_test_account(account)
    report=CanaryReport(str(uuid.uuid4()), _source_revision(), account, not execute)
    resolved={symbol:_resolve_contract(symbol) for symbol in SYMBOL_SEQUENCE}
    if not execute:
        report.legs=[LegReport(s,f"{s}.v.0",resolved[s],exit_mode="dry_run") for s in SYMBOL_SEQUENCE]; return 0,report
    lease: SimRalphTestOwnership | None = None
    broker: object | None = None
    code = 1
    try:
        lease = (ownership_factory or (lambda: acquire_simralph_test_ownership(_get_db)))()
        report.ownership = "acquired"
        source = evidence_source or PostgresEvidence(session_context_factory=_get_db)
        if not source.lifecycle_schema_present():
            report.lifecycle_schema = "missing"
            raise CanaryFailure("missing lifecycle schema prerequisite: nt_order_events (#1656)")
        report.lifecycle_schema = "present"
        broker = trader or _build_trader()
        reader = copier_reader or (lambda: _read_copier_xml(nt_host))
        async def sequence() -> None:
            for symbol in SYMBOL_SEQUENCE:
                report.legs.append(await _execute_leg(broker, source, lease, symbol, resolved[symbol], reader, report, poll_seconds))
                report.passed += 1
        asyncio.run(sequence())
        report.final_test_position_count, report.final_test_working_order_count = asyncio.run(_settled_flat(broker))
        code = 0
    except Exception as exc:
        report.failure = str(exc)
        report.failed = max(1, report.dispatched - report.passed)
    finally:
        close = getattr(getattr(broker, "client", None), "close", None)
        if close is not None:
            try:
                asyncio.run(close())
            except Exception as exc:
                report.failure = f"{report.failure or ''}; CrossTrade client close failed: {exc}".strip("; ")
                code = 1
        if lease is not None:
            try:
                lease.release()
                report.ownership = "released"
            except OwnershipError as exc:
                report.ownership = "release_failed"
                report.failure = f"{report.failure or ''}; ownership release failed: {exc}".strip("; ")
                code = 1
    return code, report


def main(argv: Sequence[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument("--execute",action="store_true"); parser.add_argument("--account",default=TEST_ACCOUNT); parser.add_argument("--nt-host",default="nt-windows"); parser.add_argument("--json",action="store_true")
    args=parser.parse_args(argv)
    try: code, report=run(account=args.account,execute=args.execute,nt_host=args.nt_host)
    except ValueError as exc: print(f"ERROR: {exc}",file=sys.stderr); return 2
    print(json.dumps(asdict(report),default=str,sort_keys=True) if args.json else f"SUMMARY: dispatched={report.dispatched} passed={report.passed} failed={report.failed} failure={report.failure or '-'}")
    return code

if __name__ == "__main__": raise SystemExit(main())
