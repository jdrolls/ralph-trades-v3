#!/usr/bin/env python3
"""Fail-closed, isolated six-instrument atomic-bracket canary (#1593).

The command is a dry run by default.  ``--execute`` remains disabled unless a
submission-correlated NinjaTrader evidence seam is supplied by a future system
change; the current CrossTrade webhook API returns no NT order IDs or timestamps.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from src.live.stale_tick_detector import canonical_nt_contract


TEST_ACCOUNT = "SimRalph-Test"
SYMBOL_SEQUENCE = ("ES", "MNQ", "GC", "MCL", "ZN", "PL")
ACCEPTANCE_TO_FILL_SECONDS = 2.0
CANARY_TIMEOUT_SECONDS = 10 * 60
DEFAULT_TP_TICKS = 10
DEFAULT_SL_TICKS = 10
# CrossTrade can report an error/unknown outcome before a delayed webhook reaches
# NinjaTrader. Five seconds is deliberately longer than the two-second fill SLO,
# while remaining bounded inside the ten-minute canary deadline.
UNSETTLED_SUBMIT_QUIESCENCE_SECONDS = 5.0
UNSETTLED_RECONCILIATION_POLL_FLOOR_SECONDS = 0.05
# Bound a caller-controlled poll interval so unsettled submission reconciliation
# cannot be blind for an arbitrary duration between strict broker snapshots.
UNSETTLED_RECONCILIATION_POLL_CEILING_SECONDS = 0.25
# Every broker await after dispatch is independently bounded. Cleanup uses its
# own bounded attempt even after the normal canary deadline has elapsed.
PLACE_BRACKET_TIMEOUT_SECONDS = 5.0
BROKER_SNAPSHOT_TIMEOUT_SECONDS = 5.0
SCOPED_FLATTEN_TIMEOUT_SECONDS = 5.0
NT_EVIDENCE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class CopierFollower:
    account: str
    on: bool


@dataclass(frozen=True)
class CopierRoute:
    master: str
    followers: tuple[CopierFollower, ...]


@dataclass(frozen=True)
class NtOrderEvidence:
    """Read-only NT evidence correlated to the submitted bracket entry ID."""

    submission_id: str
    entry_order_id: str
    acceptance_at: datetime
    fill_at: datetime
    fill_execution_id: str
    instrument: str


@dataclass
class LegReport:
    symbol: str
    instrument_id: str
    resolved_contract: str
    dispatched_at: str | None = None
    accepted_at: str | None = None
    fill_observed_at: str | None = None
    cleanup_started_at: str | None = None
    cleanup_finished_at: str | None = None
    settlement_reconciled_at: str | None = None
    acceptance_to_fill_ms: float | None = None
    entry_order_id: Any = None
    tp_order_id: Any = None
    sl_order_id: Any = None
    fill_execution_id: str | None = None
    protective_order_ids: list[Any] = field(default_factory=list)
    exit_mode: str = "not_started"
    final_state: str = "not_started"
    copier_isolated_before_dispatch: bool = False
    follower_unchanged_after_entry: bool | None = None
    follower_unchanged_after_cleanup: bool | None = None
    failure: str | None = None


@dataclass
class CanaryReport:
    account: str
    dry_run: bool
    legs: list[LegReport] = field(default_factory=list)
    failure: str | None = None


class CanaryFailure(RuntimeError):
    def __init__(self, leg: LegReport, reports: Sequence[LegReport] = ()) -> None:
        super().__init__(leg.failure or f"{leg.symbol} bracket canary failed")
        self.leg = leg
        self.reports = list(reports)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat()


def _as_utc(value: object, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise RuntimeError(f"cannot prove NT acceptance-to-fill: malformed {field}")
    if value.tzinfo is None:
        raise RuntimeError(f"cannot prove NT acceptance-to-fill: naive {field}")
    return value.astimezone(timezone.utc)


def _symbol_from_contract(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("broker returned a blank instrument")
    return value.strip().split(None, 1)[0].upper()


def _normalize_account(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("cannot prove copier isolation: blank account")
    return value.replace("-", "").strip().upper()


def _is_test_account(value: object) -> bool:
    return _normalize_account(value) == _normalize_account(TEST_ACCOUNT)


def _resolve_contract(symbol: str) -> str:
    """Use the executor's production roll resolver, never a local copy."""
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    from src.crosstrade.trading import _instrument_for_nt

    resolved = _instrument_for_nt(f"{symbol}.v.0")
    if _symbol_from_contract(resolved) != symbol:
        raise RuntimeError(f"production resolver returned {resolved!r}, not {symbol}")
    return resolved


