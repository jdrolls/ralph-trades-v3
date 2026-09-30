"""Strict CrossTrade evidence must never cross account identity boundaries."""
import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from src.crosstrade.client import CrossTradeAPIError
from src.crosstrade.trading import CrossTradeTrader, PositionInfo


def _trader(*, positions=None, orders=None, executions=None):
    class Client:
        get_positions = AsyncMock(return_value=positions or [])
        get_orders = AsyncMock(return_value=orders or [])
        get_executions = AsyncMock(return_value=executions or [])

    return CrossTradeTrader(Client())


def test_positions_and_orders_normalize_case_and_surrounding_whitespace():
    trader = _trader(
        positions=[{"account": "  SIMRALPH-4 ", "instrument": "MES JUN26",
                    "marketPosition": "Long", "quantity": 1}],
        orders=[{"account": " simralph-4 ", "id": "o-1"}],
    )
    assert len(asyncio.run(trader.get_positions("SimRalph-4", raise_on_degraded=True))) == 1
    assert asyncio.run(trader.get_orders("SimRalph-4", raise_on_degraded=True)) == [
        {"account": " simralph-4 ", "id": "o-1"}
    ]


def test_strict_position_side_whitespace_is_validated_and_signed_consistently():
    trader = _trader(positions=[{
        "account": "SimRalph-4", "instrument": "NQ DEC26",
        "marketPosition": " Short ", "quantity": 1,
    }])
    positions = asyncio.run(trader.get_positions("SimRalph-4", raise_on_degraded=True))
    assert len(positions) == 1
    assert positions[0].net_pos == -1


@pytest.mark.parametrize("method", ["get_positions", "get_orders"])
def test_strict_unfiltered_rows_without_account_fail_closed(method):
    trader = _trader(
        positions=[{"instrument": "MES JUN26", "marketPosition": "Long", "quantity": 1}],
        orders=[{"id": "o-1"}],
    )
    with pytest.raises(CrossTradeAPIError, match="omitted account"):
        asyncio.run(getattr(trader, method)("SimRalph-4", raise_on_degraded=True))


@pytest.mark.parametrize("method, rows", [
    ("get_positions", [{"account": "OtherAcct", "instrument": "MES JUN26",
                        "marketPosition": "Long", "quantity": 1}]),
    ("get_orders", [{"account": "OtherAcct", "id": "o-1"}]),
])
def test_strict_account_route_rejects_contradictory_identity(method, rows):
    trader = _trader(positions=rows, orders=rows)
    with pytest.raises(CrossTradeAPIError, match="another account"):
        asyncio.run(getattr(trader, method)("SimRalph-4", raise_on_degraded=True))


@pytest.mark.parametrize("method", ["get_positions", "get_orders"])
def test_strict_account_route_rejects_blank_identity(method):
    trader = _trader(
        positions=[{"account": "  ", "instrument": "MES JUN26",
                    "marketPosition": "Long", "quantity": 1}],
        orders=[{"account": "  ", "id": "o-1"}],
    )
    with pytest.raises(CrossTradeAPIError, match="omitted account"):
        asyncio.run(getattr(trader, method)("SimRalph-4", raise_on_degraded=True))


@pytest.mark.parametrize(
    "position,match",
    [
        ({"marketPosition": "sideways", "quantity": 1}, "unknown marketPosition"),
        ({"marketPosition": "", "quantity": 1}, "unknown marketPosition"),
        ({"marketPosition": "Long", "quantity": 0}, "invalid quantity"),
        ({"marketPosition": "Short", "quantity": -1}, "invalid quantity"),
        ({"marketPosition": "Long", "quantity": 1.0}, "invalid quantity"),
        ({"marketPosition": "Long", "quantity": True}, "invalid quantity"),
        ({"marketPosition": "Long", "quantity": None}, "invalid quantity"),
    ],
)
def test_strict_account_positions_reject_unknown_side_and_nonpositive_or_invalid_quantity(position, match):
    row = {
        "account": "SimRalph-4", "instrument": "NQ DEC26",
        "marketPosition": "Long", "quantity": 1,
        **position,
    }
    trader = _trader(positions=[row])
    with pytest.raises(CrossTradeAPIError, match=match):
        asyncio.run(trader.get_positions("SimRalph-4", raise_on_degraded=True))


