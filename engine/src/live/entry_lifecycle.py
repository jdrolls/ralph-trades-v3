"""Typed CrossTrade lifecycle reconciliation for #1616.

The webhook response is only a transport acknowledgement.  Reconciliation
must obtain the lifecycle document itself and bind a terminal NT event to the
durable admission's exact account, contract, action, quantity and caller
marker.  This module deliberately has no mutation or broker command path.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping


TERMINAL_STATES = frozenset({"Filled", "Cancelled", "Canceled", "Rejected", "Expired"})
_ACTIONS = {"buy": "Buy", "sell": "Sell"}


@dataclass(frozen=True)
class AdmissionContext:
    dispatch_id: str
    account: str
    canonical_contract: str
    requested_action: str
    requested_quantity: int
    custom_order_id: str


@dataclass(frozen=True)
class LifecycleReceipt:
    dispatch_id: str
    account: str
    custom_order_id: str
    native_order_id: str
    canonical_contract: str
    action: str
    quantity: int
    terminal_state: str
    observed_at: datetime
    payload_digest: str


class LifecycleUnresolved(ValueError):
    """The durable lifecycle is absent, stale, unsupported, or non-terminal."""


def _json_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _first(value: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if value.get(key) is not None:
            return value[key]
    return None


def _event_contract(event: Mapping[str, Any]) -> str | None:
    value = event.get("instrument")
    return str(value).strip() if value is not None else None


def _event_action(event: Mapping[str, Any]) -> str | None:
    value = event.get("orderAction")
    return _ACTIONS.get(str(value).strip().lower()) if value is not None else None


def _event_quantity(event: Mapping[str, Any]) -> int | None:
    value = event.get("quantity")
    try:
        parsed = Decimal(str(value))
        if parsed != parsed.to_integral_value() or parsed <= 0:
            return None
        return int(parsed)
    except Exception:
        return None


def verify_lifecycle(
    context: AdmissionContext,
    payload: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> LifecycleReceipt:
    """Verify one API lifecycle response against a pre-dispatch admission.

    Only an ``execution`` event or a terminal ``order_update`` is accepted.
    ``api_received``, HTTP ``Sent`` and unsupported/empty responses remain
    unresolved by design.  The raw response is digested for durable audit;
    callers should store the typed fields below rather than arbitrary text.
    """
    if not isinstance(payload, Mapping) or payload.get("success") is not True:
        raise LifecycleUnresolved("lifecycle API failed or is unsupported")
    events = payload.get("events")
    if not isinstance(events, list) or not events:
        raise LifecycleUnresolved("lifecycle has no events")
    response_account = payload.get("account")
    if response_account is None or str(response_account) != context.account:
        raise LifecycleUnresolved("lifecycle account mismatch")
    response_marker = payload.get("originalOrderId")
    if response_marker is None or str(response_marker) != context.custom_order_id:
        raise LifecycleUnresolved("lifecycle caller marker missing or mismatched")
    response_native = payload.get("orderId")
    if response_native is None or str(response_native) == context.custom_order_id:
        raise LifecycleUnresolved("lifecycle native order id missing or conflated with caller marker")

    candidates: list[Mapping[str, Any]] = []
    for event in events:
        if not isinstance(event, Mapping):
            continue
        source = str(event.get("source", "")).lower()
        state = str(event.get("orderState") or "")
        if source == "order_update" and state in TERMINAL_STATES:
            candidates.append(event)
        elif source == "execution":
            # A fill is terminal only when the execution quantity equals the
            # requested quantity; partial fills remain unresolved.
            candidates.append(event)
    if not candidates:
        raise LifecycleUnresolved("lifecycle has no terminal broker event")
    relevant = [e for e in events if isinstance(e, Mapping) and str(e.get("source", "")).lower() in {"order_update", "execution"}]
    if not relevant or relevant[-1] is not candidates[-1]:
        raise LifecycleUnresolved("latest lifecycle event is not terminal")
    event = candidates[-1]
    if event.get("account") is None or str(event.get("account")) != context.account:
        raise LifecycleUnresolved("terminal event account mismatch")
    if event.get("originalOrderId") is None or str(event.get("originalOrderId")) != context.custom_order_id:
        raise LifecycleUnresolved("terminal event caller marker missing or mismatched")
    if event.get("orderId") is None or str(event.get("orderId")) != str(response_native):
        raise LifecycleUnresolved("terminal event native order id mismatch")
    contract = _event_contract(event)
    action = _event_action(event)
    quantity = _event_quantity(event)
    if contract != context.canonical_contract or action != context.requested_action or quantity != context.requested_quantity:
        raise LifecycleUnresolved("terminal lifecycle event does not match admission")
    native = _first(event, "nativeOrderId", "orderId") or response_native
    if native is None or str(native) == context.custom_order_id:
        raise LifecycleUnresolved("terminal lifecycle event has no native order id")
    state = str(event.get("orderState") or "Filled")
    if str(event.get("source", "")).lower() == "execution":
        if quantity != context.requested_quantity:
            raise LifecycleUnresolved("partial execution is not terminal")
        state = "Filled"
    elif state not in TERMINAL_STATES:
        raise LifecycleUnresolved("order update is not terminal")
    now = observed_at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return LifecycleReceipt(
        dispatch_id=context.dispatch_id,
        account=context.account,
        custom_order_id=context.custom_order_id,
        native_order_id=str(native),
        canonical_contract=contract,
        action=action,
        quantity=quantity,
        terminal_state=state,
        observed_at=now,
        payload_digest=_json_digest(payload),
    )
