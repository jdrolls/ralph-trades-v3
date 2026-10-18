"""Issue #2201: sustained CrossTrade REST outage detection pages once, observes only.

The real `CrossTradeClient._request` is driven through `httpx.MockTransport` (no
network) with a fake monotonic clock. The executor-side notifier is exercised for
real with `_send_telegram`, `_alert_dedup`, and the `alert_fires` INSERT stubbed, so
the tests pin the whole path: detector -> detached callback -> gate -> send -> row.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.crosstrade import transport_health as th
from src.crosstrade.client import CrossTradeAPIError, CrossTradeClient
from src.live import _alert_audit

POSITIONS_UNAVAILABLE = "crosstrade:unavailable:/positions"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Auth:
    base_url = "https://ct.invalid/v1/api"
    webhook_url = None

    async def get_token(self) -> str:
        return "test-token"


class _Responder:
    """Mutable MockTransport handler: `.status` default, `.by_path` overrides."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.by_path: dict[str, int] = {}
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        endpoint = request.url.path.rsplit("/api", 1)[-1]
        status = self.by_path.get(endpoint, self.status)
        if status == 200:
            return httpx.Response(
                200,
                json={"positions": [], "accounts": [], "count": 0, "success": True},
            )
        return httpx.Response(status, json={"error": "x"})


def _client(responder, clock, on_event=None) -> CrossTradeClient:
    client = CrossTradeClient(_Auth(), on_transport_health_event=on_event)
    client._transport_health.monitor = th.TransportHealthMonitor(clock=clock)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(responder))

    async def _no_rate_limit() -> None:
        return None

    client._rate_limit = _no_rate_limit
    return client


async def _drain() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def _fail_n(client, clock, n: int, step_s: float) -> None:
    for _ in range(n):
        clock.now += step_s
        with pytest.raises(CrossTradeAPIError):
            await client.get_positions()
    await _drain()


async def _succeed_n(client, clock, n: int, step_s: float) -> None:
    for _ in range(n):
        clock.now += step_s
        assert await client.get_positions() == []
    await _drain()


@pytest.fixture
def executor_notifier(monkeypatch):
    """Real executor notifier with transport, dedup and DB write stubbed."""
    pytest.importorskip("ib_async")
    from src.live.executor import StrategyExecutor

    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "all")
    rows: list[dict] = []

    async def _insert(row: dict) -> None:
        rows.append(row)

    monkeypatch.setattr(_alert_audit, "_insert", _insert)
    _alert_audit._pending.clear()
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._send_telegram = AsyncMock(return_value=True)
    ack = AsyncMock(return_value=None)
    should_fire = AsyncMock(return_value=True)
    with patch("src.live._alert_dedup.should_fire", should_fire), \
            patch("src.live._alert_dedup.acknowledge", ack):
        yield SimpleNamespace(ex=ex, rows=rows, ack=ack, should_fire=should_fire)
    _alert_audit._pending.clear()


# (1) sustained 401s -> exactly one CRITICAL fire + one alert_fires row
async def test_sustained_401_fires_one_critical_auth_alert(executor_notifier):
    n = executor_notifier
    clock = _Clock()
    client = _client(_Responder(401), clock, n.ex._notify_crosstrade_transport_health)

    await _fail_n(client, clock, 40, step_s=30.0)  # 20 minutes of 401s
    await _drain()

    assert n.ex._send_telegram.await_count == 1
    msg = n.ex._send_telegram.await_args.args[0]
    assert n.ex._send_telegram.await_args.kwargs["severity"] == "CRITICAL"
    assert "check CrossTrade API key" in msg
    assert len(n.rows) == 1
    row = n.rows[0]
    assert row["alert_type"] == "crosstrade_transport_outage"
    assert row["subject_id"] == "crosstrade:auth:/positions"
    assert row["severity"] == "CRITICAL"
    assert row["delivery_action"] == "immediate"
    assert row["delivered"] is True
    # dedup is keyed on the same per-template subject the row carries
    assert n.should_fire.await_args.args[:2] == (
        "crosstrade_transport_outage", "crosstrade:auth:/positions",
    )


# (2) sustained 408s -> one fire, "unavailable" wording
async def test_sustained_408_fires_one_unavailable_alert(executor_notifier):
    n = executor_notifier
    clock = _Clock()
    client = _client(_Responder(408), clock, n.ex._notify_crosstrade_transport_health)

    await _fail_n(client, clock, 600, step_s=1.0)  # ~once a second for 10 minutes

    assert n.ex._send_telegram.await_count == 1
    msg = n.ex._send_telegram.await_args.args[0]
    assert "NT host/CrossTrade add-on unreachable — positions unverifiable" in msg
    assert "check CrossTrade API key" not in msg
    assert [r["subject_id"] for r in n.rows] == [POSITIONS_UNAVAILABLE]