def test_strict_account_reads_forward_exact_account_to_client():
    calls = []

    class Client:
        async def get_positions(self, account=None, *, raise_on_degraded=False):
            calls.append(("positions", account, raise_on_degraded))
            return [{"account": "SimRalph-4", "instrument": "MES JUN26",
                     "marketPosition": "Long", "quantity": 1}]

        async def get_orders(self, account=None, *, raise_on_degraded=False):
            calls.append(("orders", account, raise_on_degraded))
            return [{"account": "SimRalph-4", "id": "o-1"}]

    trader = CrossTradeTrader(Client())
    assert asyncio.run(trader.get_positions(" SimRalph-4 ", raise_on_degraded=True))
    assert asyncio.run(trader.get_orders(" SimRalph-4 ", raise_on_degraded=True))
    assert calls == [
        ("positions", "SimRalph-4", True),
        ("orders", "SimRalph-4", True),
    ]


@pytest.mark.parametrize("method", ["get_positions", "get_orders"])
def test_nonstrict_account_reads_keep_legacy_local_filtering(method):
    trader = _trader(
        positions=[{"account": "OtherAcct", "instrument": "MES JUN26",
                    "marketPosition": "Long", "quantity": 1}],
        orders=[{"account": "OtherAcct", "id": "o-1"}],
    )
    result = asyncio.run(getattr(trader, method)("SimRalph-4"))
    assert result == []


def test_strict_scoped_execution_rejects_blank_present_account():
    trader = _trader(executions=[{"account": "  ", "id": "fill-1"}])
    with pytest.raises(CrossTradeAPIError):
        asyncio.run(trader.get_executions("SimRalph-4", raise_on_degraded=True))


def test_direct_flatten_senders_do_not_emit_closeposition_inside_send_safety_buffer(monkeypatch, caplog):
    class Client:
        send_webhook = AsyncMock(return_value={"ok": True})

    client = Client()
    trader = CrossTradeTrader(client)
    # The product may still be tradable, but a webhook accepted in the final
    # buffer could be processed after close and cancel protective OCO legs.
    monkeypatch.setattr("src.live.session.instrument_market_open", lambda *_: True)
    monkeypatch.setattr("src.live.session.cme_exit_send_safe", lambda *_: False)

    with caplog.at_level(logging.CRITICAL, logger="src.crosstrade.trading"):
        assert asyncio.run(trader.flatten_position("SimRalph-4", "MES.v.0")) is False
    assert trader._last_flatten_refused_before_send is True
    trader.get_positions = AsyncMock(return_value=[
        PositionInfo("SimRalph-4", "MES SEP26", 1, 5000.0, 0.0)
    ])
    result = asyncio.run(trader.flatten_account("SimRalph-4"))
    assert result["ok"] is False
    assert result["failed"] == 1
    assert "preserve OCO" in result["error"]
    assert "flatten_suppressed_exit_send_cutoff_preserving_oco" in caplog.text
    client.send_webhook.assert_not_awaited()


def test_shared_flatten_senders_refuse_grain_maintenance_gap(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.live.session import cme_exit_send_safe as real_send_safe

    client = type("Client", (), {"send_webhook": AsyncMock(return_value={"ok": True})})()
    trader = CrossTradeTrader(client)
    grain_halt = datetime(2026, 7, 15, 18, 30, tzinfo=ZoneInfo("America/New_York"))
    # Keep the actual product policy under test while pinning the trader's wall
    # clock input to the grain's 14:20–20:00 ET closed segment.
    monkeypatch.setattr(
        "src.live.session.cme_exit_send_safe",
        lambda _instrument, _now: real_send_safe("ZS SEP26", grain_halt),
    )

    assert asyncio.run(trader.flatten_position("SimRalph-4", "ZS.v.0")) is False
    assert trader._last_flatten_refused_before_send is True

    trader.get_positions = AsyncMock(return_value=[
        PositionInfo("SimRalph-4", "ZS SEP26", 1, 1200.0, 0.0)
    ])
    account_result = asyncio.run(trader.flatten_account("SimRalph-4"))
    assert account_result["ok"] is False
    assert account_result["failed"] == 1
    assert "preserve OCO" in account_result["error"]
    client.send_webhook.assert_not_awaited()
