"""Regression tests for the read-only autodeploy flatness probes."""

import asyncio
import importlib.util
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "autodeploy_flat_probe.py"
SPEC = importlib.util.spec_from_file_location("autodeploy_flat_probe", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


class FakeClient:
    def __init__(self, auth):
        self.closed = False

    async def get_positions(self, raise_on_degraded=False):
        assert raise_on_degraded is True
        if FakeTrader.error:
            raise FakeTrader.error
        return FakeTrader.positions

    async def close(self):
        self.closed = True


class FakeTrader:
    positions = []
    orders = []
    error = None

    def __init__(self, client):
        self.client = client
        self.__class__.last_client = client

    async def get_positions(self, raise_on_degraded=False):
        assert raise_on_degraded is True
        if self.error:
            raise self.error
        return self.positions

    async def get_orders(self, raise_on_degraded=False):
        assert raise_on_degraded is True
        if self.error:
            raise self.error
        return self.orders


def components():
    FakeTrader.positions = []
    FakeTrader.orders = []
    FakeTrader.error = None
    return (lambda: object(), FakeClient, FakeTrader)


def test_broker_happy_outputs():
    async def broker(command):
        return await probe._broker_probe(command, components=components())

    assert probe.run_probe("ct-flat", broker_probe=broker) == "FLAT"
    assert probe.run_probe("working-orders", broker_probe=broker) == "0"
    assert FakeTrader.last_client.closed


def test_nonzero_positions_and_orders_fail_closed():
    async def broker(command):
        deps = components()
        FakeTrader.positions = [{"account": "A", "quantity": 2, "marketPosition": "Long"}]
        FakeTrader.orders = [{"account": "A", "id": 1}]
        return await probe._broker_probe(command, components=deps)

    with pytest.raises(RuntimeError, match="nonflat"):
        probe.run_probe("ct-flat", broker_probe=broker)
    assert probe.run_probe("working-orders", broker_probe=broker) == "1"


@pytest.mark.parametrize("positions", [
    None,
    [{"account": "A", "marketPosition": "Long"}],
    [{"quantity": 1}],
    [{"account": "A", "quantity": float("nan"), "marketPosition": "Long"}],
    [{"account": "A", "quantity": 0, "marketPosition": "Long"}],
    [{"account": "A", "quantity": 1, "marketPosition": "Flat"}],
    [{"account": "A", "quantity": 1}],
])
def test_malformed_positions_raise_and_close(positions):
    deps = components()
    FakeTrader.positions = positions
    with pytest.raises((ValueError, TypeError)):
        asyncio.run(probe._broker_probe("ct-flat", components=deps))
    assert FakeTrader.last_client.closed


def test_degraded_order_read_raises_and_closes():
    deps = components()
    FakeTrader.error = RuntimeError("degraded")
    with pytest.raises(RuntimeError, match="degraded"):
        asyncio.run(probe._broker_probe("working-orders", components=deps))
    assert FakeTrader.last_client.closed


def test_timeout_fails_closed_and_closes_client(monkeypatch):
    async def slow(self, raise_on_degraded=False):
        await asyncio.sleep(0.05)
        return []

    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 0.001)
    deps = components()
    monkeypatch.setattr(FakeClient, "get_positions", slow)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(probe._broker_probe("ct-flat", components=deps))
    assert FakeTrader.last_client.closed


class FakeResult:
    def __init__(self, row=None, scalar=None):
        self.row, self.scalar = row, scalar

    def one(self):
        return self.row

    def scalar_one(self):
        return self.scalar


class FakeTransaction:
    def __init__(self):
        self.rolled_back = False

    def rollback(self):
        self.rolled_back = True


class FakeConnection:
    def __init__(self, identity=("ralph", 5432), count=0, fail_at=None):
        self.identity, self.count, self.fail_at = identity, count, fail_at
        self.calls = []
        self.transaction = FakeTransaction()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def begin(self):
        return self.transaction

    def exec_driver_sql(self, sql):
        self.calls.append(sql)

    def execute(self, statement):
        sql = str(statement)
        self.calls.append(sql)
        if self.fail_at and self.fail_at in sql:
            raise RuntimeError("query failed")
        return FakeResult(row=self.identity) if "current_database" in sql else FakeResult(scalar=self.count)


class FakeEngine:
    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return self.conn


class FakeConnectionModule:
    def __init__(self, conn):
        self.sync_engine = FakeEngine(conn)


class Settings:
    database_url = "postgresql://app:unused@dbhost:5432/ralph"


def test_db_probe_returns_verified_count(capsys):
    conn = FakeConnection(count=4)
    count = probe._db_probe(connection_module=FakeConnectionModule(conn), settings=Settings())
    assert count == 4
    assert conn.transaction.rolled_back
    assert "database=ralph port=5432" in capsys.readouterr().err
    assert probe.run_probe("db-open-positions", db_probe=lambda: count) == "4"


@pytest.mark.parametrize("identity", [("other", 5432), ("ralph", 5433)])
def test_db_identity_mismatch_fails_without_stdout(identity, capsys):
    with pytest.raises(ValueError, match="identity mismatch"):
        probe._db_probe(connection_module=FakeConnectionModule(FakeConnection(identity=identity)), settings=Settings())
    assert capsys.readouterr().out == ""


def test_db_query_failure_fails_without_stdout(capsys):
    with pytest.raises(RuntimeError, match="query failed"):
        probe._db_probe(connection_module=FakeConnectionModule(FakeConnection(fail_at="count(*)")), settings=Settings())
    assert capsys.readouterr().out == ""
