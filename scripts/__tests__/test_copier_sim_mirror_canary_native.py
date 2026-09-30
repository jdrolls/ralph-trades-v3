from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import ast
import inspect
from dataclasses import replace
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
        "exclusive_lease_id": None, "attended_operator_id": None,
        "baseline_snapshot_sha256": "0" * 64, "final_snapshot_sha256": "0" * 64,
        "lifecycle_evidence_sha256": "0" * 64, "key_id": "run-k",
    }
    value.update(changes)
    return signed(value, RUN_KEYS["run-k"])


def execution(account, execution_id, order_id, epoch_ms, *, entry, position="Long"):
    return canary.NativeExecution(account, execution_id, order_id, canary.INSTRUMENT,
                                  epoch_ms, position, 1, 5000.0, entry, not entry)


def snapshot(captured_at, *, master=(), follower=(), master_orders=(), follower_orders=(),
             master_positions=(), follower_positions=()):
    started = captured_at - timedelta(seconds=1)
    finished = captured_at - timedelta(milliseconds=100)
    def interval(kind):
        return canary.ReadInterval(kind, started, finished)
    def account(name, native_id, fills, orders, positions):
        reads = tuple(interval(k) for k in ("account_detail", "positions", "orders", "executions"))
        return canary.NativeAccountSnapshot(name, native_id, "Simulator", "Enabled", "Connected",
                                            captured_at, tuple(fills), tuple(orders), tuple(positions), reads)
    return canary.NativeSnapshot(started, captured_at, interval("inventory"), {
        canary.MASTER: account(canary.MASTER, "22", master, master_orders, master_positions),
        canary.FOLLOWER: account(canary.FOLLOWER, "168", follower, follower_orders, follower_positions),
    })


def lifecycles():
    result = {}
    for account, order_id, execution_id, correlation, action, master_order in (
        (canary.MASTER, MASTER_ENTRY_ORDER, "m-entry-fill", "corr-entry", "Buy", MASTER_ENTRY_ORDER),
        (canary.MASTER, MASTER_EXIT_ORDER, "m-exit-fill", "corr-exit", "Sell", MASTER_EXIT_ORDER),
        (canary.FOLLOWER, FOLLOWER_ENTRY_ORDER, "f-entry-fill", None, "Buy", MASTER_ENTRY_ORDER),
        (canary.FOLLOWER, FOLLOWER_EXIT_ORDER, "f-exit-fill", None, "Sell", MASTER_EXIT_ORDER),
    ):
        event = {"source": "execution", "event": "Execution", "account": account,
                 "orderId": order_id, "executionId": execution_id}
        if account == canary.FOLLOWER:
            event["originalOrderId"] = master_order
        events = [event, {"source": "order_update", "event": "Filled", "orderState": "Filled",
                          "account": account, "orderId": order_id}]
        if correlation is not None:
            events.insert(0, {"source": "api_received", "event": "Received", "account": account,
                              "orderId": correlation})
        result[(account, order_id)] = canary.NativeLifecycleRead(
            account, order_id, END + timedelta(milliseconds=100), END + timedelta(milliseconds=200),
            END + timedelta(milliseconds=200), END + timedelta(milliseconds=300), action, tuple(events))
    return result


def _default_evidence(before=None, after=None, lifecycle=None):
    before = before or snapshot(START - timedelta(seconds=1))
    after = after or snapshot(END + timedelta(seconds=1), master=(
        execution(canary.MASTER, "m-entry-fill", MASTER_ENTRY_ORDER, int((START + timedelta(seconds=2)).timestamp() * 1000), entry=True),
        execution(canary.MASTER, "m-exit-fill", MASTER_EXIT_ORDER, int((START + timedelta(seconds=5)).timestamp() * 1000), entry=False, position="Short"),
    ), follower=(
        execution(canary.FOLLOWER, "f-entry-fill", FOLLOWER_ENTRY_ORDER, int((START + timedelta(seconds=2.1)).timestamp() * 1000), entry=True),
        execution(canary.FOLLOWER, "f-exit-fill", FOLLOWER_EXIT_ORDER, int((START + timedelta(seconds=5.1)).timestamp() * 1000), entry=False, position="Short"),
    ))
    lifecycle = lifecycle or lifecycles()
    return before, after, lifecycle


