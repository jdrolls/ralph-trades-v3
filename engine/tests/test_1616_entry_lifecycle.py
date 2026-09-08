from datetime import datetime, timezone

import pytest

from src.live.entry_lifecycle import AdmissionContext, LifecycleUnresolved, verify_lifecycle


def _context():
    return AdmissionContext("d-1", "Sim-1", "ES 09-26", "Buy", 2, "ralph-marker-1")


def _payload(**event):
    return {
        "success": True, "account": "Sim-1", "originalOrderId": "ralph-marker-1",
        "orderId": "native-7", "events": [{"source": "order_update", "orderState": "Filled", "account": "Sim-1",
        "originalOrderId": "ralph-marker-1", "orderId": "native-7", "instrument": "ES 09-26", "orderAction": "buy",
            "quantity": 2, "filled": 2, "timestamp": 1000, **event}],
    }


def test_api_received_and_sent_are_unresolved():
    payload = {"success": True, "account": "Sim-1", "originalOrderId": "ralph-marker-1",
               "events": [{"source": "api_received", "orderState": "Sent"}]}
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


def test_terminal_event_is_typed_and_digest_bound():
    receipt = verify_lifecycle(_context(), _payload(), observed_at=datetime.now(timezone.utc))
    assert receipt.native_order_id == "native-7"
    assert receipt.terminal_state == "Filled"
    assert receipt.payload_digest.startswith("sha256:")


@pytest.mark.parametrize("field,value", [("account", "Other"), ("instrument", "NQ 09-26"),
                                          ("orderAction", "sell"), ("quantity", 1)])
def test_terminal_context_mismatch_stays_open(field, value):
    payload = _payload(**({field: value} if field != "account" else {}))
    if field == "account":
        payload["account"] = value
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


def test_marker_mismatch_stays_open():
    payload = _payload()
    payload["originalOrderId"] = "different-marker"
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


def test_missing_marker_or_native_identity_stays_open():
    for field in ("originalOrderId", "orderId"):
        payload = _payload()
        payload.pop(field)
        with pytest.raises(LifecycleUnresolved):
            verify_lifecycle(_context(), payload)


def test_partial_execution_stays_open():
    payload = _payload(source="execution", quantity=1)
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


def test_later_nonterminal_event_stays_open():
    payload = _payload()
    payload["events"].append({
        "source": "order_update", "orderState": "Working", "account": "Sim-1",
        "originalOrderId": "ralph-marker-1", "orderId": "native-7",
        "instrument": "ES 09-26", "orderAction": "buy", "quantity": 2,
    })
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)