def _build_trader() -> object:
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    return CrossTradeTrader(CrossTradeClient())


def _read_copier_routes(nt_host: str) -> list[CopierRoute]:
    """Read the documented workspace/tab/copier hierarchy without guessing routes."""
    command = [
        "ssh", nt_host,
        "Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'",
    ]
    try:
        response = subprocess.run(command, check=True, text=True, capture_output=True, timeout=60)
        root = ET.fromstring(response.stdout)
    except (OSError, subprocess.SubprocessError, ET.ParseError) as exc:
        raise RuntimeError(f"cannot prove copier isolation: {exc}") from exc
    if root.tag != "Workspace":
        raise RuntimeError("cannot prove copier isolation: unknown copier workspace root")

    tabs: list[ET.Element] = []
    for workspace_child in root:
        if workspace_child.tag == "ApexCopierRootNode":
            # The installed workspace has historically serialized this direct form.
            tabs.append(workspace_child)
            continue
        # The reconciler's documented fixture uses Workspace -> Tab-* -> copier.
        # One direct copier node is the only unambiguous relationship we accept.
        if not workspace_child.tag.startswith("Tab-"):
            raise RuntimeError("cannot prove copier isolation: unknown workspace hierarchy")
        children = list(workspace_child)
        if len(children) != 1 or children[0].tag != "ApexCopierRootNode":
            raise RuntimeError("cannot prove copier isolation: ambiguous workspace tab hierarchy")
        tabs.append(children[0])
    if not tabs:
        raise RuntimeError("cannot prove copier isolation: no authoritative copier tabs")

    routes: list[CopierRoute] = []
    for tab in tabs:
        children = list(tab)
        controls_nodes = [child for child in children if child.tag == "Controls"]
        account_nodes = [child for child in children if child.tag.startswith("Account")]
        if (len(controls_nodes) != 1 or not account_nodes
                or len(children) != len(controls_nodes) + len(account_nodes)
                or any(not child.tag.removeprefix("Account").isdigit() for child in account_nodes)):
            raise RuntimeError("cannot prove copier isolation: unknown copy-tab structure")
        controls = controls_nodes[0]
        control_children = list(controls)
        if (len(control_children) != 2
                or {child.tag for child in control_children} != {"account", "instrument"}):
            raise RuntimeError("cannot prove copier isolation: malformed copier controls")
        master = controls.findtext("account")
        instrument = controls.findtext("instrument")
        if (not isinstance(master, str) or not master.strip()
                or not isinstance(instrument, str) or not instrument.strip()):
            raise RuntimeError("cannot prove copier isolation: malformed copier controls")
        followers: list[CopierFollower] = []
        for node in account_nodes:
            follower_children = list(node)
            if (len(follower_children) != 2
                    or {child.tag for child in follower_children} != {"account", "onoff"}):
                raise RuntimeError("cannot prove copier isolation: malformed copier follower")
            account = node.findtext("account")
            onoff = node.findtext("onoff")
            if (not isinstance(account, str) or not account.strip()
                    or not isinstance(onoff, str) or onoff.strip().lower() not in {"true", "false"}):
                raise RuntimeError("cannot prove copier isolation: malformed copier follower")
            followers.append(CopierFollower(account.strip(), onoff.strip().lower() == "true"))
        routes.append(CopierRoute(master.strip(), tuple(followers)))
    return routes