def bound_ledger(value, before, after, lifecycle):
    result = dict(value)
    result.update(baseline_snapshot_sha256=canary._snapshot_digest(before),
                  final_snapshot_sha256=canary._snapshot_digest(after),
                  lifecycle_evidence_sha256=canary._lifecycle_digest(lifecycle))
    result.pop("signature", None)
    return signed(result, RUN_KEYS["run-k"])


def verified(value=None, *, before=None, after=None, lifecycle=None):
    before, after, lifecycle = _default_evidence(before, after, lifecycle)
    signed_ledger = bound_ledger(value if value is not None else ledger(), before, after, lifecycle) if value is None else value
    return canary.verify_native_roundtrip(
        ledger=signed_ledger, baseline=before, final=after, lifecycles=lifecycle,
        run_keys=RUN_KEYS, now=NOW,
    )


def test_native_roundtrip_requires_signed_receipts_and_exact_native_links():
    assert verified() == canary.PASS


def test_copy_observed_after_native_fill_does_not_backdate_its_execution_floor():
    before, after, life = _default_evidence()
    copies = ledger()["follower_copies"]
    copies[0]["observed_at"] = (START + timedelta(seconds=3)).isoformat()
    copies[1]["observed_at"] = (START + timedelta(seconds=6)).isoformat()
    value = bound_ledger(ledger(follower_copies=copies), before, after, life)
    assert verified(value) == canary.PASS


def test_late_copy_observation_does_not_allow_a_fill_before_source_dispatch():
    before, after, life = _default_evidence()
    copies = ledger()["follower_copies"]
    copies[0]["observed_at"] = (START + timedelta(seconds=3)).isoformat()
    copies[1]["observed_at"] = (START + timedelta(seconds=6)).isoformat()
    follower = after.accounts[canary.FOLLOWER]
    early = replace(follower.executions[0], epoch_ms=int((START + timedelta(seconds=.5)).timestamp() * 1000))
    changed = replace(follower, executions=(early, follower.executions[1]))
    after = replace(after, accounts={**after.accounts, canary.FOLLOWER: changed})
    value = bound_ledger(ledger(follower_copies=copies), before, after, life)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(value, before=before, after=after, lifecycle=life)


def test_attended_isolation_attribution_is_not_reported_as_pass():
    copies = ledger()["follower_copies"]
    for item in copies:
        item["native_link_field"] = None
        item["native_link_value"] = None
    before, after, life = _default_evidence()
    value = bound_ledger(ledger(attribution_basis="exclusive_attended_route",
                   exclusive_lease_id="lease-1", attended_operator_id="operator-1",
                   follower_copies=copies), before, after, lifecycles())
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


def test_valid_signature_cannot_be_reused_with_fabricated_snapshots_or_lifecycle():
    before, after, life = _default_evidence()
    signed_ledger = bound_ledger(ledger(), before, after, life)
    changed_after = replace(after, captured_at=after.captured_at - timedelta(milliseconds=1))
    with pytest.raises(canary.CanaryEvidenceError):
        canary.verify_native_roundtrip(ledger=signed_ledger, baseline=before, final=changed_after,
                                       lifecycles=life, run_keys=RUN_KEYS, now=NOW)
    changed_life = dict(life)
    read = changed_life[(canary.MASTER, MASTER_ENTRY_ORDER)]
    changed_life[(canary.MASTER, MASTER_ENTRY_ORDER)] = replace(read, order_action="Sell")
    with pytest.raises(canary.CanaryEvidenceError):
        canary.verify_native_roundtrip(ledger=signed_ledger, baseline=before, final=after,
                                       lifecycles=changed_life, run_keys=RUN_KEYS, now=NOW)


