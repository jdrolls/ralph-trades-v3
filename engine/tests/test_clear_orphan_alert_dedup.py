"""Regression coverage for manual orphan-clear safety and alert dedup."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from src.crosstrade.client import CrossTradeAPIError
from src.live import clear_orphan


class _Savepoint:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_clear_in_db_acknowledges_orphan_alert_keys(monkeypatch):
    executed: list[tuple[str, dict]] = []

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            executed.append((str(stmt), dict(params or {})))
            return SimpleNamespace(rowcount=1)

        def begin_nested(self):
            return _Savepoint()

    monkeypatch.setattr(clear_orphan, "get_db", lambda: _DB())

    assert clear_orphan.clear_in_db(341) == (1, 1)

    deletes = [(stmt, params) for stmt, params in executed if "DELETE FROM alert_dedup" in stmt]
    assert len(deletes) == 1
    stmt, params = deletes[0]
    assert "orphan_quarantine" in stmt
    assert "orphan_recovery_exhausted" in stmt
    assert params == {"id": "341", "prefix": "341:%"}


def test_clear_in_db_preserves_the_manual_clear_when_dedup_is_unavailable(monkeypatch):
    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            if "DELETE FROM alert_dedup" in str(stmt):
                raise OSError("alert_dedup table unavailable")
            return SimpleNamespace(rowcount=1)

        def begin_nested(self):
            return _Savepoint()

    monkeypatch.setattr(clear_orphan, "get_db", lambda: _DB())

    assert clear_orphan.clear_in_db(341) == (1, 1)


class _FakeCrossTradeClient:
    instances = []

    def __init__(self, auth):
        self.auth = auth
        self.closed = False
        self.__class__.instances.append(self)

    async def close(self):
        self.closed = True


def _install_position_reader(monkeypatch, positions):
    calls = []

    class _Trader:
        def __init__(self, client):
            self.client = client

        async def get_positions(self, account_name=None, raise_on_degraded=False):
            calls.append((account_name, raise_on_degraded))
            if isinstance(positions, BaseException):
                if raise_on_degraded:
                    raise positions
                return []
            return positions

        async def flatten_position(self, account, instrument_id):
            pytest.fail("degraded or flat telemetry must not send a flatten")

    _FakeCrossTradeClient.instances = []
    monkeypatch.setattr(clear_orphan, "CrossTradeAuth", lambda: object())
    monkeypatch.setattr(clear_orphan, "CrossTradeClient", _FakeCrossTradeClient)
    monkeypatch.setattr(clear_orphan, "CrossTradeTrader", _Trader)
    return calls


def _install_raw_position_response(monkeypatch, body):
    paths = []
    closed_clients = []

    async def _get(client, path):
        paths.append(path)
        return body

    async def _close(client):
        closed_clients.append(client)

    monkeypatch.setattr(clear_orphan, "CrossTradeAuth", lambda: object())
    monkeypatch.setattr(clear_orphan.CrossTradeClient, "get", _get)
    monkeypatch.setattr(clear_orphan.CrossTradeClient, "close", _close)
    return paths, closed_clients


def test_strategy_clear_fails_loud_on_degraded_position_read(monkeypatch, capsys):
    paths, closed_clients = _install_raw_position_response(
        monkeypatch,
        {"positions": [], "count": 0, "success": False, "error": "upstream unavailable"},
    )
    clear_calls = []
    monkeypatch.setattr(
        clear_orphan,
        "load_strategy",
        lambda strategy_id: {
            "id": strategy_id,
            "orphan_quarantined_at": "2026-07-14T12:00:00Z",
            "current_position": 1,
            "broker_account": "SimRalph-1",
            "instrument_id": "MES.v.0",
            "winner_name": "test winner",
        },
    )
    monkeypatch.setattr(
        clear_orphan,
        "clear_in_db",
        lambda strategy_id: clear_calls.append(strategy_id),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["clear_orphan", "--strategy-id", "341", "--confirm"],
    )

    with pytest.raises(CrossTradeAPIError, match="failed /positions response"):
        asyncio.run(clear_orphan.main())

    assert paths == ["/positions"]
    assert clear_calls == []
    assert len(closed_clients) == 1
    assert "Broker confirms FLAT" not in capsys.readouterr().out


def test_strategy_clear_accepts_confirmed_empty_position_list(monkeypatch, capsys):
    calls = _install_position_reader(monkeypatch, [])
    monkeypatch.setattr(
        clear_orphan,
        "load_strategy",
        lambda strategy_id: {
            "id": strategy_id,
            "orphan_quarantined_at": "2026-07-14T12:00:00Z",
            "current_position": 1,
            "broker_account": "SimRalph-1",
            "instrument_id": "MES.v.0",
            "winner_name": "test winner",
        },
    )
    monkeypatch.setattr(
        clear_orphan,
        "clear_in_db",
        lambda strategy_id: pytest.fail("dry-run must not clear quarantine"),
    )
    monkeypatch.setattr(sys, "argv", ["clear_orphan", "--strategy-id", "341"])

    assert asyncio.run(clear_orphan.main()) == 0

    assert calls == [("SimRalph-1", True)]
    assert all(client.closed for client in _FakeCrossTradeClient.instances)
    assert "Broker confirms FLAT" in capsys.readouterr().out


def test_unmatched_flatten_fails_loud_on_degraded_position_read(monkeypatch, capsys):
    degraded = CrossTradeAPIError("degraded /positions response")
    calls = _install_position_reader(monkeypatch, degraded)

    with pytest.raises(CrossTradeAPIError, match="degraded /positions response"):
        asyncio.run(clear_orphan.flatten_unmatched("Mirror-1", "QM", confirm=True))

    assert calls == [("Mirror-1", True)]
    assert all(client.closed for client in _FakeCrossTradeClient.instances)
    output = capsys.readouterr().out
    assert "Broker shows NO open position" not in output
    assert "Nothing to flatten" not in output
    assert "Flatten sent" not in output


def test_unmatched_flatten_accepts_confirmed_empty_position_list(monkeypatch, capsys):
    calls = _install_position_reader(monkeypatch, [])

    assert asyncio.run(clear_orphan.flatten_unmatched("Mirror-1", "QM", confirm=True)) == 0

    assert calls == [("Mirror-1", True)]
    assert all(client.closed for client in _FakeCrossTradeClient.instances)
    output = capsys.readouterr().out
    assert "Broker shows NO open position" in output
    assert "Nothing to flatten" in output
