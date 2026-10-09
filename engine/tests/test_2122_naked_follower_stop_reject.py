"""#2122: page on a NAKED copy follower + detect sim-master fill divergence.

Incident shape (2026-10-08, NG NOV26): copy masters SimCT-Apex-4 /
SimCT-Bulenox-4 filled long at 3.261 on stale sim data while the real followers
APEX2573690000066 / BX103090-11 filled at 3.119 — 142 ticks lower at NG's
0.001 tick, more than the 106-tick SL. The copied stop at 3.155 sat ABOVE the
follower market, both brokers rejected it (one order named ``External``, no
``native_reason``), and the followers sat long with no stop for ~28 minutes.
Nothing paged.

These tests pin:
  * the pure divergence math / classification,
  * the bounded follower-state lookup (root equality, no order-name filter,
    forward-only, statement timeout),
  * the per-follower watcher's decisions (naked page needs a follower fill;
    divergence alert levels; entry_suspect mark; dedup; never raises),
  * the dispatch spawn (one watcher per follower, crosstrade only).

A disposable-Postgres variant runs the real SQL when
``RALPH_2122_TEST_DATABASE_URL`` points at a local throwaway database.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("ib_async")

# Hard per-test ceiling when pytest-timeout is installed (no test should wait).
pytestmark = pytest.mark.timeout(30)

import src.live.executor as executor_mod  # noqa: E402
from src.live.executor import (  # noqa: E402
    StrategyExecutor,
    _classify_copy_fill_divergence,
    _copy_fill_gap_ticks,
    _format_copy_fill_divergence_alert,
    _format_naked_follower_alert,
)

SINCE = datetime(2026, 10, 8, 16, 19, 15)  # naive UTC, pre-send clock
MASTER_OPENED = datetime(2026, 10, 8, 16, 19, 16)
FOLLOWER = "BX103090-11"


def _strategy(**overrides) -> SimpleNamespace:
    base = dict(
        id=1326,
        winner_name="NG long",
        strategy_type_id="donchian",
        instrument_id="NG.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Bulenox-4",
        follower_accounts=[FOLLOWER],
        tick_size=0.001,
        parameters={"sl_ticks": 106, "tp_ticks": 200},
        current_position=1,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _ng_state(*, fill=True, reject=True, master=True, follower_price=3.119,
              entry_qty=2, protected=False, protected_qty=None):
    if protected_qty is None:
        protected_qty = entry_qty if protected else 0
    return {
        "follower_entry_qty": entry_qty,
        "protected_qty": protected_qty,
        "protective_stop_working": protected,
        "follower_fill": (
            {
                "price": follower_price,
                "quantity": 2,
                "nt_time": datetime(2026, 10, 8, 16, 19, 17, tzinfo=timezone.utc),
                "order_id": "f-1",
                "instrument": "NG NOV26",
            }
            if fill
            else None
        ),
        "rejected_stop": (
            {
                "order_id": "f-stop-1",
                "order_action": "Sell",
                "order_type": "StopMarket",
                "order_name": "External",
                "stop_price": 3.155,
                "nt_time": datetime(2026, 10, 8, 16, 19, 18, tzinfo=timezone.utc),
                "native_reason": None,
                "instrument": "NG NOV26",
            }
            if reject
            else None
        ),
        "master_position": (
            {"id": 22595, "avg_entry_price": 3.261, "opened_at": MASTER_OPENED}
            if master
            else None
        ),
    }


def _executor(states, *, warn_ticks=20.0, crit_frac=0.5) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex._strategy_names = {"donchian": "Donchian"}
    seq = list(states)

    def _lookup(*_args, **_kwargs):
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    ex._lookup_copy_follower_state = MagicMock(side_effect=_lookup)
    ex._notify_copy_follower_alert = AsyncMock(return_value="delivered")
    ex._mark_copy_divergence_suspect = MagicMock(return_value=None)
    ex._copy_follower_settings = MagicMock(return_value=(warn_ticks, crit_frac))
    return ex


_REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch):
    """No test may wait on wall time or a worker thread (Sol: a sandboxed run
    stalled). ``asyncio.sleep`` only yields; ``asyncio.to_thread`` runs inline.
    The real 2s/90s constants stay, so the watcher runs its true 45 polls."""
    sleeps: list[float] = []

    async def _fake_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        await _REAL_SLEEP(0)

    async def _inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    return sleeps


async def _run(ex, strategy=None, sl_ticks=106, action="Buy"):
    await StrategyExecutor._watch_copy_follower_protection(
        ex, strategy or _strategy(), "NG.v.0", action, SINCE, FOLLOWER, "4242", sl_ticks,
    )


def _alerts(ex):
    return [c.args for c in ex._notify_copy_follower_alert.await_args_list]


# ---------------------------------------------------------------------------
# Pure math
# ---------------------------------------------------------------------------


def test_gap_ticks_reproduces_the_ng_incident():
    abs_ticks, adverse = _copy_fill_gap_ticks(3.261, 3.119, "Buy", 0.001)
    assert abs_ticks == pytest.approx(142.0)
    assert adverse == pytest.approx(142.0)


def test_gap_ticks_sign_follows_the_stop_side():
    # Short: follower filled HIGHER than master => copied stop closer to market.
    abs_ticks, adverse = _copy_fill_gap_ticks(100.0, 100.5, "Sell", 0.25)
    assert (abs_ticks, adverse) == (pytest.approx(2.0), pytest.approx(2.0))
    # Long, follower filled HIGHER (favourable for the stop): adverse negative.
    abs_ticks, adverse = _copy_fill_gap_ticks(100.0, 100.5, "Buy", 0.25)
    assert (abs_ticks, adverse) == (pytest.approx(2.0), pytest.approx(-2.0))


@pytest.mark.parametrize("bad", [(0.0, 3.1, "Buy", 0.001), (3.2, None, "Buy", 0.001),
                                 (3.2, 3.1, "Buy", 0.0), (3.2, 3.1, "Flat", 0.001),
                                 (float("nan"), 3.1, "Buy", 0.001)])
def test_gap_ticks_rejects_unusable_inputs(bad):
    assert _copy_fill_gap_ticks(*bad) is None


@pytest.mark.parametrize(
    "abs_ticks,adverse,sl,expected",
    [
        (142, 142, 106, "critical"),   # NG incident: stop is through the market
        (60, 60, 106, "critical"),     # >= 50% of SL
        (30, -30, 106, "warning"),     # big gap, but favourable to the stop
        (25, 25, 106, "warning"),      # past warn, under half the SL
        (5, 5, 106, None),             # ordinary slippage
        (20, 20, 106, None),           # threshold is strictly greater-than
        (30, 30, 0, "warning"),        # no SL dispatched -> no critical rule
        (3, 3, 4, None),               # tiny absolute gap never pages critical
    ],
)
def test_classify_divergence(abs_ticks, adverse, sl, expected):
    assert _classify_copy_fill_divergence(abs_ticks, adverse, sl, 20.0, 0.5) == expected


def test_naked_message_names_everything_the_operator_needs():
    msg = _format_naked_follower_alert(
        follower_account=FOLLOWER, master_account="SimCT-Bulenox-4", strategy_id=1326,
        strategy_name="Donchian", instrument="NG.v.0", action="Buy",
        follower_fill=3.119, master_fill=3.261, stop_price=3.155, reason=None,
        order_name="External", tick_size=0.001,
    )
    for needle in (FOLLOWER, "SimCT-Bulenox-4", "1326", "NG.v.0", "3.119", "3.261",
                   "3.155", "NAKED", "flatten manually", "142"):
        assert needle in msg, needle
    assert "no reason text" in msg


def test_divergence_message_escapes_html():
    msg = _format_copy_fill_divergence_alert(
        level="warning", follower_account="<x>", master_account="SimCT-A",
        strategy_id=1, strategy_name="S", instrument="ES.v.0", action="Buy",
        follower_fill=5000.0, master_fill=5006.0, abs_ticks=24.0, adverse_ticks=24.0,
        sl_ticks=100,
    )
    assert "&lt;x&gt;" in msg and "<x>" not in msg


# ---------------------------------------------------------------------------
# Watcher decisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ng_incident_pages_naked_follower_and_critical_divergence():
    ex = _executor([_ng_state()])
    await _run(ex)

    alerts = _alerts(ex)
    types = {a[1] for a in alerts}
    assert types == {"copy_follower_naked", "copy_fill_divergence"}
    naked = next(a for a in alerts if a[1] == "copy_follower_naked")
    assert naked[3] == executor_mod.SEVERITY_CRITICAL
    assert naked[2] == f"1326:{FOLLOWER}:4242"   # dedup subject = (seat, follower, position)
    assert "NAKED" in naked[4] and "3.155" in naked[4]
    div = next(a for a in alerts if a[1] == "copy_fill_divergence")
    assert div[3] == executor_mod.SEVERITY_CRITICAL
    assert "142" in div[4]
    ex._mark_copy_divergence_suspect.assert_called_once_with(1326, 22595)


@pytest.mark.asyncio
async def test_reject_without_follower_fill_does_not_page():
    ex = _executor([_ng_state(fill=False)])
    await _run(ex)
    assert _alerts(ex) == []
    ex._mark_copy_divergence_suspect.assert_not_called()


@pytest.mark.asyncio
async def test_lookup_returning_no_reject_for_other_root_does_not_page_naked():
    # The root filter lives in SQL (pinned below); a reject on another root
    # therefore never surfaces here, leaving only the divergence evaluation.
    ex = _executor([_ng_state(reject=False, follower_price=3.258)])
    await _run(ex)
    assert _alerts(ex) == []   # 3-tick gap: nothing to say


@pytest.mark.asyncio
async def test_small_gap_with_no_reject_is_silent_and_unmarked():
    ex = _executor([_ng_state(reject=False, follower_price=3.255)])
    await _run(ex)
    assert _alerts(ex) == []
    ex._mark_copy_divergence_suspect.assert_not_called()


@pytest.mark.asyncio
async def test_warning_divergence_marks_suspect_without_naked_page():
    ex = _executor([_ng_state(reject=False, follower_price=3.236)])  # 25 ticks
    await _run(ex)
    alerts = _alerts(ex)
    assert [a[1] for a in alerts] == ["copy_fill_divergence"]
    assert alerts[0][3] == executor_mod.SEVERITY_WARNING
    ex._mark_copy_divergence_suspect.assert_called_once_with(1326, 22595)


@pytest.mark.asyncio
async def test_follower_fill_outside_pairing_window_skips_divergence():
    state = _ng_state(reject=False)
    state["master_position"]["opened_at"] = MASTER_OPENED + timedelta(seconds=30)
    ex = _executor([state])
    await _run(ex)
    assert _alerts(ex) == []


@pytest.mark.asyncio
async def test_naked_page_fires_before_master_booking_and_divergence_follows():
    first = _ng_state(master=False)
    ex = _executor([first, _ng_state()])
    await _run(ex)
    alerts = _alerts(ex)
    assert [a[1] for a in alerts] == ["copy_follower_naked", "copy_fill_divergence"]
    assert "not yet booked" in alerts[0][4]


@pytest.mark.asyncio
async def test_each_alert_fires_once_per_watcher():
    ex = _executor([_ng_state(), _ng_state(), _ng_state()])
    await _run(ex)
    assert sorted(a[1] for a in _alerts(ex)) == ["copy_fill_divergence", "copy_follower_naked"]


@pytest.mark.asyncio
async def test_lookup_errors_never_escape_and_warn_once(caplog):
    ex = _executor([RuntimeError("db down")])
    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        await _run(ex)
    assert _alerts(ex) == []
    assert caplog.text.count("copy_follower_watch_lookup_error") == 1


@pytest.mark.asyncio
async def test_notify_exception_is_a_failed_attempt_and_never_escapes(caplog):
    ex = _executor([_ng_state()])
    ex._notify_copy_follower_alert = AsyncMock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        await _run(ex)   # must not raise
    assert "copy_follower_alert_send_error" in caplog.text
    # Both alerts retried to the bound, then given up loudly.
    assert ex._notify_copy_follower_alert.await_count == 2 * executor_mod._COPY_FOLLOWER_ALERT_MAX_ATTEMPTS
    assert caplog.text.count("copy_follower_alert_undelivered") == 2


# ---------------------------------------------------------------------------
# Sol HIGH: a failed send must not consume the CRITICAL page
# ---------------------------------------------------------------------------


def _naked_calls(ex):
    return [c for c in ex._notify_copy_follower_alert.await_args_list
            if c.args[1] == "copy_follower_naked"]


@pytest.mark.asyncio
async def test_failed_send_is_retried_on_next_poll_then_done():
    ex = _executor([_ng_state(master=False)])
    ex._notify_copy_follower_alert = AsyncMock(side_effect=["failed", "delivered"])
    await _run(ex)
    calls = _naked_calls(ex)
    assert len(calls) == 2
    # Dedup is consulted on the first attempt only: should_fire already
    # recorded the fire, so a second consult would silently drop the retry.
    assert [c.kwargs["check_dedup"] for c in calls] == [True, False]


def _attempt_clock(ex):
    """Watch-clock seconds (poll index * 2s) at which each notify happened."""
    polls: list[int] = []

    async def _notify(*_a, **_k):
        polls.append(ex._lookup_copy_follower_state.call_count)
        return "failed"

    ex._notify_copy_follower_alert = AsyncMock(side_effect=_notify)
    return lambda: [(p - 1) * executor_mod._COPY_FOLLOWER_WATCH_POLL_INTERVAL_S for p in polls]


@pytest.mark.asyncio
async def test_failed_sends_back_off_across_the_window_and_are_bounded():
    ex = _executor([_ng_state(master=False)])
    clock = _attempt_clock(ex)
    await _run(ex)
    # ~0s / 10s / 30s / 60s on the 2s poll grid: an outage of up to ~60s
    # still gets the page out; never more than 4 attempts.
    assert clock() == [0.0, 10.0, 30.0, 60.0]
    assert executor_mod._COPY_FOLLOWER_ALERT_MAX_ATTEMPTS == 4
    assert clock()[-1] < executor_mod._COPY_FOLLOWER_WATCH_WINDOW_S


@pytest.mark.asyncio
async def test_suppressed_send_is_final():
    ex = _executor([_ng_state(master=False)])
    ex._notify_copy_follower_alert = AsyncMock(return_value="suppressed")
    await _run(ex)
    assert len(_naked_calls(ex)) == 1


@pytest.mark.asyncio
async def test_suspect_mark_failure_never_blocks_alert_or_polling():
    # Sol round 6: a locked live_positions row (lock/statement timeout) or any
    # other mark error must not delay the divergence page or end the watch.
    first = _ng_state(master=True)
    later = _ng_state(master=True)
    ex = _executor([first, later])
    order: list[str] = []

    async def _notify(*args, **_k):
        order.append(f"alert:{args[1]}")
        return "delivered"

    def _mark(*_a):
        order.append("mark")
        raise TimeoutError("lock_timeout")

    ex._notify_copy_follower_alert = AsyncMock(side_effect=_notify)
    ex._mark_copy_divergence_suspect = MagicMock(side_effect=_mark)
    await _run(ex)
    # The page goes out BEFORE the mark is attempted, and the mark runs once.
    assert order.index("alert:copy_fill_divergence") < order.index("mark")
    assert order.count("mark") == 1
    # The watcher kept going: the naked page was still delivered.
    assert "alert:copy_follower_naked" in order


@pytest.mark.asyncio
async def test_suspect_mark_waits_for_the_first_send_attempt():
    ex = _executor([_ng_state(reject=False)])
    calls: list[str] = []
    ex._notify_copy_follower_alert = AsyncMock(
        side_effect=lambda *a, **k: calls.append("alert") or "delivered")
    ex._mark_copy_divergence_suspect = MagicMock(side_effect=lambda *a: calls.append("mark"))
    await _run(ex)
    assert calls == ["alert", "mark"]


def test_bounded_mark_sets_timeouts_and_swallows_errors(monkeypatch, caplog):
    db = _FakeDB([])
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    StrategyExecutor._mark_copy_divergence_suspect(ex, 1326, 22595)
    sqls = [c[0] for c in db.calls]
    assert "lock_timeout = '250ms'" in sqls[0]
    assert "statement_timeout = '500ms'" in sqls[1]
    assert "UPDATE live_positions SET entry_suspect = TRUE" in sqls[2]

    def _boom():
        raise RuntimeError("canceling statement due to lock timeout")
    monkeypatch.setattr(executor_mod, "get_db", _boom)
    with caplog.at_level(logging.WARNING, logger="src.live.executor"):
        StrategyExecutor._mark_copy_divergence_suspect(ex, 1326, 22595)   # must not raise
    assert "copy_fill_divergence_suspect_mark_failed" in caplog.text


@pytest.mark.asyncio
async def test_divergence_alert_is_retried_too():
    ex = _executor([_ng_state(reject=False)])
    ex._notify_copy_follower_alert = AsyncMock(side_effect=["failed", "delivered"])
    await _run(ex)
    calls = ex._notify_copy_follower_alert.await_args_list
    assert [c.args[1] for c in calls] == ["copy_fill_divergence"] * 2
    assert [c.kwargs["check_dedup"] for c in calls] == [True, False]
    ex._mark_copy_divergence_suspect.assert_called_once_with(1326, 22595)   # marked once, not per retry


# ---------------------------------------------------------------------------
# Sol MEDIUM: page NAKED only on CURRENT exposure without protection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_follower_that_looks_flat_still_pages():
    # Sol round 5: execution history cannot PROVE flat (truncated ledger, late
    # rows). With no stop cover the page fires even if the follower "exited".
    ex = _executor([_ng_state(entry_qty=2, master=False)])
    await _run(ex)
    calls = _naked_calls(ex)
    assert len(calls) == 1
    assert "LONG x2 (copied entry)" in calls[0].args[4]


@pytest.mark.asyncio
async def test_working_protective_stop_suppresses_naked_page(caplog):
    ex = _executor([_ng_state(protected=True, master=False)])
    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        await _run(ex)
    assert _naked_calls(ex) == []
    assert caplog.text.count("copy_follower_naked_suppressed") == 1


@pytest.mark.asyncio
async def test_partially_covering_stop_still_pages_and_says_so():
    # 2 copied, one copied stop rejected, a working 1-lot stop: 1 contract naked.
    ex = _executor([_ng_state(entry_qty=2, protected=False, protected_qty=1, master=False)])
    await _run(ex)
    calls = _naked_calls(ex)
    assert len(calls) == 1
    assert "LONG x2 (copied entry, only 1 covered by a working stop)" in calls[0].args[4]


@pytest.mark.parametrize(
    "entry,protected_qty,expected",
    [(2, 1, False), (2, 2, True), (2, 3, True), (1, 1, True), (2, 0, False),
     (0, 2, False),       # no measurable entry qty -> never "covered"
     (None, 5, False)],   # unknown entry qty never counts as covered
)
def test_lookup_protection_requires_full_cover(monkeypatch, entry, protected_qty, expected):
    fill = SimpleNamespace(price=3.119, quantity=2, nt_time=SINCE, order_id="f-1",
                           instrument="NG NOV26")
    reject = SimpleNamespace(order_id="s-1", order_action="Sell", order_type="StopMarket",
                             order_name="External", stop_price=3.155, nt_time=SINCE,
                             native_reason=None, instrument="NG NOV26")
    exposure = SimpleNamespace(follower_entry_qty=entry, protected_qty=protected_qty)
    db = _FakeDB([fill, reject, exposure, None])
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    state = StrategyExecutor._lookup_copy_follower_state(ex, FOLLOWER, "NG", "Buy", SINCE, 1326)
    assert state["protective_stop_working"] is expected
    assert state["protected_qty"] == protected_qty
    assert "follower_closed" not in state   # no flat-from-history suppression exists


@pytest.mark.asyncio
async def test_closed_master_still_drives_divergence():
    # The lookup no longer filters closed_at; a closed master row reaches the
    # watcher and the NG gap still alerts CRITICAL.
    state = _ng_state(reject=False)
    ex = _executor([state])
    await _run(ex)
    alerts = _alerts(ex)
    assert [a[1] for a in alerts] == ["copy_fill_divergence"]
    assert alerts[0][3] == executor_mod.SEVERITY_CRITICAL


def test_partfilled_is_live_not_terminal():
    assert "PartFilled" in executor_mod._COPY_FOLLOWER_STOP_LIVE_STATES
    assert "PartFilled" not in executor_mod._COPY_FOLLOWER_STOP_NOT_PROTECTING_STATES
    for terminal in ("Filled", "Cancelled", "Rejected"):
        assert terminal in executor_mod._COPY_FOLLOWER_STOP_NOT_PROTECTING_STATES
    # A pending cancel is conservatively "not protecting" (pages).
    assert "CancelPending" in executor_mod._COPY_FOLLOWER_STOP_NOT_PROTECTING_STATES


@pytest.mark.asyncio
async def test_protection_lost_later_in_window_still_pages():
    ex = _executor([_ng_state(protected=True, master=False), _ng_state(master=False)])
    await _run(ex)
    assert len(_naked_calls(ex)) == 1


# ---------------------------------------------------------------------------
# Alert transport: dedup + gate + record_fire
# ---------------------------------------------------------------------------


def _alert_executor(monkeypatch, *, token="t", chat="c", sent=True):
    import src.config as config_mod
    monkeypatch.setattr(config_mod, "get_settings",
                        lambda: SimpleNamespace(telegram_bot_token=token, telegram_chat_id=chat))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._send_telegram = AsyncMock(return_value=sent)
    return ex


@pytest.mark.asyncio
async def test_alert_sends_and_records_once(monkeypatch):
    fires = []
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: fires.append((a, k)))
    monkeypatch.setattr(executor_mod, "suppress_if_gated", lambda *a, **k: False)
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "should_fire", AsyncMock(return_value=True))
    ex = _alert_executor(monkeypatch)

    ok = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "1326:BX:4242",
        executor_mod.SEVERITY_CRITICAL, "msg",
    )

    assert ok == "delivered"
    ex._send_telegram.assert_awaited_once_with("msg", severity=executor_mod.SEVERITY_CRITICAL)
    assert len(fires) == 1
    assert fires[0][1]["delivery_action"] == executor_mod.ACTION_IMMEDIATE
    assert fires[0][1]["delivered"] is True


@pytest.mark.asyncio
async def test_alert_dedup_suppresses_and_records_drop(monkeypatch):
    fires = []
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: fires.append((a, k)))
    import src.live._alert_dedup as dedup
    should = AsyncMock(return_value=False)
    monkeypatch.setattr(dedup, "should_fire", should)
    ex = _alert_executor(monkeypatch)

    ok = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "1326:BX:4242",
        executor_mod.SEVERITY_CRITICAL, "msg",
    )

    assert ok == "suppressed"
    ex._send_telegram.assert_not_awaited()
    assert should.await_args.args[:2] == ("copy_follower_naked", "1326:BX:4242")
    assert fires[0][1]["delivery_action"] == executor_mod.ACTION_DROP


@pytest.mark.asyncio
async def test_retry_skips_dedup_and_records_each_attempt(monkeypatch):
    fires = []
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: fires.append(k))
    monkeypatch.setattr(executor_mod, "suppress_if_gated", lambda *a, **k: False)
    import src.live._alert_dedup as dedup
    should = AsyncMock(return_value=False)   # would drop, if consulted
    monkeypatch.setattr(dedup, "should_fire", should)
    ex = _alert_executor(monkeypatch, sent=False)

    first = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "s", executor_mod.SEVERITY_CRITICAL, "msg",
        check_dedup=False,
    )
    ex._send_telegram.return_value = True
    second = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "s", executor_mod.SEVERITY_CRITICAL, "msg",
        check_dedup=False,
    )

    assert (first, second) == ("failed", "delivered")
    should.assert_not_awaited()
    assert [f["delivered"] for f in fires] == [False, True]
    assert all(f["delivery_action"] == executor_mod.ACTION_IMMEDIATE for f in fires)


@pytest.mark.asyncio
async def test_missing_telegram_config_is_suppressed_not_retried(monkeypatch):
    fires = []
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: fires.append(k))
    monkeypatch.setattr(executor_mod, "suppress_if_gated", lambda *a, **k: False)
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "should_fire", AsyncMock(return_value=True))
    ex = _alert_executor(monkeypatch, token="")
    ok = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "s", executor_mod.SEVERITY_CRITICAL, "msg",
    )
    assert ok == "suppressed"
    ex._send_telegram.assert_not_awaited()
    assert fires[0]["delivery_action"] == executor_mod.ACTION_DROP


@pytest.mark.asyncio
async def test_alert_respects_telegram_mode_gate(monkeypatch):
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: None)
    monkeypatch.setattr(executor_mod, "suppress_if_gated", lambda *a, **k: True)
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "should_fire", AsyncMock(return_value=True))
    ex = _alert_executor(monkeypatch)
    ok = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(), "copy_follower_naked", "s", executor_mod.SEVERITY_CRITICAL, "msg",
    )
    assert ok == "suppressed"
    ex._send_telegram.assert_not_awaited()


@pytest.mark.asyncio
async def test_forward_test_seat_never_pages(monkeypatch):
    fires = []
    monkeypatch.setattr(executor_mod, "record_fire", lambda *a, **k: fires.append(k))
    ex = _alert_executor(monkeypatch)
    ok = await StrategyExecutor._notify_copy_follower_alert(
        ex, _strategy(broker_account_name="SimRalph-12"), "copy_follower_naked", "s",
        executor_mod.SEVERITY_CRITICAL, "msg",
    )
    assert ok == "suppressed"
    ex._send_telegram.assert_not_awaited()
    assert fires and fires[0]["delivered"] is False


# ---------------------------------------------------------------------------
# Lookup SQL shape (fake DB)
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, rows):
        self.rows = list(rows)
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params or {}))
        if "statement_timeout" in sql:
            return _FakeResult(None)
        return _FakeResult(self.rows.pop(0) if self.rows else None)


def _fake_get_db(db):
    @contextmanager
    def _cm():
        yield db
    return _cm()


def test_lookup_sql_matches_root_account_and_any_order_name(monkeypatch):
    fill = SimpleNamespace(price=3.119, quantity=2, nt_time=SINCE, order_id="f-1",
                           instrument="NG NOV26")
    reject = SimpleNamespace(order_id="s-1", order_action="Sell", order_type="StopMarket",
                             order_name="External", stop_price=3.155, nt_time=SINCE,
                             native_reason=None, instrument="NG NOV26")
    master = SimpleNamespace(id=22595, avg_entry_price=3.261, opened_at=MASTER_OPENED)
    exposure = SimpleNamespace(follower_entry_qty=2, protected_qty=0)
    db = _FakeDB([fill, reject, exposure, master])
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = StrategyExecutor.__new__(StrategyExecutor)

    state = StrategyExecutor._lookup_copy_follower_state(
        ex, FOLLOWER, "NG", "Buy", SINCE, 1326,
    )

    assert state["protective_stop_working"] is False
    assert state["follower_fill"]["price"] == pytest.approx(3.119)
    assert state["rejected_stop"]["order_name"] == "External"
    assert state["rejected_stop"]["native_reason"] is None
    assert state["master_position"]["id"] == 22595
    sqls = [c for c in db.calls if "statement_timeout" not in c[0]]
    assert any("statement_timeout" in c[0] for c in db.calls)
    fill_sql, fill_params = sqls[0]
    assert "FROM nt_executions" in fill_sql
    assert "split_part(instrument, ' ', 1) = :root" in fill_sql
    assert fill_params["root"] == "NG" and fill_params["side"] == "Long"
    assert fill_params["account"] == FOLLOWER
    assert fill_params["since_ts"].tzinfo is not None
    reject_sql, reject_params = sqls[1]
    assert "FROM nt_order_events" in reject_sql
    assert "order_name" not in reject_sql.split("WHERE", 1)[1]
    assert "split_part(instrument, ' ', 1) = :root" in reject_sql
    assert reject_params["action"] == "Buy"
    exposure_sql, exposure_params = sqls[2]
    assert "AS follower_entry_qty" in exposure_sql and "AS protected_qty" in exposure_sql
    # No flat-from-history: no closing-side sum and no baseline lookback.
    assert "close_side" not in exposure_sql and "baseline" not in exposure_sql
    assert exposure_params["end_t"] == exposure_params["since_ts"] + timedelta(seconds=120)
    # Terminal evidence is scoped to THIS lifecycle (order ids recycle).
    assert "t.nt_time >= :since_ts" in exposure_sql
    assert "PartFilled" in exposure_params["live_states"]
    assert "PartFilled" not in exposure_params["not_protecting"]
    assert "DISTINCT ON" in exposure_sql   # replay de-duplication
    assert exposure_params["entry_side"] == "Long"
    assert state["follower_entry_qty"] == 2
    assert "Cancelled" in exposure_params["not_protecting"]
    master_sql, master_params = sqls[3]
    assert "FROM live_positions" in master_sql
    assert "closed_at" not in master_sql   # a fast-closed master is still evidence
    assert master_params["sid"] == 1326
    assert master_params["since_naive"].tzinfo is None


def test_lookup_without_fill_skips_dependent_reads(monkeypatch):
    db = _FakeDB([None])
    monkeypatch.setattr(executor_mod, "get_db", lambda: _fake_get_db(db))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    state = StrategyExecutor._lookup_copy_follower_state(ex, FOLLOWER, "NG", "Buy", SINCE, 1326)
    assert state == {"follower_fill": None, "rejected_stop": None, "master_position": None}
    assert len([c for c in db.calls if "statement_timeout" not in c[0]]) == 1


def test_lookup_rejects_bad_inputs(monkeypatch):
    monkeypatch.setattr(executor_mod, "get_db", MagicMock(side_effect=AssertionError("no db")))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    empty = {"follower_fill": None, "rejected_stop": None, "master_position": None}
    assert StrategyExecutor._lookup_copy_follower_state(ex, "", "NG", "Buy", SINCE, 1) == empty
    assert StrategyExecutor._lookup_copy_follower_state(ex, FOLLOWER, "NG", "Hold", SINCE, 1) == empty


# ---------------------------------------------------------------------------
# Dispatch spawn
# ---------------------------------------------------------------------------


def test_spawn_creates_one_watcher_per_follower():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    seen = []

    async def _fake_watch(*args):
        seen.append(args)

    ex._watch_copy_follower_protection = _fake_watch

    async def _go():
        StrategyExecutor._spawn_copy_follower_watchers(
            ex, _strategy(follower_accounts=["A", " ", None, "B"]), "NG.v.0", "Buy",
            SINCE, "4242", 106,
        )
        await asyncio.gather(*list(ex._copy_follower_watchers))

    asyncio.run(_go())
    assert [a[4] for a in seen] == ["A", "B"]
    assert all(a[6] == 106 for a in seen)


def test_spawn_is_noop_without_followers():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._watch_copy_follower_protection = MagicMock()
    StrategyExecutor._spawn_copy_follower_watchers(
        ex, _strategy(follower_accounts=[]), "NG.v.0", "Buy", SINCE, "1", 106,
    )
    ex._watch_copy_follower_protection.assert_not_called()


# ---------------------------------------------------------------------------
# Real SQL against a disposable Postgres (opt-in)
# ---------------------------------------------------------------------------

PG_URL = os.environ.get("RALPH_2122_TEST_DATABASE_URL")


@pytest.mark.skipif(not PG_URL, reason="explicit disposable Postgres URL required")
def test_real_sql_ng_incident_shape(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session

    url = make_url(PG_URL)
    assert url.host in {"127.0.0.1", "localhost", None} and url.database == "ralph_2122_test"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("""
            DROP TABLE IF EXISTS nt_executions, nt_order_events, live_positions;
            CREATE TABLE nt_executions(id serial primary key, account text, instrument text,
              side text, price numeric, quantity int, nt_time timestamptz, order_id text,
              execution_id text);
            CREATE TABLE nt_order_events(id bigserial primary key, account varchar,
              instrument varchar, order_id varchar, order_action varchar, order_type varchar,
              order_state varchar, order_name varchar, stop_price double precision,
              nt_time timestamptz, native_reason text, quantity int);
            CREATE TABLE live_positions(id int primary key, live_strategy_id int,
              avg_entry_price numeric, opened_at timestamp, closed_at timestamp,
              entry_suspect boolean);
        """))
        conn.execute(text("""
            INSERT INTO nt_executions(account, instrument, side, price, quantity, nt_time, order_id) VALUES
              ('BX103090-11', 'NG NOV26', 'Long', 3.119, 2, '2026-10-08 16:19:17+00', 'f-1'),
              -- Rithmic replay of an OLD fill: before the window, must not match.
              ('BX103090-11', 'NG NOV26', 'Long', 2.900, 1, '2026-10-07 10:00:00+00', 'old'),
              ('BX103090-11', 'NGX NOV26', 'Long', 9.999, 1, '2026-10-08 16:19:16+00', 'other-root');
            INSERT INTO nt_order_events(account, instrument, order_id, order_action, order_type,
              order_state, order_name, stop_price, nt_time, native_reason) VALUES
              ('BX103090-11', 'NG NOV26', 's-1', 'Sell', 'StopMarket', 'Rejected', 'External',
               3.155, '2026-10-08 16:19:18+00', NULL),
              ('BX103090-11', 'NGX NOV26', 's-2', 'Sell', 'StopMarket', 'Rejected', 'Stop1',
               1.0, '2026-10-08 16:19:17+00', NULL);
            INSERT INTO live_positions VALUES
              (22595, 1326, 3.261, '2026-10-08 16:19:16', NULL),
              (22000, 1326, 3.000, '2026-10-08 10:00:00', NULL);
        """))

    @contextmanager
    def _db():
        with Session(engine) as s:
            yield s
            s.commit()

    monkeypatch.setattr(executor_mod, "get_db", _db)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    state = StrategyExecutor._lookup_copy_follower_state(ex, "bx103090-11", "NG", "Buy", SINCE, 1326)
    assert float(state["follower_fill"]["price"]) == pytest.approx(3.119)
    assert state["rejected_stop"]["order_id"] == "s-1"
    assert state["rejected_stop"]["order_name"] == "External"
    assert state["master_position"]["id"] == 22595

    other = StrategyExecutor._lookup_copy_follower_state(ex, "APEX-OTHER", "NG", "Buy", SINCE, 1326)
    assert other["follower_fill"] is None and other["rejected_stop"] is None
    short = StrategyExecutor._lookup_copy_follower_state(ex, "BX103090-11", "NG", "Sell", SINCE, 1326)
    assert short["follower_fill"] is None

    # NG incident shape as of the watch window: still naked.
    assert state["follower_entry_qty"] == 2
    assert state["protective_stop_working"] is False

    def _again():
        return StrategyExecutor._lookup_copy_follower_state(ex, "BX103090-11", "NG", "Buy", SINCE, 1326)

    def _stop(order_id, state, qty, at, root="NG"):
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO nt_order_events(account, instrument, order_id, order_action,
                  order_type, order_state, order_name, stop_price, nt_time, quantity)
                VALUES ('BX103090-11', :inst, :oid, 'Sell', 'StopMarket', :st, 'Stop1',
                        3.05, :at, :qty)
            """), {"inst": f"{root} NOV26", "oid": order_id, "st": state, "qty": qty, "at": at})

    # HIGH: quantity matters. 2 open, a working 1-lot stop -> still naked.
    # Prod lifecycle rows for one order_id arrive out of order, so insert them so.
    _stop("s-3", "Working", 1, "2026-10-08 16:19:30+00")
    _stop("s-3", "Submitted", 1, "2026-10-08 16:19:30+00")
    _stop("s-4", "Working", 5, "2026-10-08 16:19:30+00", root="NGX")   # other root never protects
    one_lot = _again()
    assert one_lot["protected_qty"] == 1
    assert one_lot["protective_stop_working"] is False
    # A second working 1-lot stop -> 2 covered of 2 open -> protected.
    _stop("s-5", "Working", 1, "2026-10-08 16:19:31+00")
    assert _again()["protective_stop_working"] is True
    _stop("s-5", "Cancelled", 1, "2026-10-08 16:19:40+00")
    assert _again()["protective_stop_working"] is False   # cancelled -> 1 of 2 again

    # MEDIUM: a recycled order_id whose Cancelled event belongs to an EARLIER
    # lifecycle (before since_ts) must not cancel today's Working stop.
    _stop("s-9", "Cancelled", 1, "2026-10-07 15:00:00+00")
    _stop("s-9", "Working", 1, "2026-10-08 16:19:41+00")
    recycled = _again()
    assert recycled["protected_qty"] == 2
    assert recycled["protective_stop_working"] is True
    # Remove that cover again for the exit scenarios below.
    _stop("s-9", "Cancelled", 1, "2026-10-08 16:19:42+00")
    _stop("s-3", "Cancelled", 1, "2026-10-08 16:19:42+00")
    assert _again()["protected_qty"] == 0

    # MEDIUM: PartFilled is not terminal — its unfilled remainder protects.
    # Separate account: 2 copied in; a 3-lot stop partially fills 1 ->
    # remaining 2 covers the whole 2-lot entry. A replayed entry execution
    # (same execution_id) must not inflate the entry qty.
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO nt_executions(account, instrument, side, price, quantity, nt_time, order_id, execution_id) VALUES
              ('PF-ACCT', 'NG NOV26', 'Long', 3.119, 2, '2026-10-08 16:19:17+00', 'pf-entry', 'pf-x1'),
              ('PF-ACCT', 'NG NOV26', 'Long', 3.119, 2, '2026-10-08 16:19:17+00', 'pf-entry', 'pf-x1'),
              ('PF-ACCT', 'NG NOV26', 'Short', 3.05, 1, '2026-10-08 16:19:50+00', 'pf-stop', 'pf-x2');
            INSERT INTO nt_order_events(account, instrument, order_id, order_action, order_type,
              order_state, order_name, stop_price, nt_time, quantity) VALUES
              ('PF-ACCT', 'NG NOV26', 'pf-rej', 'Sell', 'StopMarket', 'Rejected', 'External', 3.155, '2026-10-08 16:19:18+00', 2),
              ('PF-ACCT', 'NG NOV26', 'pf-stop', 'Sell', 'StopMarket', 'Working', 'Stop1', 3.05, '2026-10-08 16:19:30+00', 3),
              ('PF-ACCT', 'NG NOV26', 'pf-stop', 'Sell', 'StopMarket', 'PartFilled', 'Stop1', 3.05, '2026-10-08 16:19:50+00', 3);
        """))
    pf = StrategyExecutor._lookup_copy_follower_state(ex, "PF-ACCT", "NG", "Buy", SINCE, 1326)
    assert pf["follower_entry_qty"] == 2     # replay de-duplicated
    assert pf["protected_qty"] == 2          # 3-lot stop minus its 1 fill
    assert pf["protective_stop_working"] is True

    # Sol round 5, truncated ledger: a long entered 25h ago and closed 1h ago,
    # then a new copied 1-lot whose stop was rejected. A 24h execution sum
    # would read baseline -1 + 1 = 0 and call it flat. No execution sum may
    # prove flat: with no stop cover it must page.
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO nt_executions(account, instrument, side, price, quantity, nt_time, order_id, execution_id) VALUES
              ('TRUNC-ACCT', 'NG NOV26', 'Long', 3.000, 1, '2026-10-07 15:00:00+00', 'old-entry', 'tr-x0'),
              ('TRUNC-ACCT', 'NG NOV26', 'Short', 3.050, 1, '2026-10-08 15:19:00+00', 'old-exit', 'tr-x1'),
              ('TRUNC-ACCT', 'NG NOV26', 'Long', 3.119, 1, '2026-10-08 16:19:17+00', 'new-entry', 'tr-x2');
            INSERT INTO nt_order_events(account, instrument, order_id, order_action, order_type,
              order_state, order_name, stop_price, nt_time, quantity) VALUES
              ('TRUNC-ACCT', 'NG NOV26', 'tr-rej', 'Sell', 'StopMarket', 'Rejected', 'External', 3.155, '2026-10-08 16:19:18+00', 1);
        """))
    trunc = StrategyExecutor._lookup_copy_follower_state(ex, "TRUNC-ACCT", "NG", "Buy", SINCE, 1326)
    assert trunc["follower_entry_qty"] == 1
    assert trunc["protective_stop_working"] is False      # -> pages

    # Closed master: a fast bracket exit must not hide the divergence evidence.
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE live_positions SET closed_at = '2026-10-08 16:19:40' WHERE id = 22595"
        ))
    closed_master = _again()["master_position"]
    assert closed_master is not None and closed_master["id"] == 22595
    assert closed_master["avg_entry_price"] == pytest.approx(3.261)

    # Exits recorded in execution history never suppress: partial (2 in /
    # 1 out) and full (2 in / 2 out) both still page without stop cover.
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO nt_executions(account, instrument, side, price, quantity, nt_time, order_id, execution_id) VALUES
              ('BX103090-11', 'NG NOV26', 'Short', 3.10, 1, '2026-10-08 16:20:00+00', 'close-1', 'x-c1');
        """))
    partial = _again()
    assert partial["follower_entry_qty"] == 2
    assert partial["protective_stop_working"] is False
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO nt_executions(account, instrument, side, price, quantity, nt_time, order_id, execution_id) VALUES
              ('BX103090-11', 'NG NOV26', 'Short', 3.09, 1, '2026-10-08 16:20:05+00', 'close-2', 'x-c2');
        """))
    full = _again()
    assert full["follower_entry_qty"] == 2
    assert full["protective_stop_working"] is False
    assert "follower_closed" not in full

    # Sol round 6: the entry_suspect mark gives up on a locked row instead of
    # stalling the watcher, and never raises.
    import time as _time
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(text("SELECT 1 FROM live_positions WHERE id = 22595 FOR UPDATE"))
    t0 = _time.monotonic()
    StrategyExecutor._mark_copy_divergence_suspect(ex, 1326, 22595)
    assert _time.monotonic() - t0 < 2.0
    tx.rollback()
    holder.close()
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT entry_suspect FROM live_positions WHERE id = 22595")).scalar() is None
    StrategyExecutor._mark_copy_divergence_suspect(ex, 1326, 22595)   # unlocked -> marks
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT entry_suspect FROM live_positions WHERE id = 22595")).scalar() is True
    engine.dispose()