def test_authenticated_read_times_reject_future_stale_and_pre_run_reads():
    before, after, life = _default_evidence()
    future = snapshot(NOW + timedelta(days=100))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=future)
    too_late = snapshot(END + timedelta(seconds=20))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=too_late)
    baseline_after_start = snapshot(START + timedelta(milliseconds=10))
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=baseline_after_start)
    final_reads = dict(after.accounts)
    master = final_reads[canary.MASTER]
    intervals = tuple(replace(item, started_at=END - timedelta(milliseconds=1))
                      if item.kind == "positions" else item for item in master.read_intervals)
    final_reads[canary.MASTER] = replace(master, read_intervals=intervals)
    pre_end_final_read = replace(after, accounts=final_reads)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=pre_end_final_read)


def test_fill_times_are_floor_millisecond_bounded_by_submit_copy_and_read_finish():
    before, after, life = _default_evidence()
    master = after.accounts[canary.MASTER]
    bad_rows = tuple(replace(row, epoch_ms=int((START + timedelta(seconds=0.999)).timestamp() * 1000))
                     if row.order_id == MASTER_ENTRY_ORDER else row for row in master.executions)
    bad_accounts = dict(after.accounts)
    bad_accounts[canary.MASTER] = replace(master, executions=bad_rows)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=replace(after, accounts=bad_accounts))
    follower = after.accounts[canary.FOLLOWER]
    copy_bound = tuple(replace(row, epoch_ms=int((START + timedelta(seconds=0.999)).timestamp() * 1000))
                       if row.order_id == FOLLOWER_ENTRY_ORDER else row for row in follower.executions)
    bad_accounts = dict(after.accounts)
    bad_accounts[canary.FOLLOWER] = replace(follower, executions=copy_bound)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=replace(after, accounts=bad_accounts))


def test_exit_direction_and_api_received_correlation_require_exact_proof():
    before, after, life = _default_evidence()
    bad_life = dict(life)
    bad_life[(canary.MASTER, MASTER_EXIT_ORDER)] = replace(
        life[(canary.MASTER, MASTER_EXIT_ORDER)], order_action="Buy")
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=after, lifecycle=bad_life)
    read = life[(canary.MASTER, MASTER_ENTRY_ORDER)]
    events = (dict(read.events[0], orderId="alias-correlation"), *read.events[1:])
    bad_life = dict(life)
    bad_life[(canary.MASTER, MASTER_ENTRY_ORDER)] = replace(read, events=events)
    with pytest.raises(canary.CanaryEvidenceError):
        verified(before=before, after=after, lifecycle=bad_life)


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
    read = wrong_account_lifecycle[(canary.FOLLOWER, FOLLOWER_ENTRY_ORDER)]
    bad_events = (dict(read.events[0], account="SimRalph-other"), *read.events[1:])
    wrong_account_lifecycle[(canary.FOLLOWER, FOLLOWER_ENTRY_ORDER)] = canary.NativeLifecycleRead(
        read.account, read.order_id, read.started_at, read.lifecycle_finished_at,
        read.action_started_at, read.finished_at, read.order_action, bad_events)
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
            if path.endswith("/lifecycle?includeFills=true&limit=2000"):
                return {"success": True, "orderId": MASTER_ENTRY_ORDER, "account": canary.MASTER,
                        "count": 1, "events": [{"source": "execution", "account": canary.MASTER,
                                                  "orderId": MASTER_ENTRY_ORDER}]}
            return {"success": True, "orderId": MASTER_ENTRY_ORDER, "account": canary.MASTER,
                    "instrument": canary.INSTRUMENT, "orderAction": "Buy"}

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
    adapter = canary.ReservedSimulationReadOnlyAdapter(trader, run, clock=lambda: END + timedelta(seconds=1))
    snapshot = asyncio.run(adapter.capture())
    assert set(snapshot.accounts) == {canary.MASTER, canary.FOLLOWER}
    assert len(trader.strict) == 6 and all(call[2] for call in trader.strict)
    assert asyncio.run(adapter.order_lifecycle(canary.MASTER, MASTER_ENTRY_ORDER))
    assert trader.client.paths[-2] == (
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