# (3) a single isolated 408 followed by success -> no fire
async def test_isolated_408_then_success_does_not_fire():
    clock = _Clock()
    callback = AsyncMock()
    responder = _Responder(408)
    client = _client(responder, clock, callback)

    await _fail_n(client, clock, 1, step_s=1.0)
    responder.status = 200
    clock.now += 1000.0
    assert await client.get_positions() == []
    await _drain()

    callback.assert_not_awaited()
    assert client._transport_health.monitor._episodes == {}


async def test_many_fast_failures_under_duration_floor_do_not_fire():
    clock = _Clock()
    callback = AsyncMock()
    responder = _Responder(503)
    client = _client(responder, clock, callback)
    # 5xx retries sleep 2s/4s; keep the test instant without touching semantics.
    with patch("src.crosstrade.client.asyncio.sleep", AsyncMock()):
        await _fail_n(client, clock, 50, step_s=1.0)  # 150 attempts, < 300s span
    callback.assert_not_awaited()


# Partial outage: /positions 408 continuously while /accounts answers 200
async def test_partial_outage_other_endpoint_success_does_not_mask_it(executor_notifier):
    n = executor_notifier
    clock = _Clock()
    responder = _Responder(200)
    responder.by_path["/positions"] = 408
    client = _client(responder, clock, n.ex._notify_crosstrade_transport_health)

    for second in range(0, 20 * 60, 2):  # 20 minutes, /positions every 2s
        clock.now += 2.0
        with pytest.raises(CrossTradeAPIError):
            await client.get_positions()
        if second % 240 == 0:  # /accounts succeeds roughly every 4 minutes
            assert await client.get_accounts() == []
    await _drain()

    assert n.ex._send_telegram.await_count == 1
    assert [r["subject_id"] for r in n.rows] == [POSITIONS_UNAVAILABLE]


# (4) debounced recovery after an alerted episode -> one CRITICAL recovery, reset
async def test_debounced_recovery_pages_once_at_critical_and_resets(executor_notifier):
    n = executor_notifier
    clock = _Clock()
    responder = _Responder(408)
    client = _client(responder, clock, n.ex._notify_crosstrade_transport_health)

    await _fail_n(client, clock, 20, step_s=30.0)
    assert n.ex._send_telegram.await_count == 1

    responder.status = 200
    # Two successes, even after the quiet period, are not yet a recovery.
    await _succeed_n(client, clock, 1, step_s=61.0)
    await _succeed_n(client, clock, 1, step_s=1.0)
    assert n.ex._send_telegram.await_count == 1
    # Third consecutive success, >= 60s since the last failure -> recovered.
    await _succeed_n(client, clock, 1, step_s=1.0)
    # Further successes are quiet.
    await _succeed_n(client, clock, 5, step_s=1.0)

    assert n.ex._send_telegram.await_count == 2
    recovery_msg = n.ex._send_telegram.await_args.args[0]
    assert n.ex._send_telegram.await_args.kwargs["severity"] == "CRITICAL"
    assert "recovered" in recovery_msg
    n.ack.assert_awaited_once_with("crosstrade_transport_outage", POSITIONS_UNAVAILABLE)
    assert [r["alert_type"] for r in n.rows] == [
        "crosstrade_transport_outage", "crosstrade_transport_recovered",
    ]
    assert n.rows[1]["severity"] == "CRITICAL"
    assert n.rows[1]["outcome"] == _alert_audit.OUTCOME_LIFECYCLE_RESOLVED

    # Reset: a fresh short blip does not re-page, a fresh sustained outage does.
    responder.status = 408
    await _fail_n(client, clock, 3, step_s=1.0)
    assert n.ex._send_telegram.await_count == 2
    await _fail_n(client, clock, 20, step_s=30.0)
    assert n.ex._send_telegram.await_count == 3


async def test_quick_successes_inside_quiet_window_do_not_recover():
    clock = _Clock()
    callback = AsyncMock()
    responder = _Responder(408)
    client = _client(responder, clock, callback)
    await _fail_n(client, clock, 20, step_s=30.0)
    assert callback.await_count == 1
    responder.status = 200
    await _succeed_n(client, clock, 10, step_s=1.0)  # 10 successes, only 10s quiet
    assert callback.await_count == 1
    await _succeed_n(client, clock, 1, step_s=60.0)
    assert callback.await_count == 2
    assert callback.await_args.args[0].event == th.EVENT_RECOVERED


