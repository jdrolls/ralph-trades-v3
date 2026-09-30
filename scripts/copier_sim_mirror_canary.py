#!/usr/bin/env python3
"""Read-only native evidence verifier for the reserved #1617 sim round trip.

The legacy ``prove_sim_mirror`` API is retained for source compatibility, but
its result is not native evidence and must never be used to claim a canary pass.
The native verifier accepts only a signed, fixed-route run ledger and strict
CrossTrade snapshots. It never places, changes, or cancels an order.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from dataclasses import asdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence
from uuid import UUID
from urllib.parse import quote

MASTER = "SimRalph-Test"
FOLLOWER = "SimRalph-147"
INSTRUMENT = "ES 12-26"
ROUTE_ID = "test-only:1617:SimRalph-test:ES:SimRalph-147"
MAX_RUN_SECONDS = 600
MAX_READ_SECONDS = 30
MAX_MIRROR_LATENCY_MS = 15_000
MAX_LIFECYCLE_EVENTS = 2_000
PASS = "PASS"
FAIL_NO_MIRROR = "FAIL_NO_MIRROR"
FAIL_PARITY = "FAIL_MIRROR_PARITY"
NEEDS_ATTRIBUTION_REVIEW = "NEEDS_ATTRIBUTION_REVIEW"

_SIM = re.compile(r"^Sim", re.IGNORECASE)
_UTC = timezone.utc


@dataclass(frozen=True)
class SimFill:
    """Legacy fill value retained for source compatibility only."""

    account: str
    instrument: str
    side: str
    quantity: int
    epoch_ms: int


def _require_sim(account: str, label: str) -> str:
    if not isinstance(account, str) or not account.strip() or not _SIM.match(account.strip()):
        raise ValueError(f"{label} must be a simulation account")
    return account.strip()


def prove_sim_mirror(
    *, leader_account: str, follower_account: str, instrument: str,
    leader_fills: Sequence[SimFill], follower_fills: Sequence[SimFill],
) -> str:
    """Legacy heuristic retained for compatibility; never establishes native PASS."""
    leader_account = _require_sim(leader_account, "leader")
    follower_account = _require_sim(follower_account, "follower")
    if leader_account.casefold() == follower_account.casefold():
        raise ValueError("leader and follower must be distinct simulation accounts")
    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError("instrument is required")
    expected = [f for f in leader_fills if f.account == leader_account and f.instrument == instrument]
    observed = [f for f in follower_fills if f.account == follower_account and f.instrument == instrument]
    if not expected:
        raise ValueError("leader fills do not include the canary instrument")
    if not observed:
        return FAIL_NO_MIRROR
    if len(observed) != len(expected):
        return FAIL_PARITY
    for leader, follower in zip(expected, observed, strict=True):
        if (leader.side, leader.quantity) != (follower.side, follower.quantity):
            return FAIL_PARITY
        if follower.epoch_ms < leader.epoch_ms:
            return FAIL_PARITY
    return PASS


class CanaryEvidenceError(ValueError):
    """Static fail-closed error; never includes broker payloads or credentials."""


def _fail() -> None:
    raise CanaryEvidenceError("reserved simulation canary evidence rejected") from None


def _aware(value: object) -> datetime | None:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(_UTC)


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        _fail()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _fail()
    result = _aware(parsed)
    if result is None:
        _fail()
    return result


def _safe_native_id(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        _fail()
    rendered = str(value).strip()
    if not rendered or len(rendered) > 128 or any(ord(c) < 33 or ord(c) > 126 for c in rendered):
        _fail()
    return rendered


def _safe_native_string(value: object) -> str:
    if type(value) is not str:
        _fail()
    return _safe_native_id(value)


def _canonical_json(value: object) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        _fail()


def _verify_signature(value: Mapping[str, Any], keys: Mapping[str, bytes]) -> bool:
    key_id, signature = value.get("key_id"), value.get("signature")
    if not isinstance(key_id, str) or not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature):
        return False
    secret = keys.get(key_id)
    if type(secret) is not bytes or len(secret) < 32:
        return False
    unsigned = dict(value)
    unsigned.pop("signature", None)
    expected = hmac.new(secret, _canonical_json(unsigned), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True)
class MasterOrderReceipt:
    leg: str
    correlation_id: str
    account: str
    instrument: str
    action: str
    quantity: int
    native_order_id: str
    submitted_at: datetime


@dataclass(frozen=True)
class FollowerCopyObservation:
    leg: str
    source_correlation_id: str
    source_order_id: str
    follower_order_id: str
    observed_at: datetime
    native_link_field: str | None
    native_link_value: str | None


@dataclass(frozen=True)
class CanaryRun:
    run_id: str
    started_at: datetime
    ended_at: datetime
    max_mirror_latency_ms: int
    attribution_basis: str
    master_receipts: tuple[MasterOrderReceipt, MasterOrderReceipt]
    follower_copies: tuple[FollowerCopyObservation, FollowerCopyObservation]
    exclusive_lease_id: str | None
    attended_operator_id: str | None
    baseline_snapshot_sha256: str
    final_snapshot_sha256: str
    lifecycle_evidence_sha256: str


def verify_run_ledger(
    ledger: object, *, run_keys: Mapping[str, bytes], now: datetime,
) -> CanaryRun:
    """Authenticate fixed-scope operation provenance; no fallback keys."""
    now_utc = _aware(now)
    if now_utc is None or type(ledger) is not dict:
        _fail()
    required = {
        "version", "route_id", "run_id", "master_account", "follower_account", "instrument",
        "started_at", "ended_at", "max_mirror_latency_ms", "attribution_basis",
        "master_receipts", "follower_copies", "exclusive_lease_id",
        "attended_operator_id", "baseline_snapshot_sha256", "final_snapshot_sha256",
        "lifecycle_evidence_sha256", "key_id", "signature",
    }
    if set(ledger) != required or ledger["version"] != 1 or not _verify_signature(ledger, run_keys):
        _fail()
    if (ledger["route_id"], ledger["master_account"], ledger["follower_account"], ledger["instrument"]) != (
        ROUTE_ID, MASTER, FOLLOWER, INSTRUMENT
    ):
        _fail()
    run_id = ledger["run_id"]
    try:
        if not isinstance(run_id, str) or str(UUID(run_id)) != run_id:
            _fail()
    except (ValueError, TypeError, AttributeError):
        _fail()
    started, ended = _timestamp(ledger["started_at"]), _timestamp(ledger["ended_at"])
    if ended < started or ended > now_utc or now_utc - ended > timedelta(seconds=MAX_READ_SECONDS):
        _fail()
    if ended - started > timedelta(seconds=MAX_RUN_SECONDS):
        _fail()
    latency = ledger["max_mirror_latency_ms"]
    if type(latency) is not int or not 1 <= latency <= MAX_MIRROR_LATENCY_MS:
        _fail()

    raw_receipts, raw_copies = ledger["master_receipts"], ledger["follower_copies"]
    if type(raw_receipts) is not list or len(raw_receipts) != 2 or type(raw_copies) is not list or len(raw_copies) != 2:
        _fail()
    receipts: list[MasterOrderReceipt] = []
    copies: list[FollowerCopyObservation] = []
    for item in raw_receipts:
        if type(item) is not dict or set(item) != {
            "leg", "correlation_id", "account", "instrument", "action", "quantity",
            "native_order_id", "submitted_at",
        }:
            _fail()
        if item["account"] != MASTER or item["instrument"] != INSTRUMENT:
            _fail()
        if item["leg"] not in ("entry", "exit") or item["action"] not in ("Buy", "Sell"):
            _fail()
        if type(item["quantity"]) is not int or item["quantity"] != 1:
            _fail()
        corr = _safe_native_string(item["correlation_id"])
        order_id = _safe_native_string(item["native_order_id"])
        submitted = _timestamp(item["submitted_at"])
        if not started <= submitted <= ended:
            _fail()
        receipts.append(MasterOrderReceipt(item["leg"], corr, MASTER, INSTRUMENT,
                                           item["action"], 1, order_id, submitted))
    receipts.sort(key=lambda item: item.leg)
    if ([item.leg for item in receipts] != ["entry", "exit"]
            or receipts[0].action == receipts[1].action
            or receipts[1].submitted_at <= receipts[0].submitted_at
            or len({item.correlation_id for item in receipts}) != 2
            or len({item.native_order_id for item in receipts}) != 2):
        _fail()
    by_corr = {item.correlation_id: item for item in receipts}
    for item in raw_copies:
        if type(item) is not dict or set(item) != {
            "leg", "source_correlation_id", "source_order_id", "follower_order_id", "observed_at",
            "native_link_field", "native_link_value",
        }:
            _fail()
        if item["leg"] not in ("entry", "exit"):
            _fail()
        corr = _safe_native_string(item["source_correlation_id"])
        source_order = _safe_native_string(item["source_order_id"])
        follower_order = _safe_native_string(item["follower_order_id"])
        link_field = item["native_link_field"]
        link_value = item["native_link_value"]
        source = by_corr.get(corr)
        observed = _timestamp(item["observed_at"])
        if (source is None or source.leg != item["leg"] or source.native_order_id != source_order
                or not started <= observed <= ended):
            _fail()
        if (link_field is None) != (link_value is None):
            _fail()
        if link_field is not None:
            if link_field not in ("originalOrderId", "correlationId"):
                _fail()
            link_value = _safe_native_string(link_value)
        copies.append(FollowerCopyObservation(item["leg"], corr, source_order,
                                              follower_order, observed, link_field, link_value))
    copies.sort(key=lambda item: item.leg)
    if ([item.leg for item in copies] != ["entry", "exit"]
            or copies[1].observed_at <= copies[0].observed_at
            or len({item.follower_order_id for item in copies}) != 2):
        _fail()
    basis = ledger["attribution_basis"]
    if basis not in ("native_order_link", "exclusive_attended_route"):
        _fail()
    if basis == "native_order_link" and any(item.native_link_field is None for item in copies):
        _fail()
    if basis == "native_order_link":
        for item in copies:
            source = by_corr[item.source_correlation_id]
            expected_link = (source.native_order_id if item.native_link_field == "originalOrderId"
                             else source.correlation_id)
            if item.native_link_value != expected_link:
                _fail()
    if basis == "exclusive_attended_route" and any(item.native_link_field is not None for item in copies):
        _fail()
    lease_id, operator_id = ledger["exclusive_lease_id"], ledger["attended_operator_id"]
    if basis == "exclusive_attended_route":
        if not isinstance(lease_id, str) or not lease_id.strip() or not isinstance(operator_id, str) or not operator_id.strip():
            _fail()
    elif lease_id is not None or operator_id is not None:
        _fail()
    if any(copy.observed_at < receipt.submitted_at
           for receipt, copy in zip(receipts, copies, strict=True)):
        _fail()
    digests = tuple(ledger[key] for key in (
        "baseline_snapshot_sha256", "final_snapshot_sha256", "lifecycle_evidence_sha256"))
    if any(type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value) for value in digests):
        _fail()
    # This canary intentionally supports one fixed long round trip. Direction is
    # later corroborated independently by native GET Order orderAction reads.
    if [item.action for item in receipts] != ["Buy", "Sell"]:
        _fail()
    return CanaryRun(run_id, started, ended, latency, basis, tuple(receipts), tuple(copies),
                     lease_id, operator_id, *digests)


@dataclass(frozen=True)
class NativeExecution:
    account: str
    execution_id: str
    order_id: str
    instrument: str
    epoch_ms: int
    market_position: str
    quantity: int
    price: float
    is_entry: bool
    is_exit: bool


@dataclass(frozen=True)
class NativeOrder:
    account: str
    order_id: str


@dataclass(frozen=True)
class NativePosition:
    account: str
    instrument: str
    side: str
    quantity: int


@dataclass(frozen=True)
class ReadInterval:
    kind: str
    started_at: datetime
    finished_at: datetime


@dataclass(frozen=True)
class NativeAccountSnapshot:
    account: str
    native_account_id: str
    provider: str
    status: str
    connection_status: str
    captured_at: datetime
    executions: tuple[NativeExecution, ...]
    orders: tuple[NativeOrder, ...]
    positions: tuple[NativePosition, ...]
    read_intervals: tuple[ReadInterval, ...]


@dataclass(frozen=True)
class NativeSnapshot:
    started_at: datetime
    captured_at: datetime
    inventory_interval: ReadInterval
    accounts: Mapping[str, NativeAccountSnapshot]


@dataclass(frozen=True)
class NativeLifecycleRead:
    account: str
    order_id: str
    started_at: datetime
    lifecycle_finished_at: datetime
    action_started_at: datetime
    finished_at: datetime
    order_action: str
    events: tuple[Mapping[str, Any], ...]


def _dt(value: datetime) -> str:
    normalized = _aware(value)
    if normalized is None:
        _fail()
    return normalized.isoformat(timespec="microseconds")


def _snapshot_digest(snapshot: NativeSnapshot) -> str:
    if type(snapshot) is not NativeSnapshot:
        _fail()
    payload = _jsonable(asdict(snapshot))
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _lifecycle_digest(reads: Mapping[tuple[str, str], NativeLifecycleRead]) -> str:
    if type(reads) is not dict:
        _fail()
    rows = []
    for key in sorted(reads):
        item = reads[key]
        if type(item) is not NativeLifecycleRead:
            _fail()
        rows.append(_jsonable(asdict(item)))
    return hashlib.sha256(_canonical_json(rows)).hexdigest()


def _jsonable(value: object) -> object:
    if isinstance(value, datetime):
        return _dt(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _epoch_floor_ms(value: datetime) -> int:
    normalized = _aware(value)
    if normalized is None:
        _fail()
    delta = normalized - datetime(1970, 1, 1, tzinfo=_UTC)
    return ((delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000)


def _parse_execution(row: object, account: str) -> NativeExecution:
    if type(row) is not dict or row.get("account") != account or row.get("instrument") != INSTRUMENT:
        _fail()
    if row.get("type") != "NinjaTrader.Cbi.Execution":
        _fail()
    execution_id = _safe_native_string(row.get("id"))
    order_id = _safe_native_string(row.get("orderId"))
    epoch = row.get("epoch")
    quantity = row.get("quantity")
    price = row.get("price")
    market_position = row.get("marketPosition")
    is_entry, is_exit = row.get("isEntry"), row.get("isExit")
    if (type(epoch) not in (int, float) or isinstance(epoch, bool) or not math.isfinite(epoch)
            or not float(epoch).is_integer()
            or epoch <= 0 or type(quantity) is not int or quantity != 1
            or isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price)
            or market_position not in ("Long", "Short", "Flat")
            or type(is_entry) is not bool or type(is_exit) is not bool or is_entry == is_exit):
        _fail()
    return NativeExecution(account, execution_id, order_id, INSTRUMENT, int(epoch),
                           market_position, quantity, float(price), is_entry, is_exit)


def _parse_positions(rows: object, account: str) -> tuple[NativePosition, ...]:
    if type(rows) is not list:
        _fail()
    parsed: list[NativePosition] = []
    for row in rows:
        if (type(row) is not dict or row.get("account") != account
                or not isinstance(row.get("instrument"), str) or not row["instrument"].strip()
                or row.get("marketPosition") not in ("Long", "Short")
                or type(row.get("quantity")) is not int or row["quantity"] <= 0):
            _fail()
        parsed.append(NativePosition(account, row["instrument"], row["marketPosition"], row["quantity"]))
    return tuple(parsed)


def _parse_orders(rows: object, account: str) -> tuple[NativeOrder, ...]:
    if type(rows) is not list:
        _fail()
    parsed: list[NativeOrder] = []
    for row in rows:
        if type(row) is not dict or row.get("account") != account:
            _fail()
        parsed.append(NativeOrder(account, _safe_native_string(row.get("id"))))
    if len({item.order_id for item in parsed}) != len(parsed):
        _fail()
    return tuple(parsed)


def _parse_accounts(raw: object) -> dict[str, tuple[str, str]]:
    if type(raw) is not dict or raw.get("success") is not True or type(raw.get("accounts")) is not list:
        _fail()
    rows = raw["accounts"]
    if "count" in raw and (type(raw["count"]) is not int or raw["count"] != len(rows)):
        _fail()
    found: dict[str, tuple[str, str]] = {}
    seen_ids: set[str] = set()
    for row in rows:
        if type(row) is not dict or set(row) != {"id", "name", "status"}:
            _fail()
        if type(row["id"]) is not int or row["id"] < 0:
            _fail()
        native_id = str(row["id"])
        name, status = row["name"], row["status"]
        if not isinstance(name, str) or not name or not isinstance(status, str) or not status:
            _fail()
        if native_id in seen_ids or name in found:
            _fail()
        seen_ids.add(native_id)
        found[name] = (native_id, status)
    return found


def _parse_account_detail(raw: object, account: str) -> tuple[str, str, str, str]:
    if (type(raw) is not dict or raw.get("success") is not True
            or raw.get("name") != account or raw.get("provider") != "Simulator"
            or raw.get("status") != "Enabled" or raw.get("connectionStatus") != "Connected"):
        _fail()
    if type(raw.get("id")) is not int or raw["id"] < 0:
        _fail()
    native_id = str(raw["id"])
    return native_id, raw["provider"], raw["status"], raw["connectionStatus"]


class ReservedSimulationReadOnlyAdapter:
    """Read fixed reserved accounts through strict CrossTrade endpoints only."""

    def __init__(self, trader: Any, run: CanaryRun, *, clock=lambda: datetime.now(_UTC)):
        if type(run) is not CanaryRun or not callable(clock):
            raise ValueError("reserved simulation run authority is required")
        self._trader = trader
        self._run = run
        self._clock = clock

    async def capture(self) -> NativeSnapshot:
        try:
            started = _aware(self._clock())
            if started is None:
                _fail()
            inv_start = _aware(self._clock())
            inventory_raw = await self._trader.client.get("/accounts")
            inv_finish = _aware(self._clock())
            if inv_start is None or inv_finish is None:
                _fail()
            inventory_interval = ReadInterval("inventory", inv_start, inv_finish)
            inventory = _parse_accounts(inventory_raw)
            details: dict[str, tuple[str, str, str, str, ReadInterval]] = {}
            for account in (MASTER, FOLLOWER):
                read_start = _aware(self._clock())
                detail = await self._trader.client.get(f"/accounts/{quote(account, safe='')}")
                read_finish = _aware(self._clock())
                if read_start is None or read_finish is None:
                    _fail()
                native_id, provider, status, connection = _parse_account_detail(detail, account)
                observed = inventory.get(account)
                if observed is None or observed != (native_id, "Enabled"):
                    _fail()
                details[account] = (native_id, provider, status, connection,
                                    ReadInterval("account_detail", read_start, read_finish))
            snapshots = {}
            for account, (native_id, provider, status, connection, detail_interval) in details.items():
                intervals = [detail_interval]
                ps = _aware(self._clock())
                positions = await self._trader.get_positions(account, raise_on_degraded=True)
                pf = _aware(self._clock())
                if ps is None or pf is None:
                    _fail()
                intervals.append(ReadInterval("positions", ps, pf))
                os = _aware(self._clock())
                orders = await self._trader.get_orders(account, raise_on_degraded=True)
                of = _aware(self._clock())
                if os is None or of is None:
                    _fail()
                intervals.append(ReadInterval("orders", os, of))
                es = _aware(self._clock())
                executions = await self._trader.get_executions(account, raise_on_degraded=True)
                ef = _aware(self._clock())
                if es is None or ef is None or type(executions) is not list:
                    _fail()
                intervals.append(ReadInterval("executions", es, ef))
                parsed = tuple(_parse_execution(row, account) for row in executions)
                if len({item.execution_id for item in parsed}) != len(parsed):
                    _fail()
                captured = _aware(self._clock())
                if captured is None:
                    _fail()
                snapshots[account] = NativeAccountSnapshot(
                    account, native_id, provider, status, connection, captured, parsed,
                    _parse_orders(orders, account), _parse_positions(positions, account), tuple(intervals),
                )
            completed = _aware(self._clock())
            if completed is None:
                _fail()
            return NativeSnapshot(started, completed, inventory_interval, snapshots)
        except CanaryEvidenceError:
            raise
        except Exception:
            raise CanaryEvidenceError("strict native snapshot unavailable") from None

    async def order_lifecycle(self, account: str, order_id: str) -> NativeLifecycleRead:
        """Read lifecycle and native GET Order action for signed identities only."""
        allowed = {(MASTER, item.native_order_id) for item in self._run.master_receipts}
        allowed |= {(FOLLOWER, item.follower_order_id) for item in self._run.follower_copies}
        if (account, order_id) not in allowed:
            _fail()
        try:
            started = _aware(self._clock())
            if started is None:
                _fail()
            path = (f"/accounts/{quote(account, safe='')}/orders/{quote(order_id, safe='')}"
                    "/lifecycle?includeFills=true&limit=2000")
            raw = await self._trader.client.get(path)
            finished = _aware(self._clock())
            if finished is None:
                _fail()
            if (type(raw) is not dict or raw.get("success") is not True
                    or raw.get("account") != account or raw.get("orderId") != order_id
                    or type(raw.get("count")) is not int or type(raw.get("events")) is not list
                    or raw["count"] != len(raw["events"]) or raw["count"] >= MAX_LIFECYCLE_EVENTS):
                _fail()
            receipt = next((x for x in self._run.master_receipts
                            if account == MASTER and x.native_order_id == order_id), None)
            for event in raw["events"]:
                if type(event) is not dict or event.get("account") != account:
                    _fail()
                if event.get("source") == "api_received":
                    if receipt is None or event.get("orderId") != receipt.correlation_id:
                        _fail()
                elif event.get("orderId") != order_id:
                    _fail()
                if account == FOLLOWER and event.get("source") == "api_received":
                    _fail()
            action_start = _aware(self._clock())
            if action_start is None:
                _fail()
            detail = await self._trader.client.get(
                f"/accounts/{quote(account, safe='')}/orders/{quote(order_id, safe='')}"
            )
            action_finish = _aware(self._clock())
            if (action_start is None or action_finish is None or type(detail) is not dict
                    or detail.get("success") is not True or detail.get("account") != account
                    or detail.get("orderId") != order_id or detail.get("instrument") != INSTRUMENT
                    or detail.get("orderAction") not in ("Buy", "Sell")):
                _fail()
            return NativeLifecycleRead(account, order_id, started, finished, action_start, action_finish,
                                       detail["orderAction"], tuple(raw["events"]))
        except CanaryEvidenceError:
            raise
        except Exception:
            raise CanaryEvidenceError("strict native order lifecycle unavailable") from None


def _validate_snapshot(snapshot: object, run: CanaryRun, now: datetime, *, baseline: bool) -> dict[str, NativeAccountSnapshot]:
    if type(snapshot) is not NativeSnapshot or set(snapshot.accounts) != {MASTER, FOLLOWER}:
        _fail()
    captured, started, trusted_now = _aware(snapshot.captured_at), _aware(snapshot.started_at), _aware(now)
    if (captured is None or started is None or trusted_now is None or captured < started
            or captured > trusted_now or trusted_now - captured > timedelta(seconds=MAX_READ_SECONDS)
            or captured - started > timedelta(seconds=MAX_READ_SECONDS)):
        _fail()
    if baseline and captured > run.started_at:
        _fail()
    if not baseline and started < run.ended_at:
        _fail()
    intervals = [snapshot.inventory_interval]
    if snapshot.inventory_interval.kind != "inventory":
        _fail()
    result: dict[str, NativeAccountSnapshot] = {}
    for name in (MASTER, FOLLOWER):
        item = snapshot.accounts.get(name)
        when = _aware(item.captured_at) if type(item) is NativeAccountSnapshot else None
        if (when is None or when > captured or when > trusted_now
                or trusted_now - when > timedelta(seconds=MAX_READ_SECONDS)
                or item.account != name or not item.native_account_id
                or item.provider != "Simulator" or item.status != "Enabled"
                or item.connection_status != "Connected"
                or (captured - when) > timedelta(seconds=MAX_READ_SECONDS)):
            _fail()
        expected = {"account_detail", "positions", "orders", "executions"}
        if type(item.read_intervals) is not tuple or {x.kind for x in item.read_intervals} != expected or len(item.read_intervals) != 4:
            _fail()
        if any(_aware(read.finished_at) is None or read.finished_at > when for read in item.read_intervals):
            _fail()
        intervals.extend(item.read_intervals)
        result[name] = item
    for read in intervals:
        begin, finish = _aware(read.started_at), _aware(read.finished_at)
        if (begin is None or finish is None or finish < begin or begin < started or finish > captured
                or finish > trusted_now or finish - begin > timedelta(seconds=MAX_READ_SECONDS)):
            _fail()
        if baseline and finish > run.started_at:
            _fail()
        if not baseline and begin < run.ended_at:
            _fail()
    return result


def verify_native_roundtrip(
    *, ledger: object, baseline: NativeSnapshot, final: NativeSnapshot,
    lifecycles: Mapping[tuple[str, str], NativeLifecycleRead],
    run_keys: Mapping[str, bytes], now: datetime,
) -> str:
    """Return PASS only for a complete, unique, receipt-bound and flat round trip."""
    run = verify_run_ledger(ledger, run_keys=run_keys, now=now)
    if (_snapshot_digest(baseline) != run.baseline_snapshot_sha256
            or _snapshot_digest(final) != run.final_snapshot_sha256
            or _lifecycle_digest(lifecycles) != run.lifecycle_evidence_sha256):
        _fail()
    before = _validate_snapshot(baseline, run, now, baseline=True)
    after = _validate_snapshot(final, run, now, baseline=False)
    if any(before[account].native_account_id != after[account].native_account_id
           for account in (MASTER, FOLLOWER)):
        _fail()
    if (baseline.captured_at > run.started_at or final.started_at < run.ended_at
            or (run.started_at - baseline.captured_at) > timedelta(seconds=MAX_READ_SECONDS)):
        _fail()
    if any(item.positions or item.orders for item in before.values()):
        _fail()
    if any(item.positions or item.orders for item in after.values()):
        _fail()
    for account in (MASTER, FOLLOWER):
        if len({item.execution_id for item in before[account].executions}) != len(before[account].executions):
            _fail()
        if len({item.execution_id for item in after[account].executions}) != len(after[account].executions):
            _fail()
    source_receipts = {item.leg: item for item in run.master_receipts}
    follower_copies = {item.leg: item for item in run.follower_copies}
    expected_by_account = {
        MASTER: {source_receipts[leg].native_order_id: (leg, source_receipts[leg].action)
                 for leg in ("entry", "exit")},
        FOLLOWER: {follower_copies[leg].follower_order_id: (leg, source_receipts[leg].action)
                   for leg in ("entry", "exit")},
    }
    for account, expected_orders in expected_by_account.items():
        if any(item.order_id in expected_orders for item in before[account].executions):
            _fail()
    all_lifecycle_ids: dict[tuple[str, str], set[str]] = {}
    required_keys = set()
    for account, orders in expected_by_account.items():
        for order_id in orders:
            key = (account, order_id)
            required_keys.add(key)
            read = lifecycles.get(key)
            if (type(read) is not NativeLifecycleRead or read.account != account
                    or read.order_id != order_id or not read.events):
                _fail()
            read_start, lifecycle_finish = _aware(read.started_at), _aware(read.lifecycle_finished_at)
            action_start, read_finish, trusted_now = (_aware(read.action_started_at),
                                                       _aware(read.finished_at), _aware(now))
            if (read_start is None or lifecycle_finish is None or action_start is None
                    or read_finish is None or trusted_now is None
                    or lifecycle_finish < read_start or action_start < lifecycle_finish
                    or read_finish < action_start or read_start < run.ended_at
                    or read_finish > trusted_now or trusted_now - read_finish > timedelta(seconds=MAX_READ_SECONDS)
                    or lifecycle_finish - read_start > timedelta(seconds=MAX_READ_SECONDS)
                    or read_finish - action_start > timedelta(seconds=MAX_READ_SECONDS)):
                _fail()
            expected_action = source_receipts[orders[order_id][0]].action
            if read.order_action != expected_action:
                _fail()
            exec_ids: set[str] = set()
            filled_state = False
            receipt = source_receipts[orders[order_id][0]] if account == MASTER else None
            for event in read.events:
                if type(event) is not dict or event.get("account") != account:
                    _fail()
                if event.get("source") == "api_received":
                    if receipt is None or event.get("orderId") != receipt.correlation_id:
                        _fail()
                    continue
                if event.get("orderId") != order_id:
                    _fail()
                if event.get("source") == "execution":
                    if event.get("event") != "Execution":
                        _fail()
                    exec_id = _safe_native_string(event.get("executionId"))
                    if exec_id in exec_ids:
                        _fail()
                    exec_ids.add(exec_id)
                    if account == FOLLOWER:
                        copy = next(item for item in run.follower_copies
                                    if item.follower_order_id == order_id)
                        if (copy.native_link_field is not None
                                and event.get(copy.native_link_field) != copy.native_link_value):
                            _fail()
                elif event.get("event") == "Execution":
                    _fail()
                if event.get("source") == "order_update" and event.get("orderState") == "Filled":
                    filled_state = True
            if not exec_ids or not filled_state:
                _fail()
            all_lifecycle_ids[key] = exec_ids
    if set(lifecycles) != required_keys:
        _fail()

    new_by_account: dict[str, list[NativeExecution]] = {}
    for account in (MASTER, FOLLOWER):
        baseline_ids = {item.execution_id for item in before[account].executions}
        final_rows = [item for item in after[account].executions if item.execution_id not in baseline_ids]
        if not final_rows:
            return FAIL_NO_MIRROR if account == FOLLOWER else FAIL_PARITY
        if any(item.account != account or item.instrument != INSTRUMENT
               or not _epoch_floor_ms(run.started_at) <= item.epoch_ms <= _epoch_floor_ms(run.ended_at)
               for item in final_rows):
            _fail()
        new_by_account[account] = final_rows

    for account, expected_orders in expected_by_account.items():
        rows = new_by_account[account]
        allowed_ids = set().union(*(all_lifecycle_ids[(account, order)] for order in expected_orders))
        if {item.execution_id for item in rows} != allowed_ids:
            _fail()
        for order_id, (leg, action) in expected_orders.items():
            leg_rows = [item for item in rows if item.order_id == order_id]
            if (not leg_rows or sum(item.quantity for item in leg_rows) != 1
                    or {item.execution_id for item in leg_rows} != all_lifecycle_ids[(account, order_id)]):
                _fail()
            expected_entry = leg == "entry"
            if any(item.is_entry != expected_entry or item.is_exit == expected_entry for item in leg_rows):
                _fail()
            source_action = source_receipts[leg].action
            if source_action not in ("Buy", "Sell"):
                _fail()

            execution_interval = next(x for x in after[account].read_intervals if x.kind == "executions")
            submitted_floor = _epoch_floor_ms(source_receipts[leg].submitted_at)
            # A copy may first be observed after its execution. Its signed
            # observed_at binds the observation, not native order creation.
            # Both accounts must execute after the signed source dispatch;
            # exact order links and lifecycle IDs establish copy attribution.
            finished_floor = _epoch_floor_ms(execution_interval.finished_at)
            if any(not submitted_floor <= row.epoch_ms <= finished_floor for row in leg_rows):
                _fail()

    for leg in ("entry", "exit"):
        source_rows = [item for item in new_by_account[MASTER]
                       if item.order_id == source_receipts[leg].native_order_id]
        follower_rows = [item for item in new_by_account[FOLLOWER]
                         if item.order_id == follower_copies[leg].follower_order_id]
        if len(source_rows) != 1 or len(follower_rows) != 1:
            _fail()
        delay = follower_rows[0].epoch_ms - source_rows[0].epoch_ms
        if delay < 0 or delay > run.max_mirror_latency_ms:
            return FAIL_PARITY
    for account in (MASTER, FOLLOWER):
        entry_order = (source_receipts["entry"].native_order_id if account == MASTER
                       else follower_copies["entry"].follower_order_id)
        exit_order = (source_receipts["exit"].native_order_id if account == MASTER
                      else follower_copies["exit"].follower_order_id)
        entry_time = next(item.epoch_ms for item in new_by_account[account]
                          if item.order_id == entry_order)
        exit_time = next(item.epoch_ms for item in new_by_account[account]
                         if item.order_id == exit_order)
        if exit_time <= entry_time:
            return FAIL_PARITY

    if run.attribution_basis == "exclusive_attended_route":
        return NEEDS_ATTRIBUTION_REVIEW
    return PASS


def main() -> int:
    raise SystemExit("copier_sim_mirror_canary has no order-dispatch entry point")


if __name__ == "__main__":
    raise SystemExit(main())
