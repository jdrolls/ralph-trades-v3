"""Tests for issue #575: naked-bracket emergency response.

When a CrossTrade bracket entry FILLS but the protective TP/SL never become
trackable Working orders (`bracket_ids_not_found` — the gold seat-243 incident),
the executor must page the operator IMMEDIATELY (collapse the ~12-min
reconcile-detection gap) and, when ralph_auto_flatten_on_naked_bracket is on,
emergency-flatten the naked position. The ambiguous case (the CT REST /orders
query itself failed) pages but must NEVER auto-flatten a possibly-bracketed
real position.

Pollution-immune: builds a MagicMock stub and calls the unbound StrategyExecutor
methods directly (mirrors tests/test_658_sl_reject_flatten.py). No real __init__,
no shared-module mocking at import time.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helper factories
# ---------------------------------------------------------------------------

def _make_strategy(
    broker_account_name="APEX2573690000056", strategy_type_id=7, sid=243,
    tp_ticks=139, sl_ticks=63,
):
    s = MagicMock()
    s.id = sid
    s.broker_account_name = broker_account_name
    s.strategy_type_id = strategy_type_id
    s.live_instrument_id = "GC.v.0"
    s.instrument_id = "GC"
    s.winner_name = "donchian_breakout"
    s.current_position = 1
    s.follower_accounts = []
    # Production LiveStrategy rows hydrate this durable safety flag as a bool.
    # An unset MagicMock attribute is truthy, which would make the response
    # path treat the fixture as already quarantined and skip the flatten.
    s.orphan_recovery_suppressed = False
    # Real dict so int(parameters.get("tp_ticks", 0) or 0) works (a MagicMock
    # would raise in int()). Bracket-intent = both tick counts positive.
    s.parameters = {"tp_ticks": tp_ticks, "sl_ticks": sl_ticks}
    return s


def _make_stub(flatten_return=True):
    """Minimal StrategyExecutor stub for unit-testing the #575 response path."""
    stub = MagicMock()
    stub._strategy_names = {7: "donchian_breakout"}
    stub._flatten_pending = set()
    stub._naked_bracket_tasks = set()
    stub._flatten_with_verify = AsyncMock(return_value=flatten_return)
    stub._notify_naked_bracket = AsyncMock()
    return stub


def _fake_settings(auto_flatten=False, token="tok", chat="chat"):
    return SimpleNamespace(
        ralph_auto_flatten_on_naked_bracket=auto_flatten,
        telegram_bot_token=token,
        telegram_chat_id=chat,
    )


# ---------------------------------------------------------------------------
# _naked_bracket_response — confirmed-naked path
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_confirmed_naked_flag_on_dispatches_flatten(caplog):
    """confirmed_naked + flag ON → immediate page + flatten dispatched."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=True)

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        with caplog.at_level(logging.ERROR, logger="src.live.executor"):
            await StrategyExecutor._naked_bracket_response(
                stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
            )

    # Immediate page fired (DISPATCHING label).
    stub._notify_naked_bracket.assert_awaited()
    first_call = stub._notify_naked_bracket.await_args_list[0]
    assert first_call.args[4] == "DISPATCHING"
    # Flatten was dispatched once on the naked instrument.
    stub._flatten_with_verify.assert_awaited_once_with(strategy, "GC.v.0")
    assert any("naked_bracket_flatten_triggered" in r.message for r in caplog.records)
    assert any("naked_bracket_flatten_success" in r.message for r in caplog.records)
    # Pending cleared after.
    assert strategy.id not in stub._flatten_pending


@pytest.mark.asyncio
async def test_confirmed_naked_flag_off_alerts_only(caplog):
    """confirmed_naked + flag OFF → page (DISABLED), NO flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=False)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
        )

    stub._notify_naked_bracket.assert_awaited_once()
    label = stub._notify_naked_bracket.await_args.args[4]
    assert "DISABLED" in label
    stub._flatten_with_verify.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_path_never_flattens_even_with_flag_on():
    """confirmed_naked=False (CT REST query failed) → page only, NEVER flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, "GC.v.0", "CT REST /orders query failed", confirmed_naked=False,
        )

    stub._notify_naked_bracket.assert_awaited_once()
    label = stub._notify_naked_bracket.await_args.args[4]
    assert "N/A" in label  # unconfirmed → never auto-flatten
    stub._flatten_with_verify.assert_not_awaited()


@pytest.mark.asyncio
async def test_flatten_pending_guard_set_during_flatten():
    """strategy.id is in _flatten_pending DURING flatten, cleared after."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    pending_states = []

    async def fake_flatten(s, instr):
        pending_states.append(strategy.id in stub._flatten_pending)
        return True

    stub = _make_stub()
    stub._flatten_with_verify = fake_flatten

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        await StrategyExecutor._naked_bracket_response(
            stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
        )

    assert pending_states == [True]
    assert strategy.id not in stub._flatten_pending


