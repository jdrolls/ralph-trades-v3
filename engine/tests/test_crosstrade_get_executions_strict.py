"""Strict session-close execution reads use the supported account-scoped route."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeAPIError, CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader


def test_strict_account_execution_read_uses_escaped_native_route() -> None:
    client = CrossTradeClient(CrossTradeAuth())
    requested: list[str] = []

    async def fake_get(path: str):
        requested.append(path)
        return {"success": True, "executions": []}

    client.get = fake_get
    assert asyncio.run(client.get_executions("Sim/Ralph 4", raise_on_degraded=True)) == []
    assert requested == ["/accounts/Sim%2FRalph%204/executions?lookbackTime=900"]


def test_strict_execution_read_rejects_degraded_envelope() -> None:
    client = CrossTradeClient(CrossTradeAuth())

    async def fake_get(_path: str):
        return {"success": False, "executions": []}

    client.get = fake_get
    with pytest.raises(CrossTradeAPIError):
        asyncio.run(client.get_executions("SimRalph-4", raise_on_degraded=True))


def test_strict_trader_accepts_path_scoped_row_without_account() -> None:
    client = CrossTradeClient(CrossTradeAuth())
    client.get_executions = AsyncMock(return_value=[{"id": "fill-1", "price": 1.0}])
    trader = CrossTradeTrader(client)

    assert asyncio.run(trader.get_executions("SimRalph-4", raise_on_degraded=True)) == [
        {"id": "fill-1", "price": 1.0}
    ]


def test_strict_trader_rejects_explicit_cross_account_row() -> None:
    client = CrossTradeClient(CrossTradeAuth())
    client.get_executions = AsyncMock(return_value=[{"account": "SimRalph-5"}])
    trader = CrossTradeTrader(client)

    with pytest.raises(CrossTradeAPIError):
        asyncio.run(trader.get_executions("SimRalph-4", raise_on_degraded=True))
