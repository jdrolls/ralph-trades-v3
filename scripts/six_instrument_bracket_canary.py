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
import json
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"
for path in (SCRIPT_DIR, ENGINE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from copier_coverage_reconcile import normalize_account, parse_copier_tabs
from simralph_test_ownership import OwnershipError, SimRalphTestOwnership, acquire_simralph_test_ownership
from src.live.canonical_feed_gate import CanonicalFeedGateDecision, entry_allowed
from src.live.stale_tick_detector import canonical_nt_contract

TEST_ACCOUNT = "SimRalph-Test"
SYMBOL_SEQUENCE = ("ES", "MNQ", "GC", "MCL", "ZN", "PL")
ACCEPTANCE_TO_FILL_SECONDS = 2.0
LEG_TIMEOUT_SECONDS = 600.0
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
    webhook_received_at: datetime | None = None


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
    certification: dict[str, object] | None = None
    canonical_gate: dict[str, object] | None = None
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
    forced_cleanup: bool = False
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
    return account == TEST_ACCOUNT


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


def _passing_certification(rows: Iterable[Certification], contract: str, now: datetime) -> Certification:
    exact = _contract(contract, "resolved")
    candidates: list[Certification] = []
    for row in rows:
        if not isinstance(row, Certification) or _contract(row.contract, "certification") != exact:
            continue
        certified = _utc(row.certified_at, "certification timestamp")
        if row.status == "pass" and timedelta(0) <= now - certified <= timedelta(minutes=5):
            candidates.append(row)
    if len(candidates) != 1:
        raise CanaryFailure("missing, stale, failed, wrong-contract, or ambiguous certification")
    return candidates[0]


def _assert_copier_isolated(xml_text: str) -> tuple[object, ...]:
    try:
        tabs = tuple(parse_copier_tabs(xml_text))
    except Exception as exc:
        raise CanaryFailure(f"cannot parse authoritative copier configuration: {exc}") from exc
    target = normalize_account(TEST_ACCOUNT)
    for tab in tabs:
        if normalize_account(tab.master) == target or any(normalize_account(f.account) == target for f in tab.followers):
            raise CanaryFailure("SimRalph-Test is present in copier configuration")
    return tabs


def _copier_fingerprint(tabs: Sequence[object]) -> tuple[tuple[object, ...], ...]:
    return tuple(sorted((getattr(t, "master"), getattr(t, "instrument"), tuple((f.account, f.on) for f in t.followers)) for t in tabs))


async def _strict_snapshot(trader: object) -> tuple[list[object], list[dict[str, Any]]]:
    positions, orders = await asyncio.gather(
        trader.get_positions(account_name=None, raise_on_degraded=True),
        trader.get_orders(account_name=None, raise_on_degraded=True),
    )
    if not isinstance(positions, list) or not isinstance(orders, list) or any(not isinstance(order, dict) for order in orders):
        raise CanaryFailure("malformed strict broker snapshot")
    return positions, orders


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


def _validate_time_pair(accepted: datetime, filled: datetime) -> float:
    start, end = _utc(accepted, "NT acceptance time"), _utc(filled, "NT fill time")
    milliseconds = (end - start).total_seconds() * 1000
    if milliseconds < 0 or milliseconds > ACCEPTANCE_TO_FILL_SECONDS * 1000:
        raise CanaryFailure("NT acceptance-to-fill is outside [0, 2.0] seconds")
    return milliseconds


def _post_watermark_entry(events: Iterable[NativeOrderEvent], fills: Iterable[NativeExecution], watermarks: Watermarks, contract: str) -> tuple[NativeOrderEvent, NativeExecution]:
    target = _contract(contract, "resolved")
    matches = [e for e in events if e.id > watermarks.order_event_id and _exact_test(e.account) and _contract(e.instrument, "order event") == target and e.action == "Buy" and e.quantity == 1 and e.order_state == "Accepted" and bool(e.order_id.strip())]
    if len(matches) != 1:
        raise CanaryFailure("missing exact post-watermark native entry acceptance" if not matches else "duplicate exact post-watermark native entry acceptance")
    entry = matches[0]
    matching_fills = [f for f in fills if f.id > watermarks.execution_id and f.order_id == entry.order_id and _exact_test(f.account) and _contract(f.instrument, "execution") == target and f.action == "Buy" and f.quantity == 1 and bool(f.execution_id.strip())]
    if len(matching_fills) != 1:
        raise CanaryFailure("missing, duplicate, partial, or wrong native entry fill")
    _validate_time_pair(entry.nt_time, matching_fills[0].nt_time)
    return entry, matching_fills[0]


def _protective_topology(events: Iterable[NativeOrderEvent], watermarks: Watermarks, contract: str, entry: NativeExecution, tick_size: float) -> tuple[NativeOrderEvent, NativeOrderEvent, dict[str, object]]:
    if not isinstance(tick_size, (int, float)) or isinstance(tick_size, bool) or tick_size <= 0:
        raise CanaryFailure("invalid authoritative tick size")
    target = _contract(contract, "resolved")
    children = [e for e in events if e.id > watermarks.order_event_id and _exact_test(e.account) and _contract(e.instrument, "protective order") == target and e.quantity == 1 and e.action == "Sell" and bool(e.order_id.strip()) and bool(e.oco_id.strip())]
    unique = {e.order_id: e for e in children}
    if len(unique) != 2:
        raise CanaryFailure("expected exactly two native protective orders")
    values = list(unique.values())
    if len({e.oco_id for e in values}) != 1:
        raise CanaryFailure("protective orders do not share one nonblank OCO")
    stops = [e for e in values if "stop" in e.order_type.lower()]
    limits = [e for e in values if any(x in e.order_type.lower() for x in ("limit", "target", "profit"))]
    if len(stops) != 1 or len(limits) != 1:
        raise CanaryFailure("protective orders are not one stop and one limit")
    expected_tp, expected_sl = _tick_round(entry.price + TP_TICKS * tick_size, tick_size), _tick_round(entry.price - SL_TICKS * tick_size, tick_size)
    if limits[0].limit_price != expected_tp or stops[0].stop_price != expected_sl:
        raise CanaryFailure("protective prices do not match authoritative tick topology")
    return limits[0], stops[0], {"oco_id": limits[0].oco_id, "tick_size": tick_size, "tp_price": expected_tp, "sl_price": expected_sl}


def _natural_exit(fills: Iterable[NativeExecution], watermarks: Watermarks, tp: NativeOrderEvent, sl: NativeOrderEvent) -> tuple[str, NativeExecution]:
    candidates = [f for f in fills if f.id > watermarks.execution_id and f.order_id in {tp.order_id, sl.order_id} and f.quantity == 1 and f.action == "Sell"]
    if len(candidates) != 1:
        raise CanaryFailure("missing or ambiguous native protective exit")
    return ("natural_tp" if candidates[0].order_id == tp.order_id else "natural_sl"), candidates[0]


class EvidenceSource(Protocol):
    def lifecycle_schema_present(self) -> bool: ...
    def certifications(self, contract: str) -> Sequence[Certification]: ...
    def tick_size(self, instrument_id: str) -> float: ...
    def watermarks(self) -> Watermarks: ...
    def events(self, watermark: Watermarks) -> Sequence[NativeOrderEvent]: ...
    def executions(self, watermark: Watermarks) -> Sequence[NativeExecution]: ...


class PostgresEvidence:
    """Read-only evidence adapter on the ownership session; no migration is attempted."""
    def __init__(self, session: object) -> None: self.session = session
    def _rows(self, sql: str, args: dict[str, object] = {}) -> list[object]:
        from sqlalchemy import text
        return list(self.session.execute(text(sql), args).fetchall())
    @staticmethod
    def _v(row: object, name: str) -> object:
        mapping = getattr(row, "_mapping", None)
        if mapping is None or name not in mapping: raise CanaryFailure(f"malformed lifecycle source row: {name}")
        return mapping[name]
    def lifecycle_schema_present(self) -> bool:
        return self._rows("SELECT to_regclass('public.nt_order_events') AS present")[0]._mapping["present"] is not None
    def certifications(self, contract: str) -> Sequence[Certification]:
        return [Certification(self._v(r,"id"), self._v(r,"live_strategy_id"), self._v(r,"contract_symbol"), self._v(r,"status"), self._v(r,"certified_at"), self._v(r,"evidence")) for r in self._rows("SELECT id, live_strategy_id, contract_symbol, status, certified_at, evidence FROM canonical_contract_certifications WHERE contract_symbol = :contract", {"contract": contract})]
    def tick_size(self, instrument_id: str) -> float:
        rows=self._rows("SELECT tick_size FROM instruments WHERE id=:id", {"id":instrument_id})
        if len(rows)!=1: raise CanaryFailure("missing authoritative instrument tick size")
        return float(self._v(rows[0],"tick_size"))
    def watermarks(self) -> Watermarks:
        return Watermarks(int(self._v(self._rows("SELECT COALESCE(MAX(id),0) AS id FROM nt_order_events")[0],"id")), int(self._v(self._rows("SELECT COALESCE(MAX(id),0) AS id FROM nt_executions")[0],"id")))
    def events(self, watermark: Watermarks) -> Sequence[NativeOrderEvent]:
        rows=self._rows("SELECT id, order_id, account, instrument, action, quantity, order_state, order_type, oco_id, nt_time, limit_price, stop_price, webhook_received_at FROM nt_order_events WHERE id > :id", {"id":watermark.order_event_id})
        return [NativeOrderEvent(*(self._v(r,n) for n in ("id","order_id","account","instrument","action","quantity","order_state","order_type","oco_id","nt_time","limit_price","stop_price","webhook_received_at"))) for r in rows]
    def executions(self, watermark: Watermarks) -> Sequence[NativeExecution]:
        rows=self._rows("SELECT id, execution_id, order_id, account, instrument, action, quantity, price, nt_time FROM nt_executions WHERE id > :id", {"id":watermark.execution_id})
        return [NativeExecution(*(self._v(r,n) for n in ("id","execution_id","order_id","account","instrument","action","quantity","price","nt_time"))) for r in rows]


async def _settled_flat(trader: object) -> tuple[int, int]:
    first = _test_state(await _strict_snapshot(trader))
    if first != (0, 0): raise CanaryFailure("Test account is not flat with zero working orders")
    await asyncio.sleep(0.05)
    second = _test_state(await _strict_snapshot(trader))
    if second != (0, 0): raise CanaryFailure("Test account did not remain flat with zero working orders")
    return second


async def _execute_leg(trader: object, source: EvidenceSource, lease: SimRalphTestOwnership, symbol: str, contract: str, copier_reader: Callable[[], str], report: CanaryReport, poll_seconds: float) -> LegReport:
    leg = LegReport(symbol, f"{symbol}.v.0", contract)
    deadline = asyncio.get_running_loop().time() + LEG_TIMEOUT_SECONDS
    dispatched = False
    before_non_test: tuple[str, ...] = ()
    copier_before: tuple[tuple[object, ...], ...] = ()
    try:
        lease.assert_held()
        cert = _passing_certification(source.certifications(contract), contract, _now())
        leg.certification = {"id": cert.id, "live_strategy_id": cert.live_strategy_id, "contract": cert.contract, "certified_at": cert.certified_at.isoformat()}
        # Deliberately invoke the production gate helper: its exact Test-account
        # maintenance exception is eligibility evidence, not a bypass mutation.
        decision = CanonicalFeedGateDecision(False, True, 0, ("canary_maintenance_exception",))
        eligible = entry_allowed(decision, account_name=TEST_ACCOUNT)
        leg.canonical_gate = {"allowed": decision.allowed, "maintenance_mode": decision.maintenance_mode, "reasons": list(decision.reasons), "eligible": eligible}
        if not eligible: raise CanaryFailure("canonical feed gate denied SimRalph-Test")
        copier_before = _copier_fingerprint(_assert_copier_isolated(copier_reader()))
        snapshot = await _strict_snapshot(trader)
        if _test_state(snapshot) != (0, 0): raise CanaryFailure("Test account is not flat with zero working orders before dispatch")
        before_non_test = _non_test_fingerprint(snapshot)
        watermark = source.watermarks(); leg.watermarks = asdict(watermark)
        lease.assert_held()
        leg.ralph_dispatch_at = _now().isoformat(); dispatched = True; report.dispatched += 1
        result = await trader.place_bracket(account_name=TEST_ACCOUNT, instrument_id=leg.instrument_id, action="Buy", quantity=1, tp_ticks=TP_TICKS, sl_ticks=SL_TICKS)
        leg.webhook_response_observed_at = _now().isoformat(); leg.webhook_status=getattr(result,"status",None); leg.webhook_error=getattr(result,"error",None)
        # Zero IDs are expected webhook behavior and are intentionally never read.
        if leg.webhook_error or leg.webhook_status not in {"Sent", "Working", "Filled"}: raise CanaryFailure("webhook rejected or outcome unknown; no retry")
        while asyncio.get_running_loop().time() <= deadline:
            lease.assert_held()
            events, fills = source.events(watermark), source.executions(watermark)
            try:
                entry, fill = _post_watermark_entry(events, fills, watermark, contract)
                tp, sl, topology = _protective_topology(events, watermark, contract, fill, source.tick_size(leg.instrument_id))
                mode, exit_fill = _natural_exit(fills, watermark, tp, sl)
                leg.entry_order_id, leg.entry_execution_id = entry.order_id, fill.execution_id
                leg.source_rows = {"entry_order_event_id": entry.id, "entry_execution_row_id": fill.id, "tp_order_event_id": tp.id, "sl_order_event_id": sl.id, "exit_execution_row_id": exit_fill.id}
                leg.tp_order_id, leg.sl_order_id = tp.order_id, sl.order_id
                leg.exit_order_id, leg.exit_execution_id, leg.exit_mode = exit_fill.order_id, exit_fill.execution_id, mode
                leg.nt_acceptance_at, leg.nt_fill_at = _utc(entry.nt_time,"acceptance").isoformat(), _utc(fill.nt_time,"fill").isoformat()
                leg.webhook_received_at = _utc(entry.webhook_received_at,"webhook received").isoformat() if entry.webhook_received_at else None
                leg.detection_at = _now().isoformat(); leg.acceptance_to_fill_ms = _validate_time_pair(entry.nt_time, fill.nt_time)
                leg.expected_topology=topology; leg.observed_topology={"oco_id":tp.oco_id,"tp_price":tp.limit_price,"sl_price":sl.stop_price}
                after = await _strict_snapshot(trader)
                if _test_state(after) != (0, 0):
                    raise CanaryFailure("Test account was not flat after natural exit")
                if _non_test_fingerprint(after) != before_non_test:
                    report.non_test_mutation_count += 1
                    raise CanaryFailure("non-Test-account mutation detected")
                if _copier_fingerprint(_assert_copier_isolated(copier_reader())) != copier_before:
                    raise CanaryFailure("copier configuration changed")
                return leg
            except CanaryFailure as exc:
                # Only absence can be transient. A contradictory lifecycle row or
                # either account/copier fence is terminal immediately; waiting
                # could let a momentary unsafe mutation disappear from evidence.
                message = str(exc)
                terminal = (
                    "malformed", "outside", "do not share", "not one stop", "prices do not",
                    "not flat", "non-Test", "copier configuration", "SimRalph-Test is present",
                    "invalid authoritative", "session lost", "ownership is not held",
                )
                if any(part in message for part in terminal) or asyncio.get_running_loop().time() >= deadline:
                    raise exc
                await asyncio.sleep(max(0.01, poll_seconds))
        raise CanaryFailure("fresh ten-minute leg deadline expired")
    except Exception as exc:
        leg.failure=str(exc)
        if dispatched:
            leg.forced_cleanup = True
            report.forced_cleanup += 1
            flattened = await trader.flatten_position(TEST_ACCOUNT, leg.instrument_id)
            if flattened is not True:
                raise CanaryFailure("scoped flatten_position was not acknowledged") from exc
            await _settled_flat(trader)
            after_cleanup = await _strict_snapshot(trader)
            if before_non_test and _non_test_fingerprint(after_cleanup) != before_non_test:
                report.non_test_mutation_count += 1
                raise CanaryFailure("non-Test-account mutation detected during containment") from exc
            if copier_before and _copier_fingerprint(_assert_copier_isolated(copier_reader())) != copier_before:
                raise CanaryFailure("copier configuration changed during containment") from exc
        raise CanaryFailure(leg.failure) from exc


def _build_trader() -> object:
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader
    return CrossTradeTrader(CrossTradeClient())


def _get_db_context() -> object:
    from src.database.connection import get_db
    return get_db()


def _read_copier_xml(host: str) -> str:
    result=subprocess.run(["ssh",host,"Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'"],check=True,text=True,capture_output=True,timeout=60)
    return result.stdout


def run(*, account: str = TEST_ACCOUNT, execute: bool = False, trader: object | None = None, evidence_source: EvidenceSource | None = None, ownership_factory: Callable[[], SimRalphTestOwnership] | None = None, copier_reader: Callable[[], str] | None = None, nt_host: str = "nt-windows", poll_seconds: float = .1) -> tuple[int, CanaryReport]:
    _require_test_account(account)
    report=CanaryReport(str(uuid.uuid4()), "1593", account, not execute)
    resolved={symbol:_resolve_contract(symbol) for symbol in SYMBOL_SEQUENCE}
    if not execute:
        report.legs=[LegReport(s,f"{s}.v.0",resolved[s],exit_mode="dry_run") for s in SYMBOL_SEQUENCE]; return 0,report
    lease: SimRalphTestOwnership | None = None
    broker: object | None = None
    code = 1
    try:
        lease = (ownership_factory or (lambda: acquire_simralph_test_ownership(_get_db_context)))()
        report.ownership = "acquired"
        source = evidence_source or PostgresEvidence(lease.session)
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