def _assert_copier_isolated(routes: Iterable[object]) -> None:
    """Require known routes and reject every relationship involving SimRalph-Test."""
    values = list(routes)
    if not values:
        raise RuntimeError("cannot prove copier isolation: no authoritative copier routes")
    target = _normalize_account(TEST_ACCOUNT)
    for route in values:
        if _normalize_account(getattr(route, "master", None)) == target:
            raise RuntimeError("copier isolation failed: SimRalph-Test is a copier master")
        followers = getattr(route, "followers", None)
        if not isinstance(followers, (list, tuple)) or not followers:
            raise RuntimeError("cannot prove copier isolation: malformed copier followers")
        for follower in followers:
            if _normalize_account(getattr(follower, "account", None)) == target:
                raise RuntimeError("copier isolation failed: SimRalph-Test is a copier follower")


def _position_values(position: object) -> tuple[str, str, int, float]:
    account = getattr(position, "account_name", getattr(position, "account", None))
    instrument = getattr(position, "instrument", None)
    quantity = getattr(position, "net_pos", getattr(position, "quantity", None))
    average = getattr(position, "avg_price", getattr(position, "average_price", 0.0))
    if not isinstance(account, str) or not account.strip():
        raise RuntimeError("broker returned malformed position account")
    if not isinstance(instrument, str) or not instrument.strip():
        raise RuntimeError("broker returned malformed position instrument")
    if not isinstance(quantity, int) or isinstance(quantity, bool):
        raise RuntimeError("broker returned malformed position quantity")
    if not isinstance(average, (int, float)) or isinstance(average, bool):
        raise RuntimeError("broker returned malformed position price")
    return account, instrument, quantity, float(average)


def _order_values(order: object) -> tuple[str, str, str]:
    if not isinstance(order, dict):
        raise RuntimeError("broker returned malformed order")
    account = order.get("account")
    instrument = order.get("instrument")
    if not isinstance(account, str) or not account.strip():
        raise RuntimeError("broker returned malformed order account")
    if not isinstance(instrument, str) or not instrument.strip():
        raise RuntimeError("broker returned malformed order instrument")
    return account, instrument, json.dumps(order, sort_keys=True, default=str)


Snapshot = tuple[tuple[tuple[str, str, int, float], ...], tuple[tuple[str, str, str], ...]]


def _discard_late_broker_result(task: asyncio.Future[Any]) -> None:
    """Consume a cancelled timed-out task's terminal exception without waiting."""
    try:
        task.exception()
    except BaseException:
        pass


async def _await_broker_operation(
    operation: str,
    awaitable: Any,
    deadline: float,
    timeout_seconds: float,
    *,
    safety_cleanup: bool = False,
    pending_operations: list[asyncio.Future[Any]] | None = None,
) -> Any:
    """Bound one broker await without letting cancellation-resistant tasks stall us."""
    loop = asyncio.get_running_loop()
    remaining = deadline - loop.time()
    if remaining <= 0 and not safety_cleanup:
        raise RuntimeError(f"canary deadline exhausted before {operation}")
    timeout = timeout_seconds if remaining <= 0 else min(timeout_seconds, remaining)
    if timeout <= 0:
        raise RuntimeError(f"invalid timeout for {operation}")
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except BaseException:
        task.cancel()
        task.add_done_callback(_discard_late_broker_result)
        if not task.done() and pending_operations is not None:
            pending_operations.append(task)
        raise
    if not done:
        task.cancel()
        task.add_done_callback(_discard_late_broker_result)
        if not task.done() and pending_operations is not None:
            pending_operations.append(task)
        raise RuntimeError(f"broker {operation} timed out after {timeout:g} seconds")
    return task.result()


async def _strict_snapshot(
    trader: object,
    deadline: float | None = None,
    *,
    safety_cleanup: bool = False,
    pending_operations: list[asyncio.Future[Any]] | None = None,
) -> Snapshot:
    """Read positions and orders strictly; malformed or timed-out state never means flat."""
    if deadline is None:
        positions = await trader.get_positions(account_name=None, raise_on_degraded=True)
        orders = await trader.get_orders(account_name=None, raise_on_degraded=True)
    else:
        positions = await _await_broker_operation(
            "get_positions", trader.get_positions(account_name=None, raise_on_degraded=True), deadline,
            BROKER_SNAPSHOT_TIMEOUT_SECONDS, safety_cleanup=safety_cleanup, pending_operations=pending_operations,
        )
        orders = await _await_broker_operation(
            "get_orders", trader.get_orders(account_name=None, raise_on_degraded=True), deadline,
            BROKER_SNAPSHOT_TIMEOUT_SECONDS, safety_cleanup=safety_cleanup, pending_operations=pending_operations,
        )
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise RuntimeError("broker returned malformed position or order collection")
    return (
        tuple(sorted(_position_values(position) for position in positions)),
        tuple(sorted(_order_values(order) for order in orders)),
    )


