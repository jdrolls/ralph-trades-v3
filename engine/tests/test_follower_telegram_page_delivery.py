from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import src.config as config_module
import src.live.executor as executor_module
from src.live.executor import StrategyExecutor


def _executor() -> StrategyExecutor:
    ex = object.__new__(StrategyExecutor)
    ex._strategy_names = {7: 'Strategy <script "x">'}
    ex._record_rejection_event = MagicMock()
    ex._describe_follower_working_orders = AsyncMock(return_value='STOP id=<123> & TP')
    return ex


def _strategy():
    return SimpleNamespace(
        id=9,
        strategy_type_id=7,
        broker_account_name='SimCT <master>',
        instrument_id='NQ.v.0',
        live_instrument_id='NQ <SEP26>',
    )


def _settings(monkeypatch):
    monkeypatch.setattr(config_module, 'get_settings', lambda: SimpleNamespace(
        telegram_bot_token='do-not-log-token', telegram_chat_id='chat',
    ))


@pytest.mark.asyncio
async def test_follower_page_escapes_fields_and_retries_until_telegram_accepts(monkeypatch):
    _settings(monkeypatch)
    fire = MagicMock()
    monkeypatch.setattr(executor_module, 'record_fire', fire)
    ex = _executor()
    sends = [False, True]
    ex._send_telegram = AsyncMock(side_effect=lambda *_args: sends.pop(0))
    monkeypatch.setattr(executor_module.asyncio, 'sleep', AsyncMock())

    await ex._notify_follower_divergence(_strategy(), 'A<&"', 0, -1)

    assert ex._send_telegram.await_count == 2
    message = ex._send_telegram.await_args_list[0].args[0]
    assert 'Strategy &lt;script &quot;x&quot;&gt;' in message
    assert 'SimCT &lt;master&gt;' in message
    assert 'A&lt;&amp;&quot;' in message
    assert 'NQ &lt;SEP26&gt;' in message
    assert 'STOP id=&lt;123&gt; &amp; TP' in message
    assert fire.call_args.kwargs['severity'] == 'CRITICAL'
    assert fire.call_args.kwargs['delivered'] is True
    assert ex._record_rejection_event.call_args.kwargs['action_taken'] == 'telegram_delivered'


@pytest.mark.asyncio
async def test_follower_page_audits_failure_and_logs_no_exception_text(monkeypatch, caplog):
    _settings(monkeypatch)
    fire = MagicMock()
    monkeypatch.setattr(executor_module, 'record_fire', fire)
    ex = _executor()
    ex._send_telegram = AsyncMock(side_effect=httpx.ConnectError('secret-token-url'))
    monkeypatch.setattr(executor_module.asyncio, 'sleep', AsyncMock())

    with caplog.at_level(logging.WARNING):
        await ex._notify_follower_divergence(_strategy(), 'funded-account', 0, 1)

    assert ex._send_telegram.await_count == 3
    assert fire.call_args.kwargs['severity'] == 'CRITICAL'
    assert fire.call_args.kwargs['delivered'] is False
    assert ex._record_rejection_event.call_args.kwargs['action_taken'] == 'telegram_delivery_failed'
    assert 'secret-token-url' not in caplog.text
    assert 'ConnectError' in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('status,payload,expected', [
    (500, {'ok': True}, False),
    (200, {'ok': False}, False),
    (200, {'ok': True}, True),
])
async def test_shared_safety_transport_requires_http_and_telegram_success(monkeypatch, status, payload, expected):
    _settings(monkeypatch)
    response = MagicMock()
    response.status_code = status
    response.raise_for_status.side_effect = httpx.HTTPStatusError(
        'status', request=MagicMock(), response=MagicMock()
    ) if status >= 400 else None
    response.json.return_value = payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, *_args, **_kwargs):
            return response

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **_kwargs: Client())
    assert await _executor()._send_telegram('msg') is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('payload,expected', [
    ({'ok': False}, False),
    ({'ok': True}, True),
])
async def test_shared_safety_transport_requires_telegram_success(monkeypatch, payload, expected):
    _settings(monkeypatch)
    response = MagicMock()
    response.json.return_value = payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, *_args, **_kwargs):
            return response

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **_kwargs: Client())
    assert await _executor()._send_telegram('safety page') is expected


@pytest.mark.asyncio
async def test_deferred_auto_flatten_page_says_no_close_was_sent(monkeypatch):
    _settings(monkeypatch)
    fire = MagicMock()
    monkeypatch.setattr(executor_module, 'record_fire', fire)
    ex = _executor()
    ex._send_telegram = AsyncMock(return_value=True)

    await ex._notify_auto_flatten(
        _strategy(), 'A<&', 1, 'follower_close_deferred_native_proof_unavailable',
    )

    message = ex._send_telegram.await_args.args[0]
    assert 'CRITICAL — Follower Close Deferred' in message
    assert 'no close order sent' in message
    assert 'A&lt;&amp;' in message
    assert 'Auto-Flatten Triggered' not in message
    assert fire.call_args.kwargs['delivered'] is True
