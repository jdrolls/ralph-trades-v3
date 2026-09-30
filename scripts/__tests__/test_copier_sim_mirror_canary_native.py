from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import ast
import inspect
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

import copier_sim_mirror_canary as canary

UTC = timezone.utc
START = datetime(2026, 9, 30, 16, 0, tzinfo=UTC)
END = START + timedelta(seconds=10)
NOW = END + timedelta(seconds=1)
RUN_KEYS = {"run-k": b"r" * 32}
MASTER_ENTRY_ORDER = "master-entry"
MASTER_EXIT_ORDER = "master-exit"
FOLLOWER_ENTRY_ORDER = "follower-entry"
FOLLOWER_EXIT_ORDER = "follower-exit"


def signed(value, key):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    result = dict(value)
    result["signature"] = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return result


def ledger(**changes):
    value = {
        "version": 1, "route_id": canary.ROUTE_ID, "run_id": str(uuid4()),
        "master_account": canary.MASTER, "follower_account": canary.FOLLOWER,
        "instrument": canary.INSTRUMENT, "started_at": START.isoformat(),
        "ended_at": END.isoformat(), "max_mirror_latency_ms": 500,
        "attribution_basis": "native_order_link",
        "master_receipts": [
            {"leg": "entry", "correlation_id": "corr-entry", "account": canary.MASTER,
             "instrument": canary.INSTRUMENT, "action": "Buy", "quantity": 1,
             "native_order_id": MASTER_ENTRY_ORDER, "submitted_at": (START + timedelta(seconds=1)).isoformat()},
            {"leg": "exit", "correlation_id": "corr-exit", "account": canary.MASTER,
             "instrument": canary.INSTRUMENT, "action": "Sell", "quantity": 1,
             "native_order_id": MASTER_EXIT_ORDER, "submitted_at": (START + timedelta(seconds=4)).isoformat()},
        ],
        "follower_copies": [
            {"leg": "entry", "source_correlation_id": "corr-entry", "source_order_id": MASTER_ENTRY_ORDER,
             "follower_order_id": FOLLOWER_ENTRY_ORDER, "observed_at": (START + timedelta(seconds=1)).isoformat(),
             "native_link_field": "originalOrderId", "native_link_value": MASTER_ENTRY_ORDER},
            {"leg": "exit", "source_correlation_id": "corr-exit", "source_order_id": MASTER_EXIT_ORDER,
             "follower_order_id": FOLLOWER_EXIT_ORDER, "observed_at": (START + timedelta(seconds=4)).isoformat(),
             "native_link_field": "originalOrderId", "native_link_value": MASTER_EXIT_ORDER},
        ],
        "exclusive_lease_id": None, "attended_operator_id": None, "key_id": "run-k",
    }
    value.update(changes)
    return signed(value, RUN_KEYS["run-k"])


def execution(account, execution_id, order_id, epoch_ms, *, entry, position="Long"):
    return canary.NativeExecution(account, execution_id, order_id, canary.INSTRUMENT,
                                  epoch_ms, position, 1, 5000.0, entry, not entry)


def snapshot(captured_at, *, master=(), follower=(), master_orders=(), follower_orders=(),
             master_positions=(), follower_positions=()):
    def account(name, native_id, fills, orders, positions):
        return canary.NativeAccountSnapshot(name, native_id, "Simulator", "Enabled", "Connected",
                                            captured_at, tuple(fills), tuple(orders), tuple(positions))
    return canary.NativeSnapshot(captured_at, {
        canary.MASTER: account(canary.MASTER, "22", master, master_orders, master_positions),
        canary.FOLLOWER: account(canary.FOLLOWER, "168", follower, follower_orders, follower_positions),
    })


def lifecycles():
    result = {}
    for account, order_id, execution_id, master_order in (
        (canary.MASTER, MASTER_ENTRY_ORDER, "m-entry-fill", MASTER_ENTRY_ORDER),
        (canary.MASTER, MASTER_EXIT_ORDER, "m-exit-fill", MASTER_EXIT_ORDER),
        (canary.FOLLOWER, FOLLOWER_ENTRY_ORDER, "f-entry-fill", MASTER_ENTRY_ORDER),
        (canary.FOLLOWER, FOLLOWER_EXIT_ORDER, "f-exit-fill", MASTER_EXIT_ORDER),
    ):
        event = {"source": "execution", "event": "Execution", "account": account,
                 "orderId": order_id, "executionId": execution_id}
        if account == canary.FOLLOWER:
            event["originalOrderId"] = master_order
        result[(account, order_id)] = [event, {
            "source": "order_update", "event": "Filled", "orderState": "Filled",
            "account": account, "orderId": order_id,
        }]
    return result