# Flap: sustained, one success, failures again -> no recovery, no re-page
async def test_flap_neither_recovers_nor_repages(executor_notifier):
    n = executor_notifier
    clock = _Clock()
    responder = _Responder(408)
    client = _client(responder, clock, n.ex._notify_crosstrade_transport_health)

    await _fail_n(client, clock, 20, step_s=30.0)
    assert n.ex._send_telegram.await_count == 1
    for _ in range(3):
        responder.status = 200
        await _succeed_n(client, clock, 1, step_s=120.0)
        responder.status = 408
        await _fail_n(client, clock, 20, step_s=30.0)

    assert n.ex._send_telegram.await_count == 1
    assert [r["alert_type"] for r in n.rows] == ["crosstrade_transport_outage"]
    n.ack.assert_not_awaited()


async def test_dedup_suppressed_outage_still_writes_a_drop_row(executor_notifier):
    n = executor_notifier
    event = th.TransportHealthEvent(
        event=th.EVENT_OUTAGE, kind=th.KIND_AUTH, failures=10,
        duration_s=400.0, last_detail="status=401 path=/positions",
        template="/positions",
    )
    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        await n.ex._notify_crosstrade_transport_health(event)
    await _drain()
    n.ex._send_telegram.assert_not_awaited()
    assert len(n.rows) == 1
    assert n.rows[0]["delivery_action"] == "drop"
    assert n.rows[0]["delivered"] is False


async def test_telegram_mode_off_suppresses_send_but_records(executor_notifier, monkeypatch):
    n = executor_notifier
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "off")
    event = th.TransportHealthEvent(
        event=th.EVENT_OUTAGE, kind=th.KIND_UNAVAILABLE, failures=10,
        duration_s=400.0, last_detail="status=408 path=/positions",
        template="/positions",
    )
    await n.ex._notify_crosstrade_transport_health(event)
    await _drain()
    n.ex._send_telegram.assert_not_awaited()
    assert len(n.rows) == 1 and n.rows[0]["delivery_action"] == "drop"


async def test_recovery_is_delivered_in_critical_only_mode(executor_notifier, monkeypatch):
    n = executor_notifier
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "critical")
    event = th.TransportHealthEvent(
        event=th.EVENT_RECOVERED, kind=th.KIND_UNAVAILABLE, failures=30,
        duration_s=900.0, last_detail="status=200 path=/positions",
        alerted_kinds=(th.KIND_UNAVAILABLE,), template="/positions",
    )
    await n.ex._notify_crosstrade_transport_health(event)
    await _drain()
    n.ex._send_telegram.assert_awaited_once()
    assert n.rows[0]["delivered"] is True


# (5) the detector raising internally never reaches the client call
async def test_detector_errors_do_not_propagate_to_the_client_call():
    clock = _Clock()
    responder = _Responder(408)
    client = _client(responder, clock, AsyncMock())

    def _boom(*_a, **_k):
        raise RuntimeError("detector exploded")

    client._transport_health.monitor.record_failure = _boom
    client._transport_health.monitor.record_success = _boom

    with pytest.raises(CrossTradeAPIError) as exc_info:
        await client.get_positions()
    assert str(exc_info.value) == "CrossTrade API error 408 for GET /positions"

    responder.status = 200
    assert await client.get_positions() == []

    # Even a client whose reporter attribute itself is broken keeps working.
    client._transport_health = object()
    assert await client.get_positions() == []


async def test_callback_errors_are_contained_in_the_detached_task():
    clock = _Clock()
    callback = AsyncMock(side_effect=RuntimeError("telegram blew up"))
    client = _client(_Responder(401), clock, callback)

    await _fail_n(client, clock, 15, step_s=30.0)
    await _drain()
    callback.assert_awaited_once()
    assert not client._transport_health._tasks


async def test_connect_timeout_still_propagates_unchanged_and_is_observed():
    clock = _Clock()

    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    client = _client(_timeout, clock, AsyncMock())
    with pytest.raises(httpx.ConnectTimeout):
        await client.get_positions()
    ep = client._transport_health.monitor._episodes["/positions"]
    assert ep.kinds[th.KIND_UNAVAILABLE].count == 1