def _follower_state(snapshot: Snapshot) -> Snapshot:
    positions, orders = snapshot
    return (
        tuple(value for value in positions if not _is_test_account(value[0])),
        tuple(value for value in orders if not _is_test_account(value[0])),
    )


def _sim_account_is_clear(snapshot: Snapshot) -> bool:
    positions, orders = snapshot
    return not any(_is_test_account(account) and quantity != 0 for account, _, quantity, _ in positions) and not any(
        _is_test_account(account) for account, _, _ in orders
    )


def _assert_sim_account_clear(snapshot: Snapshot, context: str) -> None:
    if not _sim_account_is_clear(snapshot):
        raise RuntimeError(f"{TEST_ACCOUNT} is not flat and order-free {context}")


def _canonical_contract(value: object, context: str) -> str:
    if not isinstance(value, str):
        raise RuntimeError(f"cannot prove {context}: malformed NT contract")
    canonical = canonical_nt_contract(value)
    if not canonical:
        raise RuntimeError(f"cannot prove {context}: malformed NT contract {value!r}")
    return canonical


def _target_position_open(snapshot: Snapshot, resolved_contract: str) -> bool:
    expected = _canonical_contract(resolved_contract, "target position contract")
    open_position = False
    for account, instrument, quantity, _ in snapshot[0]:
        if not _is_test_account(account):
            continue
        if _canonical_contract(instrument, "target position contract") != expected:
            raise RuntimeError("target position contract does not exactly match the resolved contract")
        open_position = open_position or quantity != 0
    return open_position


def _target_orders(snapshot: Snapshot, resolved_contract: str) -> list[dict[str, Any]]:
    expected = _canonical_contract(resolved_contract, "target order contract")
    found: list[dict[str, Any]] = []
    for account, instrument, encoded in snapshot[1]:
        if not _is_test_account(account):
            continue
        if _canonical_contract(instrument, "target order contract") != expected:
            raise RuntimeError("target order contract does not exactly match the resolved contract")
        value = json.loads(encoded)
        if not isinstance(value, dict):
            raise RuntimeError("broker returned malformed target order")
        found.append(value)
    return found


def _order_id(value: object, context: str) -> str:
    if value is None or isinstance(value, bool) or not str(value).strip():
        raise RuntimeError(f"cannot prove atomic bracket: missing {context}")
    return str(value).strip()


def _protective_kind(order: dict[str, Any]) -> str:
    value = order.get("orderType", order.get("type", order.get("name")))
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("broker returned protective order without type")
    kind = value.strip().lower()
    if "stop" in kind:
        return "stop"
    if any(marker in kind for marker in ("limit", "profit", "target")):
        return "limit"
    raise RuntimeError("broker returned protective order with unsupported type")


def _protective_order_ids(
    orders: Sequence[dict[str, Any]], tp_order_id: object, sl_order_id: object,
) -> list[Any]:
    """Require exactly the submitted TP-limit and SL-stop children, by ID and type."""
    expected_tp = _order_id(tp_order_id, "CrossTrade TP order ID")
    expected_sl = _order_id(sl_order_id, "CrossTrade SL order ID")
    if expected_tp == expected_sl:
        raise RuntimeError("cannot prove atomic bracket: TP and SL IDs are not distinct")
    if len(orders) != 2:
        raise RuntimeError("atomic bracket has unrelated or missing protective children")

    observed: dict[str, tuple[str, Any]] = {}
    for order in orders:
        identifier = order.get("orderId", order.get("id", order.get("order_id")))
        key = _order_id(identifier, "protective child order ID")
        if key in observed:
            raise RuntimeError("atomic bracket has duplicate protective child IDs")
        observed[key] = (_protective_kind(order), identifier)

    if set(observed) != {expected_tp, expected_sl}:
        raise RuntimeError("atomic bracket has unrelated protective child IDs")
    if observed[expected_tp][0] != "limit" or observed[expected_sl][0] != "stop":
        raise RuntimeError("atomic bracket TP/SL child IDs are swapped or incorrectly typed")
    return [observed[expected_tp][1], observed[expected_sl][1]]


