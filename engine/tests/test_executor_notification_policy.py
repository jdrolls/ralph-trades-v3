"""Issue #800: executor notification policy regression tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

pytest.importorskip("ib_async")

import src.live.executor as ex_mod  # noqa: E402
from src.config import Settings  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def _trade_strategy() -> SimpleNamespace:
    return SimpleNamespace(
        id=17,
        broker_account_name="SimCT-Apex-1",
        sim_account_id=4,
        strategy_type_id="trend",
        winner_name="Alpha",
        live_instrument_id=None,
        instrument_id="ES.v.0",
        tick_size=0.25,
    )


def _settings(*, mode="digest", threshold=600) -> SimpleNamespace:
    return SimpleNamespace(
        ralph_trade_notify=mode,
        ralph_ibkr_stuck_recovery_threshold_seconds=threshold,
        telegram_bot_token="token",
        telegram_chat_id="chat",
    )


@pytest.mark.parametrize("mode", ["digest", "off"])
@pytest.mark.asyncio
async def test_trade_notification_non_realtime_preserves_data_path_without_page(mode):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._strategy_names = {"trend": "Trend"}
    strategy = _trade_strategy()
    client = AsyncMock()

    with patch("src.config.get_settings", return_value=_settings(mode=mode)), patch(
        "httpx.AsyncClient", return_value=client
    ):
        await ex._notify_trade(
            strategy,
            {"action": "Buy"},
            quantity=1,
            tp_ticks=20,
            sl_ticks=10,
            order_status="Accepted",
        )

    client.assert_not_called()


@pytest.mark.asyncio
async def test_trade_notification_realtime_keeps_legacy_page():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._strategy_names = {"trend": "Trend"}
    strategy = _trade_strategy()
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock()

    with patch("src.config.get_settings", return_value=_settings(mode="realtime")), patch(
        "httpx.AsyncClient", return_value=client
    ):
        await ex._notify_trade(
            strategy,
            {"action": "Buy"},
            quantity=1,
            tp_ticks=20,
            sl_ticks=10,
            order_status="Accepted",
        )

    client.post.assert_awaited_once()
    assert "Ralph Trade Executed" in client.post.await_args.kwargs["json"]["text"]


def test_trade_notification_config_defaults_and_rejects_unknown_mode(monkeypatch):
    monkeypatch.delenv("RALPH_TRADE_NOTIFY", raising=False)
    assert Settings(_env_file=None).ralph_trade_notify == "digest"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ralph_trade_notify="sometimes")


def _feed_executor() -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._ibkr_alert_sent = False
    ex._ibkr_stuck_detected_at = None
    ex._notify_ibkr_stuck = AsyncMock()
    ex._notify_ibkr_recovered = AsyncMock()
    ex.md_feed = SimpleNamespace(
        seconds_since_last_connect=MagicMock(return_value=86_400),
        consecutive_connect_failures=MagicMock(return_value=1),
    )
    return ex


@pytest.mark.asyncio
async def test_ibkr_auto_recovery_inside_threshold_is_log_only(monkeypatch):
    ex = _feed_executor()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        ex_mod, "_time_mod", SimpleNamespace(monotonic=lambda: clock.now)
    )

    with patch("src.config.get_settings", return_value=_settings(threshold=600)):
        # A huge last-connect age does not bypass the observed-episode grace.
        await ex._check_ibkr_stuck_state()
        clock.now = 699.0
        await ex._check_ibkr_stuck_state()
        ex.md_feed.seconds_since_last_connect.return_value = 5
        ex.md_feed.consecutive_connect_failures.return_value = 0
        clock.now = 700.0
        await ex._check_ibkr_stuck_state()

    ex._notify_ibkr_stuck.assert_not_awaited()
    ex._notify_ibkr_recovered.assert_not_awaited()
    assert ex._ibkr_stuck_detected_at is None
    assert ex._ibkr_alert_sent is False


@pytest.mark.asyncio
async def test_ibkr_sustained_stuck_pages_once_and_recovery_pages(monkeypatch):
    ex = _feed_executor()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        ex_mod, "_time_mod", SimpleNamespace(monotonic=lambda: clock.now)
    )

    with patch("src.config.get_settings", return_value=_settings(threshold=600)):
        await ex._check_ibkr_stuck_state()
        clock.now = 700.0
        await ex._check_ibkr_stuck_state()
        clock.now = 730.0
        await ex._check_ibkr_stuck_state()
        ex.md_feed.seconds_since_last_connect.return_value = 5
        ex.md_feed.consecutive_connect_failures.return_value = 0
        clock.now = 731.0
        await ex._check_ibkr_stuck_state()

    ex._notify_ibkr_stuck.assert_awaited_once_with(86_400, 1)
    ex._notify_ibkr_recovered.assert_awaited_once()
    assert ex._ibkr_stuck_detected_at is None
