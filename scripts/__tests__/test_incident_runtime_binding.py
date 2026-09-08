from __future__ import annotations

import asyncio
import sys
import uuid
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from crosstrade_global_evidence import (  # noqa: E402
    CrossTradeGlobalEvidenceReader,
    CrossTradeReadDegraded,
    NinjaTraderProcessAbsent,
)
from incident_operational_capability import (  # noqa: E402
    CapabilityDenial,
    CapabilityOperation,
    CapabilityRequest,
    DurableOperationIntent,
    ExecutionReceipt,
    PostgresDurableIntentStore,
)


class Cursor:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchone(self):
        return (self.value,)

    def close(self):
        pass


class Connection:
    def __init__(self, value):
        self.cursor_obj = Cursor(value)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_store_calls_only_guarded_routines_and_rejects_bad_fence_uuid():
    connection = Connection("not-a-uuid")
    executor = Connection(None)
    store = PostgresDurableIntentStore(connection, executor_connection=executor)
    intent = DurableOperationIntent(
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "00000000-0000-0000-0000-000000000001",
        "proposal", "step", CapabilityOperation.NINJATRADER_CLOSE,
        "a" * 64, "replay-key-000001", "owner",
    )
    lease = type("Lease", (), {"lease_id": uuid.uuid4()})()
    request = type("Request", (), {"risk": type("Risk", (), {"evidence_id": "risk-1"})(),
                                    "completed_step_idempotency_keys": ()})()
    assert store.execution_fence(intent, lease, request) is None
    assert connection.commits == 1
    sql, params = connection.cursor_obj.calls[-1]
    assert "production_capability_execution_fence" in sql
    assert "production_capability_intents" not in sql
    assert params[0] == str(intent.intent_id)


def test_store_decodes_postgres_jsonb_timestamp_string():
    connection = Connection({
        "proposal_idempotency_key": "proposal",
        "step_idempotency_key": "step",
        "completed_step_idempotency_keys": [],
        "evidence_id": "evidence-1",
        "verified_at": "2026-09-08T12:00:00+00:00",
        "source_intent": None,
    })
    store = PostgresDurableIntentStore(connection, executor_connection=Connection(None))
    request = SimpleNamespace(
        proposal_idempotency_key="proposal", step_idempotency_key="step", owner_id="owner",
        durable_intent=SimpleNamespace(source_intent_id=None),
    )
    evidence = store.verify_preconditions(request)
    assert evidence is not None
    assert evidence.verified_at == datetime(2026, 9, 8, 12, tzinfo=timezone.utc)


def test_abort_maps_denial_to_sql_reconciliation_code():
    claim = uuid.uuid4()
    connection = Connection(claim)
    store = PostgresDurableIntentStore(connection, executor_connection=Connection(None))
    intent = type("Intent", (), {"intent_id": uuid.uuid4(), "owner_id": "owner"})()
    assert store.abort_pending(intent, object(), CapabilityDenial.EXECUTION_FENCE_FAILED) == claim
    assert connection.cursor_obj.calls[-1][1][2] == "reconciliation_execution_fence_failed"


def test_recover_claim_uses_guarded_capability_routine_and_owner():
    connection = Connection(True)
    store = PostgresDurableIntentStore(connection, executor_connection=Connection(None))
    intent = type("Intent", (), {"intent_id": uuid.uuid4(), "owner_id": "owner"})()
    assert store.recover_execution_claim(intent) is True
    sql, params = connection.cursor_obj.calls[-1]
    assert "production_capability_recover_execution_claim" in sql
    assert params == (str(intent.intent_id), "owner")


def test_lifecycle_fallback_passes_observed_gates_without_fabricating_them():
    connection = Connection(True)
    store = PostgresDurableIntentStore(connection, executor_connection=Connection(None))
    close_id, terminate_id = uuid.uuid4(), uuid.uuid4()
    observed = datetime.now(timezone.utc)
    assert store.record_lifecycle_fallback(
        close_id, terminate_id, "owner", 1860, observed, "gate-1", observed,
        True, True, True, True,
    ) is True
    sql, params = connection.cursor_obj.calls[-1]
    assert "production_capability_record_lifecycle_fallback" in sql
    assert params[0:4] == (str(close_id), str(terminate_id), "owner", "nt-windows")
    assert params[-4:] == (True, True, True, True)


class Broker:
    def __init__(self, positions=None, orders=None, error=None):
        self.positions = [] if positions is None else positions
        self.orders = [] if orders is None else orders
        self.error = error

    async def get_positions(self, *, raise_on_degraded):
        if self.error:
            raise self.error
        return self.positions

    async def get_orders(self, *, raise_on_degraded):
        if self.error:
            raise self.error
        return self.orders


def test_global_reader_accepts_only_strict_empty_global_lists():
    reader = CrossTradeGlobalEvidenceReader(Broker(), process_probe=lambda: True)
    evidence = reader.read()
    assert evidence.all_accounts_flat
    assert evidence.working_orders_clear


def test_global_reader_treats_cancel_pending_as_present_working_evidence():
    reader = CrossTradeGlobalEvidenceReader(
        Broker(orders=[{"account": "Sim", "instrument": "NQ SEP26", "orderState": "CancelPending"}]),
        process_probe=lambda: True,
    )
    evidence = reader.read()
    assert not evidence.working_orders_clear
    assert len(evidence.working_orders) == 1


def test_global_reader_distinguishes_absent_nt_from_degraded_broker():
    with pytest.raises(NinjaTraderProcessAbsent):
        CrossTradeGlobalEvidenceReader(Broker(), process_probe=lambda: False).read()
    with pytest.raises(CrossTradeReadDegraded):
        CrossTradeGlobalEvidenceReader(Broker(error=RuntimeError("down")), process_probe=lambda: True).read()


def test_global_reader_does_not_normalize_malformed_rows_to_flat():
    with pytest.raises(CrossTradeReadDegraded):
        CrossTradeGlobalEvidenceReader(Broker(positions=[None]), process_probe=lambda: True).read()