@pytest.mark.asyncio
async def test_flatten_failure_sends_second_escalation(caplog):
    """flatten returns False → second page with FAILED label."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=False)

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        with caplog.at_level(logging.ERROR, logger="src.live.executor"):
            await StrategyExecutor._naked_bracket_response(
                stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
            )

    assert any("naked_bracket_flatten_failed" in r.message for r in caplog.records)
    # Two pages: DISPATCHING, then FAILED.
    assert stub._notify_naked_bracket.await_count == 2
    assert "FAILED" in stub._notify_naked_bracket.await_args_list[1].args[4]


@pytest.mark.asyncio
async def test_flatten_exception_caught_and_escalated(caplog):
    """flatten raises → caught (no propagation), pending cleared, FAILED page sent."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    stub._flatten_with_verify = AsyncMock(side_effect=RuntimeError("CT lost"))

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        with caplog.at_level(logging.ERROR, logger="src.live.executor"):
            await StrategyExecutor._naked_bracket_response(
                stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
            )

    assert any("naked_bracket_flatten_exception" in r.message for r in caplog.records)
    assert strategy.id not in stub._flatten_pending
    assert "FAILED" in stub._notify_naked_bracket.await_args_list[-1].args[4]


@pytest.mark.asyncio
async def test_initial_notify_failure_does_not_block_flatten(caplog):
    """An immediate-page exception must not abort the subsequent flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub(flatten_return=True)
    # First notify raises, but flatten must still run.
    stub._notify_naked_bracket = AsyncMock(side_effect=RuntimeError("Telegram down"))

    with patch("src.config.get_settings", return_value=_fake_settings(auto_flatten=True)):
        with caplog.at_level(logging.WARNING, logger="src.live.executor"):
            await StrategyExecutor._naked_bracket_response(
                stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
            )

    assert any("naked_bracket_notify_failed" in r.message for r in caplog.records)
    stub._flatten_with_verify.assert_awaited_once()


# ---------------------------------------------------------------------------
# _handle_naked_bracket — scheduling
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handle_schedules_task_with_strong_ref():
    """_handle_naked_bracket schedules the response and strong-refs the task."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    stub._naked_bracket_response = AsyncMock()

    StrategyExecutor._handle_naked_bracket(
        stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
    )
    # A task was registered in the strong-ref set.
    assert len(stub._naked_bracket_tasks) == 1
    # Let the scheduled task run and self-remove via the done-callback. The
    # done-callback is scheduled with loop.call_soon, so it fires on a LATER
    # loop cycle than task completion — yield twice.
    import asyncio
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    stub._naked_bracket_response.assert_awaited_once_with(
        strategy, "GC.v.0", "no working orders", True,
    )
    assert len(stub._naked_bracket_tasks) == 0


def test_handle_no_running_loop_does_not_raise(caplog):
    """No running loop (sync context) → logs schedule-failed, never raises."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()

    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        # Called from a plain sync test (no running event loop) → create_task raises
        # RuntimeError, which the helper catches.
        StrategyExecutor._handle_naked_bracket(
            stub, strategy, "GC.v.0", "no working orders", confirmed_naked=True,
        )

    assert any("naked_bracket_schedule_failed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _notify_naked_bracket — suppression + guards
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_notify_suppressed_for_forward_test():
    """SimRalph-* forward-test seats suppress the Telegram page."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(broker_account_name="SimRalph-GC-1")
    stub = _make_stub()

    with patch("httpx.AsyncClient") as mock_client:
        await StrategyExecutor._notify_naked_bracket(
            stub, strategy, "GC.v.0", "no working orders",
            confirmed_naked=True, flatten_label="DISPATCHING",
        )
    mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_notify_missing_token_returns_early():
    """Missing telegram token → no HTTP attempt."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()

    with patch("src.config.get_settings", return_value=_fake_settings(token="")):
        with patch("httpx.AsyncClient") as mock_client:
            await StrategyExecutor._notify_naked_bracket(
                stub, strategy, "GC.v.0", "no working orders",
                confirmed_naked=True, flatten_label="DISPATCHING",
            )
    mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_forced_safety_page_checks_telegram_ok(monkeypatch):
    """Forced naked-seat page bypasses bench suppression but audits Telegram rejection."""
    import src.live.executor as executor_mod
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(broker_account_name="SimRalph-GC-1")
    stub = _make_stub()
    response = MagicMock()
    response.json.return_value = {"ok": False, "description": "chat unavailable"}
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=client)
    http_context.__aexit__ = AsyncMock(return_value=False)
    record = MagicMock()
    monkeypatch.setattr(executor_mod, "record_fire", record)

    with patch("src.config.get_settings", return_value=_fake_settings()), patch(
        "httpx.AsyncClient", return_value=http_context,
    ):
        await StrategyExecutor._notify_naked_bracket(
            stub, strategy, "GC.v.0", "closeposition not sent; protective stop absent",
            confirmed_naked=True,
            flatten_label="NOT SENT — manual flatten required NOW",
            force_safety_page=True,
        )

    response.raise_for_status.assert_called_once()
    assert record.call_args.kwargs["delivered"] is False


# ---------------------------------------------------------------------------
# _try_save_bracket_order_ids — naked-detection gate (Forge HIGH: missing STOP)
# ---------------------------------------------------------------------------

def _ct_orders_stub(strategy, orders):
    """Stub for _try_save_bracket_order_ids: ct_trader.get_orders + handlers."""
    stub = MagicMock()
    stub.ct_trader = MagicMock()
    stub.ct_trader.get_orders = AsyncMock(return_value=orders)
    stub._handle_naked_bracket = MagicMock()
    return stub


def _order(otype, oid, instrument="GC SEP25"):
    return {"instrument": instrument, "orderType": otype, "orderId": oid}


@pytest.mark.asyncio
async def test_try_save_tp_without_stop_is_naked():
    """Forge HIGH: a TP limit but NO Working STOP → confirmed naked (loss-side)."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _ct_orders_stub(strategy, [_order("limit", "tp-123")])  # TP only, no stop

    with patch("asyncio.sleep", new=AsyncMock()):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub._handle_naked_bracket.assert_called_once()
    assert stub._handle_naked_bracket.call_args.kwargs["confirmed_naked"] is True
    assert "orphan TP" in stub._handle_naked_bracket.call_args.kwargs["reason"]