async def _nt_evidence(
    reader: Callable[[object, str, str], object],
    result: object,
    symbol: str,
    resolved_contract: str,
    deadline: float,
    pending_operations: list[asyncio.Future[Any]] | None = None,
) -> NtOrderEvidence:
    if not inspect.iscoroutinefunction(reader):
        raise RuntimeError("cannot prove NT acceptance-to-fill: evidence reader must be async")
    value = await _await_broker_operation(
        "NT evidence", reader(result, symbol, resolved_contract), deadline, NT_EVIDENCE_TIMEOUT_SECONDS,
        pending_operations=pending_operations,
    )
    if not isinstance(value, NtOrderEvidence):
        raise RuntimeError("cannot prove NT acceptance-to-fill: no submission-correlated NT evidence")
    return value


def _record_nt_evidence(
    report: LegReport, result: object, evidence: NtOrderEvidence, resolved_contract: str,
) -> None:
    submitted_id = getattr(result, "entry_order_id", None)
    if submitted_id in (None, 0, "0", ""):
        raise RuntimeError("cannot prove NT acceptance-to-fill: CrossTrade returned no NT entry order ID")
    expected = str(submitted_id)
    if evidence.submission_id != expected or evidence.entry_order_id != expected:
        raise RuntimeError("cannot prove NT acceptance-to-fill: NT evidence is not submission-correlated")
    if (_canonical_contract(evidence.instrument, "NT evidence contract")
            != _canonical_contract(resolved_contract, "resolved contract")):
        raise RuntimeError("cannot prove NT acceptance-to-fill: NT evidence contract does not exactly match resolved contract")
    accepted = _as_utc(evidence.acceptance_at, "NT acceptance timestamp")
    filled = _as_utc(evidence.fill_at, "NT fill timestamp")
    if not isinstance(evidence.fill_execution_id, str) or not evidence.fill_execution_id:
        raise RuntimeError("cannot prove NT acceptance-to-fill: missing NT fill execution ID")
    latency_ms = (filled - accepted).total_seconds() * 1000
    if latency_ms < 0 or latency_ms > ACCEPTANCE_TO_FILL_SECONDS * 1000:
        raise RuntimeError(f"NT acceptance-to-fill exceeded {ACCEPTANCE_TO_FILL_SECONDS:g} seconds")
    report.accepted_at = accepted.isoformat()
    report.fill_observed_at = filled.isoformat()
    report.acceptance_to_fill_ms = round(latency_ms, 3)
    report.fill_execution_id = evidence.fill_execution_id


async def _wait_for_natural_exit(
    trader: object,
    resolved_contract: str,
    deadline: float,
    poll_seconds: float,
    pending_operations: list[asyncio.Future[Any]] | None = None,
) -> Snapshot | None:
    loop = asyncio.get_running_loop()
    while True:
        snapshot = await _strict_snapshot(trader, deadline, pending_operations=pending_operations)
        position_open = _target_position_open(snapshot, resolved_contract)
        orders = _target_orders(snapshot, resolved_contract)
        if not position_open and not orders:
            return snapshot
        if loop.time() >= deadline:
            return None
        await asyncio.sleep(min(max(poll_seconds, 0), max(deadline - loop.time(), 0)))