def verified(value=None, *, before=None, after=None, lifecycle=None):
    return canary.verify_native_roundtrip(
        ledger=value or ledger(), baseline=before or snapshot(START - timedelta(seconds=1)),
        final=after or snapshot(END + timedelta(seconds=1), master=(
            execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
            execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
        ), follower=(
            execution(canary.FOLLOWER, "f-entry-fill", FOLLOWER_ENTRY_ORDER, int((START + timedelta(seconds=2.1)).timestamp() * 1000), entry=True),
            execution(canary.FOLLOWER, "f-exit-fill", FOLLOWER_EXIT_ORDER, int((START + timedelta(seconds=5.1)).timestamp() * 1000), entry=False, position="Short"),
        )), lifecycles=lifecycle or lifecycles(), run_keys=RUN_KEYS,
        now=NOW,
    )


def test_native_roundtrip_requires_signed_receipts_and_exact_native_links():
    assert verified() == canary.PASS


def test_attended_isolation_attribution_is_not_reported_as_pass():
    copies = ledger()["follower_copies"]
    for item in copies:
        item["native_link_field"] = None
        item["native_link_value"] = None
    value = ledger(attribution_basis="exclusive_attended_route",
                   exclusive_lease_id="lease-1", attended_operator_id="operator-1",
                   follower_copies=copies)
    assert verified(value) == canary.NEEDS_ATTRIBUTION_REVIEW


@pytest.mark.parametrize("field,value", [
    ("master_account", "simralph-test"),
    ("instrument", "ES 12-27"),
    ("route_id", "test-only:1617:anything"),
    ("attribution_basis", "account_name_starts_with_sim"),
])
def test_ledger_rejects_identity_or_scope_changes(field, value):
    with pytest.raises(canary.CanaryEvidenceError):
        verified(ledger(**{field: value}))


def test_ledger_rejects_tampering():
    value = ledger()
    value["master_receipts"][0]["native_order_id"] = "other-order"
    with pytest.raises(canary.CanaryEvidenceError):
        verified(value)
    copies = ledger()["follower_copies"]
    copies[0]["native_link_value"] = "unrelated-native-parent"
    with pytest.raises(canary.CanaryEvidenceError):
        verified(ledger(follower_copies=copies))


def test_unexpected_extra_fills_duplicate_ids_and_unexpected_orders_fail():
    after = snapshot(END + timedelta(seconds=1), master=(
        execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
        execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
        execution(canary.MASTER, "extra", "unreceipted-order", int((START + timedelta(seconds=6)).timestamp() * 1000), entry=True),
    ), follower=(
        execution(canary.FOLLOWER, "f-entry-fill", FOLLOWER_ENTRY_ORDER, int((START + timedelta(seconds=2.1)).timestamp() * 1000), entry=True),
        execution(canary.FOLLOWER, "f-exit-fill", FOLLOWER_EXIT_ORDER, int((START + timedelta(seconds=5.1)).timestamp() * 1000), entry=False, position="Short"),
    ))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(after=after)
    duplicate = snapshot(END + timedelta(seconds=1), master=(
        execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
        execution(canary.MASTER, "m-entry-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
    ))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(after=duplicate)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(after=snapshot(END + timedelta(seconds=1), master=(
            execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
            execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
        ), follower=(), follower_orders=(canary.NativeOrder(canary.FOLLOWER, "working-extra"),)))


def test_nonflat_snapshots_latency_and_lifecycle_account_contradictions_fail():
    flat = snapshot(END + timedelta(seconds=1), master=(
        execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
        execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
    ), follower=(
        execution(canary.FOLLOWER, "f-entry-fill", FOLLOWER_ENTRY_ORDER, int((START + timedelta(seconds=3)).timestamp() * 1000), entry=True),
        execution(canary.FOLLOWER, "f-exit-fill", FOLLOWER_EXIT_ORDER, int((START + timedelta(seconds=6)).timestamp() * 1000), entry=False, position="Short"),
    ))
    assert verified(after=flat) == canary.FAIL_PARITY
    nonflat = snapshot(END + timedelta(seconds=1), master=(
        execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
        execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
    ), follower=(
        execution(canary.FOLLOWER, "f-entry-fill", FOLLOWER_ENTRY_ORDER, int((START + timedelta(seconds=2.1)).timestamp() * 1000), entry=True),
        execution(canary.FOLLOWER, "f-exit-fill", FOLLOWER_EXIT_ORDER, int((START + timedelta(seconds=5.1)).timestamp() * 1000), entry=False, position="Short"),
    ), follower_positions=(canary.NativePosition(canary.FOLLOWER, canary.INSTRUMENT, "Long", 1),))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(after=nonflat)
    wrong_account_lifecycle = lifecycles()
    wrong_account_lifecycle[(canary.FOLLOWER, FOLLOWER_ENTRY_ORDER)][0]["account"] = "SimRalph-other"
    with pytest.raises(canary.CanaryEvidenceError):
        verified(lifecycle=wrong_account_lifecycle)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=snapshot(START - timedelta(minutes=1)))


