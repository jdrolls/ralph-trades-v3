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
    value = _first(event, "instrument", "contract", "symbol")
    return str(value).strip() if value is not None else None


def _event_action(event: Mapping[str, Any]) -> str | None:
    value = _first(event, "action", "side")
    return _ACTIONS.get(str(value).strip().lower()) if value is not None else None


def _event_quantity(event: Mapping[str, Any]) -> int | None:
    value = _first(event, "quantity", "qty", "filledQuantity", "filledQty")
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
    if not isinstance(payload, Mapping) or payload.get("success") is False:
        raise LifecycleUnresolved("lifecycle API failed or is unsupported")
    events = payload.get("events")
    if not isinstance(events, list) or not events:
        raise LifecycleUnresolved("lifecycle has no events")
    response_account = payload.get("account")
    if response_account is not None and str(response_account) != context.account:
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
        state = str(_first(event, "state", "orderState", "status") or "")
        if source in {"execution", "order_update"} and (source == "execution" or state in TERMINAL_STATES):
            candidates.append(event)
    if not candidates:
        raise LifecycleUnresolved("lifecycle has no terminal broker event")
    event = candidates[-1]
    contract = _event_contract(event)
    action = _event_action(event)
    quantity = _event_quantity(event)
    if contract != context.canonical_contract or action != context.requested_action or quantity != context.requested_quantity:
        raise LifecycleUnresolved("terminal lifecycle event does not match admission")
    native = _first(event, "nativeOrderId", "orderId") or response_native
    if native is None or str(native) == context.custom_order_id:
        raise LifecycleUnresolved("terminal lifecycle event has no native order id")
    state = str(_first(event, "state", "orderState", "status") or "")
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
