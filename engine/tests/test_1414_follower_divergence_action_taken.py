"""Issue #1414 invariant: every recorded follower divergence has non-empty action_taken."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import src.config as config_module
import src.live._alert_dedup as alert_dedup_module
from src.live.executor import StrategyExecutor


ACCOUNT = "APEX2573690000060"


def _settings(**overrides):
    values = {
        "ralph_auto_flatten_follower_divergence": False,
        "telegram_bot_token": "token",
        "telegram_chat_id": "chat",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _strategy():
    return SimpleNamespace(
        id=1414,
        broker_account_name="SimCT-Apex-1",
        live_instrument_id="NQ SEP26",
        instrument_id="NQ.v.0",
        strategy_type_id=1414,
    )


def _executor():
    executor = object.__new__(StrategyExecutor)
    executor._record_rejection_event = MagicMock()
    executor._notify_follower_divergence = AsyncMock()
    return executor


def _enable_divergence(monkeypatch):
    monkeypatch.setattr(config_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(alert_dedup_module, "should_fire", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_non_naked_divergence_stamps_action_taken(monkeypatch):
    _enable_divergence(monkeypatch)
    executor = _executor()

    await executor._handle_follower_divergences(
        _strategy(), [(ACCOUNT, 1, 0)]
    )

    divergence_rows = [
        call.kwargs
        for call in executor._record_rejection_event.call_args_list
        if call.kwargs["event_type"] == "follower_divergence"
    ]
    assert len(divergence_rows) == 1
    assert divergence_rows[0]["action_taken"] == "recorded_no_remediation"


@pytest.mark.asyncio
async def test_naked_divergence_pages_and_does_not_double_record(monkeypatch):
    _enable_divergence(monkeypatch)
    executor = _executor()
    strategy = _strategy()

    await executor._handle_follower_divergences(strategy, [(ACCOUNT, 0, -1)])
    await asyncio.sleep(0)

    executor._notify_follower_divergence.assert_awaited_once_with(
        strategy, ACCOUNT, 0, -1
    )
    assert not [
        call for call in executor._record_rejection_event.call_args_list
        if call.kwargs["event_type"] == "follower_divergence"
    ]


@pytest.mark.asyncio
async def test_action_taken_never_empty_on_recorded_divergence(monkeypatch):
    """#1414 ISC: both divergence branches record a non-empty action_taken."""
    _enable_divergence(monkeypatch)
    executor = _executor()
    executor.__dict__.pop("_notify_follower_divergence")
    executor._strategy_names = {1414: "issue-1414-test"}
    executor._describe_follower_working_orders = AsyncMock(return_value="STOP working")

    class FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, _url, json):
            assert json["chat_id"] == "chat"
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"ok": True},
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: FakeHttpClient())
    strategy = _strategy()
    await executor._handle_follower_divergences(strategy, [(ACCOUNT, 1, 0)])
    await executor._handle_follower_divergences(strategy, [(ACCOUNT, 0, -1)])
    await asyncio.sleep(0)

    divergence_rows = [
        call.kwargs
        for call in executor._record_rejection_event.call_args_list
        if call.kwargs["event_type"] == "follower_divergence"
    ]
    assert len(divergence_rows) == 2
    assert all(row["action_taken"] for row in divergence_rows)