async def _scoped_cleanup_until_clear(
    trader: object,
    symbol: str,
    instrument_id: str,
    resolved_contract: str,
    deadline: float,
    poll_seconds: float,
    report: LegReport,
    *,
    require_settlement_reconciliation: bool = False,
    pending_operations: Sequence[asyncio.Future[Any]] = (),
) -> Snapshot:
    report.cleanup_started_at = _iso_now()
    report.exit_mode = "timeout_scoped_flatten_position"
    loop = asyncio.get_running_loop()
    if require_settlement_reconciliation:
        if UNSETTLED_SUBMIT_QUIESCENCE_SECONDS <= 0:
            raise RuntimeError("unsettled CrossTrade quiescence window must be positive")
        if (UNSETTLED_RECONCILIATION_POLL_FLOOR_SECONDS <= 0
                or UNSETTLED_RECONCILIATION_POLL_CEILING_SECONDS < UNSETTLED_RECONCILIATION_POLL_FLOOR_SECONDS):
            raise RuntimeError("unsettled CrossTrade reconciliation cadence is invalid")

    # Flatten is attempted before a reconciliation read so a hung broker query
    # cannot prevent the only scoped post-dispatch safety action.
    await _await_broker_operation(
        "flatten_position", trader.flatten_position(TEST_ACCOUNT, instrument_id), deadline,
        SCOPED_FLATTEN_TIMEOUT_SECONDS, safety_cleanup=True, pending_operations=pending_operations,
    )
    if require_settlement_reconciliation:
        settlement = await _strict_snapshot(trader, deadline, safety_cleanup=True, pending_operations=pending_operations)
        settlement_position_open = _target_position_open(settlement, resolved_contract)
        settlement_orders = _target_orders(settlement, resolved_contract)
        if settlement_position_open or settlement_orders:
            await _await_broker_operation(
                "flatten_position", trader.flatten_position(TEST_ACCOUNT, instrument_id), deadline,
                SCOPED_FLATTEN_TIMEOUT_SECONDS, safety_cleanup=True, pending_operations=pending_operations,
            )
        report.settlement_reconciled_at = _iso_now()

    clear_since: float | None = None
    while True:
        snapshot = await _strict_snapshot(trader, deadline, safety_cleanup=True, pending_operations=pending_operations)
        position_open = _target_position_open(snapshot, resolved_contract)
        orders = _target_orders(snapshot, resolved_contract)
        target_open = position_open or bool(orders)
        if not target_open and _sim_account_is_clear(snapshot):
            # A cancellation-resistant timed-out operation can still submit after
            # we observe flat. It must terminally finish before quiescence starts.
            if any(not task.done() for task in pending_operations):
                clear_since = None
            elif not require_settlement_reconciliation:
                report.cleanup_finished_at = _iso_now()
                report.final_state = "flat"
                return snapshot
            else:
                if clear_since is None:
                    clear_since = loop.time()
                if loop.time() - clear_since >= UNSETTLED_SUBMIT_QUIESCENCE_SECONDS:
                    report.cleanup_finished_at = _iso_now()
                    report.final_state = "flat"
                    return snapshot
        elif target_open:
            # A delayed acceptance after the initial scoped flatten needs an
            # immediate new scoped flatten, including on the first poll.
            if require_settlement_reconciliation:
                await _await_broker_operation(
                    "flatten_position", trader.flatten_position(TEST_ACCOUNT, instrument_id), deadline,
                    SCOPED_FLATTEN_TIMEOUT_SECONDS, safety_cleanup=True, pending_operations=pending_operations,
                )
            clear_since = None
        else:
            report.cleanup_finished_at = _iso_now()
            report.final_state = "unverified"
            raise RuntimeError(
                f"{TEST_ACCOUNT} is not flat after scoped cleanup; entry_order_id={report.entry_order_id!r} "
                f"tp_order_id={report.tp_order_id!r} sl_order_id={report.sl_order_id!r}"
            )
        if loop.time() >= deadline:
            report.cleanup_finished_at = _iso_now()
            report.final_state = "unverified"
            raise RuntimeError(
                f"scoped cleanup timed out for {symbol}; entry_order_id={report.entry_order_id!r} "
                f"tp_order_id={report.tp_order_id!r} sl_order_id={report.sl_order_id!r}"
            )
        remaining = max(deadline - loop.time(), 0)
        interval = (
            min(
                max(poll_seconds, UNSETTLED_RECONCILIATION_POLL_FLOOR_SECONDS),
                UNSETTLED_RECONCILIATION_POLL_CEILING_SECONDS,
            )
            if require_settlement_reconciliation else max(poll_seconds, 0)
        )
        await asyncio.sleep(min(interval, remaining))