def test_adapter_uses_fixed_accounts_strict_reads_and_lifecycle_ids_only():
    class Client:
        def __init__(self):
            self.paths = []
        async def get(self, path):
            self.paths.append(path)
            if path == "/accounts":
                return {"success": True, "accounts": [
                    {"id": 22, "name": canary.MASTER, "status": "Enabled"},
                    {"id": 168, "name": canary.FOLLOWER, "status": "Enabled"},
                ]}
            if path == f"/accounts/{canary.MASTER}":
                return {"success": True, "id": 22, "name": canary.MASTER,
                        "provider": "Simulator", "status": "Enabled", "connectionStatus": "Connected"}
            if path == f"/accounts/{canary.FOLLOWER}":
                return {"success": True, "id": 168, "name": canary.FOLLOWER,
                        "provider": "Simulator", "status": "Enabled", "connectionStatus": "Connected"}
            return {"success": True, "orderId": "master-entry", "account": canary.MASTER,
                    "count": 1, "events": [{"account": canary.MASTER, "orderId": "master-entry"}]}

    class Trader:
        def __init__(self):
            self.client = Client()
            self.strict = []
        async def get_positions(self, account, *, raise_on_degraded):
            self.strict.append(("positions", account, raise_on_degraded))
            return []
        async def get_orders(self, account, *, raise_on_degraded):
            self.strict.append(("orders", account, raise_on_degraded))
            return []
        async def get_executions(self, account, *, raise_on_degraded):
            self.strict.append(("executions", account, raise_on_degraded))
            return []

    trader = Trader()
    run = canary.verify_run_ledger(ledger(), run_keys=RUN_KEYS, now=NOW)
    moments = iter([END + timedelta(seconds=1)] * 4)
    adapter = canary.ReservedSimulationReadOnlyAdapter(trader, run, clock=lambda: next(moments))
    snapshot = asyncio.run(adapter.capture())
    assert set(snapshot.accounts) == {canary.MASTER, canary.FOLLOWER}
    assert len(trader.strict) == 6 and all(call[2] for call in trader.strict)
    assert asyncio.run(adapter.order_lifecycle(canary.MASTER, MASTER_ENTRY_ORDER))
    assert trader.client.paths[-1] == (
        "/accounts/SimRalph-Test/orders/master-entry/lifecycle?includeFills=true&limit=2000"
    )
    with pytest.raises(canary.CanaryEvidenceError):
        asyncio.run(adapter.order_lifecycle("SimRalph-live", MASTER_ENTRY_ORDER))


def test_native_execution_parser_requires_exact_identity_ids_and_flags():
    raw = {"id": "fill-id", "orderId": "order-id", "type": "NinjaTrader.Cbi.Execution",
           "account": canary.MASTER,
           "instrument": canary.INSTRUMENT, "epoch": 1_790_769_602_000,
           "marketPosition": "Long", "quantity": 1, "price": 5000.0,
           "isEntry": True, "isExit": False}
    assert canary._parse_execution(raw, canary.MASTER).execution_id == "fill-id"
    for patch in ({"account": "SimRalph-test"}, {"id": ""}, {"isExit": True}, {"quantity": 0}):
        with pytest.raises(canary.CanaryEvidenceError):
            canary._parse_execution(raw | patch, canary.MASTER)


def test_simulation_classification_comes_from_exact_native_account_detail():
    detail = {"success": True, "id": 22, "name": canary.MASTER,
              "provider": "Simulator", "status": "Enabled", "connectionStatus": "Connected"}
    assert canary._parse_account_detail(detail, canary.MASTER) == (
        "22", "Simulator", "Enabled", "Connected"
    )
    for patch in ({"provider": "Rithmic"}, {"status": "Disabled"},
                  {"connectionStatus": "Disconnected"}, {"name": "SimRalph-test"},
                  {"success": False}):
        with pytest.raises(canary.CanaryEvidenceError):
            canary._parse_account_detail(detail | patch, canary.MASTER)


def test_native_adapter_has_no_dispatch_or_database_write_surface():
    source = inspect.getsource(canary.ReservedSimulationReadOnlyAdapter)
    tree = ast.parse(source)
    calls = {node.attr.lower() for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not calls.intersection({"post", "put", "delete", "send_webhook", "execute", "commit", "rollback"})
    assert "account" not in inspect.signature(canary.ReservedSimulationReadOnlyAdapter.capture).parameters
