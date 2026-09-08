from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from src.live.entry_lifecycle import AdmissionContext, LifecycleUnresolved, verify_lifecycle


def _context():
    return AdmissionContext("d-1", "Sim-1", "ES 09-26", "Buy", 2, "ralph-marker-1", datetime(2026, 9, 8, 19, 59, tzinfo=timezone.utc))


def _payload(**event):
    return {
        "success": True, "account": "Sim-1", "originalOrderId": "ralph-marker-1",
        "orderId": "native-7", "count": 1, "events": [{"source": "order_update", "orderState": "Filled", "account": "Sim-1",
        "originalOrderId": "ralph-marker-1", "orderId": "native-7", "instrument": "ES 09-26", "orderAction": "buy",
            "quantity": 2, "filled": 2, "timestamp": "2026-09-08T20:00:00Z", "epoch": 1788897600000.0, **event}],
    }


def test_recorded_cancel_pending_fixture_remains_unresolved():
    fixture = json.loads((Path(__file__).resolve().parents[2] /
                          "scripts/__tests__/fixtures/nt_lifecycle_cancel_pending_anonymized.json").read_text())
    assert fixture["events"][0]["orderState"] == "CancelPending"
    assert fixture["events"][0]["source"] == "order_update"
    # Bind the fixture to a hypothetical marker only for this assertion. The
    # captured response itself has originalOrderId=null and cannot be correlated.
    payload = dict(fixture)
    payload["originalOrderId"] = "captured-marker"
    event = dict(payload["events"][0])
    event["originalOrderId"] = "captured-marker"
    payload["events"] = [event]
    context = AdmissionContext(
        "captured-dispatch", "ANON-ACCOUNT", "ES 09-26", "Buy", 1,
        "captured-marker", datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(context, payload, observed_at=datetime(2026, 9, 8, 23, 7, tzinfo=timezone.utc))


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

@pytest.mark.parametrize('overrides', [
    {'filled': 1}, {'epoch': None}, {'epoch': float('nan')},
    {'epoch': True}, {'epoch': -1}, {'epoch': 1000}, {'source': 'execution'},
])
def test_invalid_final_native_proof_is_rejected(overrides):
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), _payload(**overrides))


def test_latest_native_state_uses_epoch_not_array_order_or_iso_float():
    payload = _payload()
    older = dict(payload['events'][0], orderState='Working', epoch=1788897599000.0)
    payload['events'].append(older)
    payload['count'] = 2
    assert verify_lifecycle(_context(), payload).terminal_state == 'Filled'
    older['epoch'] = 1788897601000.0
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


def test_tied_latest_states_are_ambiguous():
    payload = _payload()
    payload['events'].append(dict(payload['events'][0], orderState='Working'))
    payload['count'] = 2
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)


@pytest.mark.parametrize('count', [None, True, 0, 2, 200])
def test_count_must_prove_complete_bounded_response(count):
    payload = _payload()
    payload['count'] = count
    with pytest.raises(LifecycleUnresolved):
        verify_lifecycle(_context(), payload)