async def _execute_leg(
    trader: object,
    symbol: str,
    resolved_contract: str,
    copier_tabs_reader: Callable[[], Sequence[object]],
    nt_evidence_reader: Callable[[object, str, str], object],
    deadline: float,
    poll_seconds: float,
) -> LegReport:
    instrument_id = f"{symbol}.v.0"
    report = LegReport(symbol=symbol, instrument_id=instrument_id, resolved_contract=resolved_contract)
    baseline_followers: Snapshot | None = None
    dispatched = False
    unsettled_submit_outcome = False
    failure: BaseException | None = None
    interruption: BaseException | None = None
    pending_operations: list[asyncio.Future[Any]] = []
    try:
        baseline = await _strict_snapshot(trader)
        _assert_sim_account_clear(baseline, "before bracket canary")
        baseline_followers = _follower_state(baseline)
        _assert_copier_isolated(copier_tabs_reader())
        report.copier_isolated_before_dispatch = True

        report.dispatched_at = _iso_now()
        dispatched = True
        # A transport timeout can happen after CrossTrade accepted the webhook.
        # Treat every dispatched call as unsettled until a known-good response.
        unsettled_submit_outcome = True
        result = await _await_broker_operation(
            "place_bracket",
            trader.place_bracket(
                account_name=TEST_ACCOUNT, instrument_id=instrument_id, action="Buy", quantity=1,
                tp_ticks=DEFAULT_TP_TICKS, sl_ticks=DEFAULT_SL_TICKS,
            ),
            deadline,
            PLACE_BRACKET_TIMEOUT_SECONDS,
            pending_operations=pending_operations,
        )
        report.entry_order_id = getattr(result, "entry_order_id", None)
        report.tp_order_id = getattr(result, "tp_order_id", None)
        report.sl_order_id = getattr(result, "sl_order_id", None)
        status, error = getattr(result, "status", None), getattr(result, "error", None)
        if error or status not in {"Sent", "Working", "Filled"}:
            raise RuntimeError(f"bracket rejected or unknown: status={status!r} error={error!r}")

        evidence = await _nt_evidence(
            nt_evidence_reader, result, symbol, resolved_contract, deadline, pending_operations,
        )
        _record_nt_evidence(report, result, evidence, resolved_contract)
        filled = await _strict_snapshot(trader, deadline, pending_operations=pending_operations)
        position_open = _target_position_open(filled, resolved_contract)
        orders = _target_orders(filled, resolved_contract)
        if not position_open:
            raise RuntimeError("cannot prove NT acceptance-to-fill: strict broker state lacks the correlated position")
        report.protective_order_ids = _protective_order_ids(
            orders, report.tp_order_id, report.sl_order_id,
        )
        if baseline_followers != _follower_state(filled):
            report.follower_unchanged_after_entry = False
            raise RuntimeError("copier isolation failed: follower changed after bracket entry")
        report.follower_unchanged_after_entry = True

        natural = await _wait_for_natural_exit(
            trader, resolved_contract, deadline, poll_seconds, pending_operations,
        )
        if natural is not None:
            _assert_sim_account_clear(natural, "after natural target exit")
            report.exit_mode = "natural_tp_sl_exit"
            report.final_state = "flat"
            report.cleanup_finished_at = _iso_now()
            if baseline_followers != _follower_state(natural):
                report.follower_unchanged_after_cleanup = False
                raise RuntimeError("copier isolation failed: follower changed after natural exit")
            report.follower_unchanged_after_cleanup = True
            return report
    except BaseException as exc:
        # Any interruption/error after dispatch leaves the webhook potentially
        # settled. Reconcile first, then propagate cancellation/interrupt intact.
        if dispatched:
            unsettled_submit_outcome = True
        if not isinstance(exc, Exception):
            interruption = exc
        else:
            failure = exc

    if dispatched:
        try:
            cleaned = await _scoped_cleanup_until_clear(
                trader,
                symbol,
                instrument_id,
                resolved_contract,
                deadline,
                poll_seconds,
                report,
                require_settlement_reconciliation=unsettled_submit_outcome,
                pending_operations=pending_operations,
            )
            if baseline_followers is None or baseline_followers != _follower_state(cleaned):
                report.follower_unchanged_after_cleanup = False
                raise RuntimeError("copier isolation failed: follower changed after scoped cleanup")
            report.follower_unchanged_after_cleanup = True
        except BaseException as cleanup_error:
            if not isinstance(cleanup_error, Exception):
                interruption = interruption or cleanup_error
            elif interruption is None:
                failure = cleanup_error if failure is None else RuntimeError(f"{failure}; cleanup failed: {cleanup_error}")
    if interruption is not None:
        report.failure = f"interrupted after dispatch: {interruption}"
        raise interruption
    if failure is not None:
        report.failure = str(failure)
        raise CanaryFailure(report)
    return report


