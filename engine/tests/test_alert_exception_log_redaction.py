from __future__ import annotations

import asyncio
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

import src.live._alert_dedup as alert_dedup
import src.live.executor as executor_module
from src.live.executor import StrategyExecutor


SECRET_URL = "https://api.telegram.org/bot123456:VERY_SECRET/sendMessage"


@pytest.mark.asyncio
async def test_recovery_page_logs_only_exception_type_and_keeps_critical_failed_audit(
    monkeypatch, caplog,
):
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat"),
    )
    monkeypatch.setattr(alert_dedup, "has_fired_once", AsyncMock(return_value=False))
    fire = MagicMock()
    monkeypatch.setattr(executor_module, "record_fire", fire)
    strategy = SimpleNamespace(id=2026, broker_account_name="<SimRalph & 4>")
    ex = object.__new__(StrategyExecutor)
    ex._orphan_alert_subject = lambda _strategy: "strategy-2026"
    ex._send_telegram = AsyncMock(side_effect=RuntimeError(SECRET_URL))

    with caplog.at_level(logging.CRITICAL):
        await ex._notify_recovery_suppressed(
            strategy, "<NQ.v.0>", "<manual & verification>",
        )

    assert SECRET_URL not in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    fire.assert_called_once()
    assert fire.call_args.kwargs["severity"] == "CRITICAL"
    assert fire.call_args.kwargs["delivered"] is False
    msg = ex._send_telegram.call_args.args[0]
    assert "&lt;SimRalph &amp; 4&gt;" in msg
    assert "&lt;NQ.v.0&gt;" in msg
    assert "&lt;manual &amp; verification&gt;" in msg
    assert "<manual" not in msg


@pytest.mark.asyncio
async def test_recovery_page_attempts_delivery_when_dedup_read_fails(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat"),
    )
    monkeypatch.setattr(
        alert_dedup, "has_fired_once", AsyncMock(side_effect=RuntimeError(SECRET_URL)),
    )
    recorded = AsyncMock()
    monkeypatch.setattr(alert_dedup, "record_fired_once", recorded)
    fire = MagicMock()
    monkeypatch.setattr(executor_module, "record_fire", fire)
    ex = object.__new__(StrategyExecutor)
    ex._orphan_alert_subject = lambda _strategy: "strategy-2026"
    ex._send_telegram = AsyncMock(return_value=True)

    with caplog.at_level(logging.CRITICAL):
        await ex._notify_recovery_suppressed(
            SimpleNamespace(id=2026, broker_account_name="SimRalph-4"),
            "NQ.v.0", "manual verification required",
        )

    assert SECRET_URL not in caplog.text
    assert "orphan_recovery_page_dedup_read_failed" in caplog.text
    ex._send_telegram.assert_awaited_once()
    fire.assert_called_once()
    assert fire.call_args.kwargs["delivered"] is True
    recorded.assert_awaited_once_with("orphan_recovery_suppressed", "strategy-2026")


@pytest.mark.asyncio
async def test_recovery_page_delivery_failure_does_not_consume_dedup(monkeypatch):
    monkeypatch.setattr(
        "src.config.get_settings",
        lambda: SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat"),
    )
    monkeypatch.setattr(alert_dedup, "has_fired_once", AsyncMock(return_value=False))
    recorded = AsyncMock()
    monkeypatch.setattr(alert_dedup, "record_fired_once", recorded)
    monkeypatch.setattr(executor_module, "record_fire", MagicMock())
    ex = object.__new__(StrategyExecutor)
    ex._orphan_alert_subject = lambda _strategy: "strategy-2026"
    ex._send_telegram = AsyncMock(return_value=False)

    await ex._notify_recovery_suppressed(
        SimpleNamespace(id=2026, broker_account_name="SimRalph-4"),
        "NQ.v.0", "manual verification required",
    )

    ex._send_telegram.assert_awaited_once()
    recorded.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_cross_close_task_logs_only_exception_type(monkeypatch, caplog):
    ex = object.__new__(StrategyExecutor)
    ex._session_flatten_cross_close_alerted_dates = {17: date(2026, 9, 28)}
    ex._notify_flatten_cross_close_blocked = AsyncMock(
        side_effect=RuntimeError(SECRET_URL),
    )
    strategy = SimpleNamespace(id=17)

    with caplog.at_level(logging.ERROR):
        ex._schedule_session_cross_close_alert(strategy, "NQ.v.0", date(2026, 9, 28))
        await asyncio.gather(*tuple(ex._session_cross_close_alert_tasks))

    assert SECRET_URL not in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert 17 not in ex._session_flatten_cross_close_alerted_dates
