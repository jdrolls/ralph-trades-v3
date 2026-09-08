"""Native single-entry correlation; no strategy-ID arithmetic or CT receipts.

Schema source: https://api.tradovate.com/ (Command, Order, OrderVersion,
ExecutionReport). This is a strict supported subset, not actual runtime proof.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from src.live.entry_lifecycle import LifecycleUnresolved

LIMIT = 200


@dataclass(frozen=True)
class TradovateAdmissionContext:
    dispatch_id: str
    custom_order_id: str
    native_account_id: int
    native_contract_id: int
    requested_action: str
    requested_quantity: int
    entry_kind: str
    admitted_at: datetime


def _time(value):
    if not isinstance(value, str):
        raise LifecycleUnresolved("missing native timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise LifecycleUnresolved("invalid native timestamp") from exc
    if parsed.tzinfo is None:
        raise LifecycleUnresolved("native timestamp must include timezone")
    return parsed


def _rows(value):
    if (not isinstance(value, list) or not 0 < len(value) < LIMIT
            or any(not isinstance(row, dict) for row in value)):
        raise LifecycleUnresolved("missing, capped or malformed native collection")
    return value


def _id(value):
    if type(value) is not int or value <= 0:
        raise LifecycleUnresolved("invalid native integer identity")
    return value


def verify_tradovate_lifecycle(context, payload, observed_at, *, now=None):
    now = now or datetime.now(timezone.utc)
    if (observed_at.tzinfo is None or context.admitted_at.tzinfo is None
            or now.tzinfo is None or not 0 <= (now - observed_at).total_seconds() <= 10):
        raise LifecycleUnresolved("stale native evidence")
    if context.entry_kind != 'single':
        raise LifecycleUnresolved("bracket UUID to entry-link semantics require actual provider verification")
    if not isinstance(payload, dict) or set(payload) != {'command', 'order', 'version', 'reports'}:
        raise LifecycleUnresolved("malformed native evidence envelope")
    c, o, v = (payload[k] for k in ('command', 'order', 'version'))
    if not all(isinstance(row, dict) for row in (c, o, v)):
        raise LifecycleUnresolved("malformed native entities")
    oid = _id(o.get('id')); cid = _id(c.get('id')); _id(v.get('id'))
    if (c.get('clOrdId') != context.custom_order_id or c.get('commandType') != 'New'
            or _id(c.get('orderId')) != oid or _id(v.get('orderId')) != oid
            or type(v.get('orderQty')) is not int or v['orderQty'] != context.requested_quantity
            or _id(o.get('accountId')) != context.native_account_id
            or _id(o.get('contractId')) != context.native_contract_id
            or o.get('action') != context.requested_action):
        raise LifecycleUnresolved("native request identity mismatch")
    for row in (c, o):
        if not context.admitted_at <= _time(row.get('timestamp')) <= observed_at:
            raise LifecycleUnresolved("native entity outside admission observation interval")
    reports = _rows(payload['reports'])
    for row in reports:
        if (_id(row.get('commandId')) != cid or _id(row.get('orderId')) != oid
                or _id(row.get('accountId')) != context.native_account_id
                or _id(row.get('contractId')) != context.native_contract_id
                or row.get('action') != context.requested_action
                or not context.admitted_at <= _time(row.get('timestamp')) <= observed_at):
            raise LifecycleUnresolved("unbound execution report")
    latest = max(_time(row['timestamp']) for row in reports)
    terminal = [row for row in reports if _time(row['timestamp']) == latest]
    if len(terminal) != 1:
        raise LifecycleUnresolved("ambiguous native report ordering")
    state = o.get('ordStatus')
    if state not in {'Filled', 'Canceled', 'Rejected', 'Expired'} or terminal[0].get('ordStatus') != state:
        raise LifecycleUnresolved("latest native order is not terminal")
    if state == 'Filled' and (type(terminal[0].get('cumQty')) is not int
                              or terminal[0]['cumQty'] != context.requested_quantity):
        raise LifecycleUnresolved("native fill is partial or inconsistent")
    return state


async def read_tradovate_lifecycle(client, context):
    """Only durable request identity enters; all payloads come from fixed GETs.

    Multiple versions, duplicate markers and capped collections are unresolved.
    The final order read checks current native terminal state after history read.
    """
    if context.entry_kind != 'single':
        raise LifecycleUnresolved("bracket UUID to entry-link semantics require actual provider verification")

    async def collect():
        commands = _rows(await client.get_entry_evidence('/command/list'))
        matches = [c for c in commands if c.get('clOrdId') == context.custom_order_id]
        if len(matches) != 1:
            raise LifecycleUnresolved("missing or duplicated attempt marker")
        command = matches[0]
        oid = _id(command.get('orderId')); cid = _id(command.get('id'))
        versions = _rows(await client.get_entry_evidence('/orderVersion/deps', masterid=oid))
        if len(versions) != 1:
            raise LifecycleUnresolved("amended native orders require independent version reconciliation")
        reports = _rows(await client.get_entry_evidence('/executionReport/deps', masterid=cid))
        order = await client.get_entry_evidence('/order/item', id=oid)
        payload = dict(command=command, order=order, version=versions[0], reports=reports)
        observed = datetime.now(timezone.utc)
        verify_tradovate_lifecycle(context, payload, observed)
        return payload, observed
    return await asyncio.wait_for(collect(), timeout=20)