async def test_neutral_status_neither_counts_nor_resets():
    clock = _Clock()
    responder = _Responder(408)
    client = _client(responder, clock, AsyncMock())
    await _fail_n(client, clock, 3, step_s=1.0)
    responder.status = 404
    await _fail_n(client, clock, 2, step_s=1.0)
    ep = client._transport_health.monitor._episodes["/positions"]
    assert ep.kinds[th.KIND_UNAVAILABLE].count == 3


# --- monitor unit tests (pure, no client) ----------------------------------


def test_kind_switch_401_then_408_pages_each_kind_once():
    clock = _Clock()
    mon = th.TransportHealthMonitor(clock=clock)
    events = []
    for _ in range(30):
        clock.now += 30.0
        events.append(mon.record_failure(th.KIND_AUTH, "/positions", "401"))
    for _ in range(30):
        clock.now += 30.0
        events.append(mon.record_failure(th.KIND_UNAVAILABLE, "/positions", "408"))
    fired = [e.kind for e in events if e is not None]
    assert fired == [th.KIND_AUTH, th.KIND_UNAVAILABLE]
    clock.now += 61.0
    results = [mon.record_success("/positions") for _ in range(3)]
    rec = results[-1]
    assert results[:2] == [None, None]
    assert rec is not None and rec.event == th.EVENT_RECOVERED
    assert rec.alerted_kinds == (th.KIND_AUTH, th.KIND_UNAVAILABLE)
    assert mon.record_success("/positions") is None


def test_sparse_failures_separated_by_idle_gaps_never_page():
    clock = _Clock()
    mon = th.TransportHealthMonitor(clock=clock)
    for _ in range(50):
        clock.now += th.CT_OUTAGE_STALE_GAP_S + 1.0
        assert mon.record_failure(th.KIND_UNAVAILABLE, "/positions", "408") is None


def test_path_template_collapses_ids_and_query():
    assert th.path_template("/positions") == "/positions"
    assert th.path_template("/accounts/SimCT-Apex-4/positions") == "/accounts/{a}/positions"
    assert th.path_template("/accounts/Sim%2FX%201/orders") == "/accounts/{a}/orders"
    assert th.path_template(
        "/accounts/APEX-1/executions?lookbackTime=900"
    ) == "/accounts/{a}/executions"
    assert th.path_template("/executions?account=APEX-1") == "/executions"
    assert th.path_template("/orders/abc123/status") == "/orders/{id}/status"
    assert th.path_template("/orders") == "/orders"
    assert th.path_template("/accounts") == "/accounts"


def test_template_map_is_bounded():
    clock = _Clock()
    mon = th.TransportHealthMonitor(clock=clock, max_templates=4)
    for i in range(50):
        mon.record_failure(th.KIND_UNAVAILABLE, f"/weird{i}", "408")
    assert len(mon._episodes) <= 5  # cap + one overflow bucket


def test_classify_status():
    assert th.classify_status(401) == th.KIND_AUTH
    assert th.classify_status(403) == th.KIND_AUTH
    assert th.classify_status(408) == th.KIND_UNAVAILABLE
    assert th.classify_status(502) == th.KIND_UNAVAILABLE
    assert th.classify_status(404) is None
    assert th.classify_status(429) is None


async def test_dedup_store_error_fails_toward_paging(executor_notifier):
    """Cato #2201 r3: a dedup-store error during an outage must still page + audit."""
    n = executor_notifier
    event = th.TransportHealthEvent(
        event=th.EVENT_OUTAGE, kind=th.KIND_UNAVAILABLE, failures=12,
        duration_s=420.0, last_detail="ReadTimeout path=/positions",
        template="/positions",
    )
    with patch("src.live._alert_dedup.should_fire", AsyncMock(side_effect=RuntimeError("db down"))):
        await n.ex._notify_crosstrade_transport_health(event)
    await _drain()
    n.ex._send_telegram.assert_awaited_once()
    assert len(n.rows) == 1
    assert n.rows[0]["delivery_action"] == "immediate"


async def test_ack_error_still_sends_recovery(executor_notifier):
    n = executor_notifier
    event = th.TransportHealthEvent(
        event=th.EVENT_RECOVERED, kind=th.KIND_UNAVAILABLE, failures=12,
        duration_s=900.0, last_detail="status=200 path=/positions",
        template="/positions", alerted_kinds=(th.KIND_UNAVAILABLE,),
    )
    with patch("src.live._alert_dedup.acknowledge", AsyncMock(side_effect=RuntimeError("db down"))):
        await n.ex._notify_crosstrade_transport_health(event)
    await _drain()
    n.ex._send_telegram.assert_awaited_once()
    assert len(n.rows) == 1