@pytest.mark.asyncio
async def test_try_save_no_orders_is_naked():
    """Both legs missing (the live_positions 4192 incident) → confirmed naked."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _ct_orders_stub(strategy, [])  # nothing

    with patch("asyncio.sleep", new=AsyncMock()):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub._handle_naked_bracket.assert_called_once()
    assert stub._handle_naked_bracket.call_args.kwargs["confirmed_naked"] is True


@pytest.mark.asyncio
async def test_try_save_stop_present_not_naked():
    """A Working STOP exists (even with no TP) → protected, NOT naked, saves."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _ct_orders_stub(strategy, [_order("stop", "sl-456")])  # SL only

    with patch("asyncio.sleep", new=AsyncMock()), \
         patch("src.live.executor.get_db", MagicMock()):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub._handle_naked_bracket.assert_not_called()


@pytest.mark.asyncio
async def test_try_save_full_bracket_saves_not_naked():
    """Both TP and SL present → saved, no escalation."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _ct_orders_stub(strategy, [_order("limit", "tp-1"), _order("stop", "sl-2")])

    with patch("asyncio.sleep", new=AsyncMock()), \
         patch("src.live.executor.get_db", MagicMock()):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub._handle_naked_bracket.assert_not_called()


@pytest.mark.asyncio
async def test_try_save_no_bracket_strategy_early_returns():
    """sl_ticks=0 (market-only / signal_close) → early-return, never polls or pages."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy(sl_ticks=0)  # no protective bracket by design
    stub = _ct_orders_stub(strategy, [])

    await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub.ct_trader.get_orders.assert_not_awaited()   # skipped the poll entirely
    stub._handle_naked_bracket.assert_not_called()   # not naked — expected stopless


@pytest.mark.asyncio
async def test_try_save_query_failure_is_ambiguous_not_flatten():
    """CT REST query raises → ambiguous page (confirmed_naked=False), never flatten."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _ct_orders_stub(strategy, [])
    stub.ct_trader.get_orders = AsyncMock(side_effect=RuntimeError("CT REST down"))

    with patch("asyncio.sleep", new=AsyncMock()):
        await StrategyExecutor._try_save_bracket_order_ids(stub, strategy, "ACCT")

    stub._handle_naked_bracket.assert_called_once()
    assert stub._handle_naked_bracket.call_args.kwargs["confirmed_naked"] is False


@pytest.mark.asyncio
async def test_notify_confirmed_vs_unconfirmed_headline():
    """Headline distinguishes confirmed-naked from unconfirmed-bracket."""
    from src.live.executor import StrategyExecutor

    strategy = _make_strategy()
    stub = _make_stub()
    sent = {}

    class _FakeResp:
        pass

    class _FakeClient:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def post(self, url, json=None):
            sent["text"] = json["text"]
            return _FakeResp()

    with patch("src.config.get_settings", return_value=_fake_settings()):
        with patch("httpx.AsyncClient", _FakeClient):
            await StrategyExecutor._notify_naked_bracket(
                stub, strategy, "GC.v.0", "no working orders",
                confirmed_naked=True, flatten_label="DISPATCHING",
            )
            assert "Naked Position" in sent["text"]
            await StrategyExecutor._notify_naked_bracket(
                stub, strategy, "GC.v.0", "query failed",
                confirmed_naked=False, flatten_label="N/A",
            )
            assert "Bracket Unconfirmed" in sent["text"]