async def _deadline_after(seconds: float) -> float:
    return asyncio.get_running_loop().time() + seconds


async def _execute_sequence(
    trader: object, resolved: dict[str, str], copier_tabs_reader: Callable[[], Sequence[object]],
    nt_evidence_reader: Callable[[object, str, str], object], poll_seconds: float,
) -> list[LegReport]:
    deadline = asyncio.get_running_loop().time() + CANARY_TIMEOUT_SECONDS
    reports: list[LegReport] = []
    for symbol in SYMBOL_SEQUENCE:
        try:
            reports.append(await _execute_leg(
                trader, symbol, resolved[symbol], copier_tabs_reader, nt_evidence_reader, deadline, poll_seconds,
            ))
        except CanaryFailure as failure:
            reports.append(failure.leg)
            failure.reports = reports
            raise
    return reports


def run(
    *, account: str = TEST_ACCOUNT, execute: bool = False, trader: object | None = None,
    copier_tabs_reader: Callable[[], Sequence[object]] | None = None,
    _nt_evidence_reader: Callable[[object, str, str], object] | None = None,
    poll_seconds: float = 0.1, nt_host: str = "nt-windows",
) -> tuple[int, CanaryReport]:
    """Resolve all six contracts; execute only when an NT evidence seam exists."""
    if not _is_test_account(account):
        raise ValueError(f"only {TEST_ACCOUNT} is permitted for this canary")
    resolved = {symbol: _resolve_contract(symbol) for symbol in SYMBOL_SEQUENCE}
    report = CanaryReport(account=account, dry_run=not execute)
    if not execute:
        report.legs = [LegReport(
            symbol=symbol, instrument_id=f"{symbol}.v.0", resolved_contract=resolved[symbol],
            exit_mode="dry_run", final_state="not_executed",
        ) for symbol in SYMBOL_SEQUENCE]
        return 0, report
    if _nt_evidence_reader is None:
        report.failure = (
            "cannot prove NT acceptance-to-fill: CrossTrade exposes only webhook-return state and no "
            "submission-correlated strict NT order/execution evidence seam"
        )
        return 1, report

    broker = trader or _build_trader()
    route_reader = copier_tabs_reader or (lambda: _read_copier_routes(nt_host))
    try:
        report.legs = asyncio.run(_execute_sequence(
            broker, resolved, route_reader, _nt_evidence_reader, poll_seconds,
        ))
    except CanaryFailure as failure:
        report.legs = failure.reports or [failure.leg]
        report.failure = str(failure)
        return 1, report
    except Exception as exc:
        report.failure = str(exc)
        return 1, report
    finally:
        client = getattr(broker, "client", None)
        close = getattr(client, "close", None)
        if close is not None:
            try:
                asyncio.run(close())
            except Exception:
                pass
    return 0, report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the isolated #1593 six-bracket canary.")
    parser.add_argument("--execute", action="store_true", help="explicitly request execution")
    parser.add_argument("--account", default=TEST_ACCOUNT)
    parser.add_argument("--nt-host", default="nt-windows")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        code, report = run(account=args.account, execute=args.execute, nt_host=args.nt_host)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 2
    payload = asdict(report)
    print(json.dumps(payload, sort_keys=True, default=str) if args.json else (
        f"SUMMARY: account={report.account} dry_run={report.dry_run} legs={len(report.legs)} "
        f"failure={report.failure or 'none'}"
    ))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
