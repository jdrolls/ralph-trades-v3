#!/usr/bin/env python3
"""#1639: per-tick protective flattens must not re-fire for a latched seat.

A seat whose close intent is latched is deterministically refused by
`_claim_ambiguous_close_intent`, so `_flatten_with_verify` never sends. Before
the fix the DLL loop re-invoked the flatten + `_report_failed_flatten` every
tick (~34.5k times for strategy 1308).

The per-tick skip fires only on a SUPPRESSION latch. A merely quarantined seat
takes the legacy path once, which upgrades the suppression flags via
`_report_failed_flatten(suppress_recovery=True)`; it is skipped thereafter.

Binds the real StrategyExecutor methods to a minimal harness (no IBKR/Postgres).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.live import executor as ex_mod

DLL_SKIP = "daily_loss_limit_flatten_skipped_close_intent_latched"
HB_SKIP = "heartbeat_time_exit_skipped_close_intent_latched"
QTS = datetime(2026, 9, 30, 14, 0)

# Suppression latches (per-tick skip applies).
SUPPRESSED_LATCHES = [
    {"orphan_recovery_suppressed": True},
    {"_session_close_recovery_suppressed": True},
    {"orphan_recovery_suppressed": True, "orphan_quarantined_at": QTS},
]


def _strategy(sid=1308, **overrides):
    s = SimpleNamespace(
        id=sid,
        current_position=1,
        daily_pnl=0.0,
        unrealized_pnl=-900.0,
        daily_loss_limit=500.0,
        live_instrument_id="CL NOV26",
        instrument_id="CL",
        broker_account_name="SimRalph-Test",
        orphan_recovery_suppressed=False,
        orphan_quarantined_at=None,
        tradovate_account_id=None,
        contract_id=None,
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _executor(strategies, broker="crosstrade", page_results=None):
    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex.broker = broker
    ex.strategies = strategies
    ex._flatten_pending = set()
    ex.flatten_calls = []
    ex.report_calls = []
    ex.page_calls = []
    results = list(page_results) if page_results is not None else None

    async def _fake_flatten(strategy, instrument, *a, **kw):
        ex.flatten_calls.append(strategy.id)
        return False

    async def _fake_report(strategy, instrument, **kw):
        ex.report_calls.append((strategy.id, kw))
        return True

    async def _fake_page(strategy, instrument, reason, **kw):
        ex.page_calls.append((strategy.id, instrument, reason, kw))
        if results:
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return True

    ex._flatten_with_verify = _fake_flatten
    ex._report_failed_flatten = _fake_report
    ex._notify_flatten_deadline_missed = _fake_page
    return ex


def _ticks(ex, n):
    for _ in range(n):
        asyncio.run(ex._run_protective_dll_flatten())


def _logs(caplog, name=DLL_SKIP):
    return [r for r in caplog.records if r.getMessage().startswith(name)]


# ---- DLL skip ----

@pytest.mark.parametrize("latch", SUPPRESSED_LATCHES)
def test_suppressed_seat_never_reflattens_and_logs_once(latch, caplog):
    ex = _executor([_strategy(**latch)])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 5)
    assert ex.flatten_calls == []
    assert ex.report_calls == []
    assert len(_logs(caplog)) == 1
    assert "unrealized=-900.00 limit=500.00" in _logs(caplog)[0].getMessage()
    assert not _logs(caplog, "daily_loss_limit_unrealized_hit")


def test_unlatched_seat_still_flattens_every_tick(caplog):
    ex = _executor([_strategy()])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 3)
    assert ex.flatten_calls == [1308, 1308, 1308]
    assert [c[0] for c in ex.report_calls] == [1308, 1308, 1308]
    assert _logs(caplog) == []
    assert ex.page_calls == []
    assert ex._flatten_pending == set()


def test_quarantined_unsuppressed_takes_old_path_once_then_skips(caplog):
    """Reviewer HIGH #1: quarantine alone must not skip the suppression upgrade."""
    s = _strategy(orphan_quarantined_at=QTS)
    ex = _executor([s])

    async def _report_upgrades(strategy, instrument, **kw):
        ex.report_calls.append((strategy.id, kw))
        # What _quarantine_orphan(suppress_recovery=True) does in production.
        if kw.get("suppress_recovery"):
            strategy._session_close_recovery_suppressed = True
            strategy.orphan_recovery_suppressed = True
        return True

    ex._report_failed_flatten = _report_upgrades
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 1)
        assert ex.flatten_calls == [1308]
        assert ex.report_calls == [(1308, {"suppress_recovery": True})]
        assert _logs(caplog) == []
        _ticks(ex, 3)
    assert ex.flatten_calls == [1308]
    assert len(ex.report_calls) == 1
    assert len(_logs(caplog)) == 1
    assert len(ex.page_calls) == 1
    assert ex.page_calls[0][3]["episode_token"] == str(QTS)


def test_quarantined_unsuppressed_with_real_report_path(monkeypatch):
    """Same as above but through the real _report_failed_flatten/_quarantine_orphan."""
    s = _strategy(orphan_quarantined_at=QTS)
    ex = _executor([s])
    del ex._report_failed_flatten  # real chain
    db_writes = []

    class _DB:
        def execute(self, stmt, params=None):
            db_writes.append(params)
            return SimpleNamespace(rowcount=1)

    class _Ctx:
        def __enter__(self):
            return _DB()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(ex_mod, "get_db", lambda: _Ctx())
    notified = []

    async def _notify_failure(strategy, instrument, **kw):
        notified.append(strategy.id)

    ex._notify_flatten_failure = _notify_failure
    _ticks(ex, 1)
    assert s.orphan_recovery_suppressed is True
    assert s._session_close_recovery_suppressed is True
    assert notified == [1308]
    _ticks(ex, 3)
    assert ex.flatten_calls == [1308]
    assert notified == [1308]


def test_non_crosstrade_broker_never_skips():
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _executor([s], broker="tradovate")
    calls = []

    async def _tv_flatten(acct, contract):
        calls.append(acct)

    ex.trader = SimpleNamespace(flatten_position=_tv_flatten)
    ex.md_feed = SimpleNamespace(get_bars=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    _ticks(ex, 2)
    assert len(calls) == 2
    assert ex.page_calls == []


def test_latch_cleared_then_relatched_logs_and_pages_again(caplog):
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _executor([s])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 3)
        assert len(_logs(caplog)) == 1
        s.orphan_recovery_suppressed = False  # operator clear
        _ticks(ex, 1)
        assert ex.flatten_calls == [1308]
        s.orphan_recovery_suppressed = True
        _ticks(ex, 3)
    assert len(_logs(caplog)) == 2
    assert len(ex.page_calls) == 2
    assert ex.flatten_calls == [1308]


def test_latch_state_change_is_a_new_episode(caplog):
    s = _strategy(orphan_recovery_suppressed=True, orphan_quarantined_at=QTS)
    ex = _executor([s])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 2)
        s._session_close_recovery_suppressed = True
        _ticks(ex, 2)
    assert len(_logs(caplog)) == 2
    assert ex.flatten_calls == []


# ---- page once per episode, retried until delivered (reviewer HIGH #2) ----

@pytest.mark.parametrize("latch", SUPPRESSED_LATCHES)
def test_latched_dll_breach_pages_exactly_once_per_episode(latch):
    ex = _executor([_strategy(**latch)])
    _ticks(ex, 6)
    assert len(ex.page_calls) == 1
    sid, instr, reason, kw = ex.page_calls[0]
    assert (sid, instr) == (1308, "CL NOV26")
    assert kw["alert_class"] == "dll_breach_latched_seat"
    assert "unrealized=-900.00" in reason and "limit=500.00" in reason
    assert "auto-flatten impossible" in reason


def test_failed_page_is_retried_until_delivered(caplog):
    ex = _executor([_strategy(orphan_recovery_suppressed=True)], page_results=[False, True])
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        _ticks(ex, 3)
    assert len(ex.page_calls) == 2
    assert len(_logs(caplog)) == 1  # log stays once per episode


def test_raising_page_is_treated_as_not_delivered(caplog):
    ex = _executor(
        [_strategy(orphan_recovery_suppressed=True)],
        page_results=[RuntimeError("telegram down"), True],
    )
    with caplog.at_level(logging.ERROR, logger=ex_mod.log.name):
        _ticks(ex, 4)
    assert len(ex.page_calls) == 2
    assert len(_logs(caplog, "daily_loss_limit_latched_page_failed")) == 1


def test_unlatched_seat_never_gets_latched_page():
    ex = _executor([_strategy()])
    _ticks(ex, 3)
    assert ex.page_calls == []
    assert len(ex.flatten_calls) == 3


def test_page_failure_does_not_break_the_loop():
    latched = _strategy(sid=1, orphan_recovery_suppressed=True)
    healthy = _strategy(sid=2)
    ex = _executor([latched, healthy], page_results=[RuntimeError("x"), RuntimeError("y")])
    _ticks(ex, 2)
    assert ex.flatten_calls == [2, 2]


# ---- per-episode dedup token (reviewer MEDIUM #3) ----

def test_suppression_only_episodes_same_day_get_distinct_tokens():
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _executor([s])
    _ticks(ex, 2)
    s.orphan_recovery_suppressed = False
    _ticks(ex, 1)
    s.orphan_recovery_suppressed = True
    _ticks(ex, 2)
    tokens = [c[3]["episode_token"] for c in ex.page_calls]
    assert len(tokens) == 2
    assert tokens[0] != tokens[1]
    assert all(t.startswith("episode-") and "None" not in t for t in tokens)


def test_quarantine_timestamp_is_the_token_when_present():
    ex = _executor([_strategy(orphan_recovery_suppressed=True, orphan_quarantined_at=QTS)])
    _ticks(ex, 2)
    assert [c[3]["episode_token"] for c in ex.page_calls] == [str(QTS)]


def test_real_notifier_routes_dll_class_through_audit(monkeypatch):
    from src.live import _alert_dedup

    fired, sent = [], []

    async def _never(*a, **k):
        return False

    async def _noop(*a, **k):
        return None

    async def _send(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(_alert_dedup, "has_fired_once", _never)
    monkeypatch.setattr(_alert_dedup, "record_fired_once", _noop)
    monkeypatch.setattr(ex_mod, "record_fire", lambda *a, **k: fired.append((a, k)))
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _executor([s])
    del ex._notify_flatten_deadline_missed  # real method
    ex._send_telegram = _send
    _ticks(ex, 3)
    assert len(sent) == 1
    assert "DLL breached on latched seat" in sent[0]
    assert "flatten/clear manually" in sent[0]
    (args, kw), = fired
    assert args[0] == "dll_breach_latched_seat_safety"
    assert args[1].startswith("1308:CL NOV26:dll_breach_latched_seat:episode-")
    assert kw["delivered"] is True


def test_real_notifier_dedup_hit_counts_as_paged(monkeypatch):
    from src.live import _alert_dedup

    sent = []

    async def _already(*a, **k):
        return True

    async def _send(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(_alert_dedup, "has_fired_once", _already)
    monkeypatch.setattr(ex_mod, "record_fire", lambda *a, **k: None)
    s = _strategy(orphan_recovery_suppressed=True, orphan_quarantined_at=QTS)
    ex = _executor([s])
    del ex._notify_flatten_deadline_missed
    ex._send_telegram = _send
    _ticks(ex, 3)
    assert sent == []
    rec = ex._latched_flatten_skip_logged[(DLL_SKIP, 1308)]
    assert rec["paged"] is True


# ---- heartbeat branch (driven through the extracted per-tick method) ----

def _hb_executor(strategy):
    ex = _executor([strategy])
    ex._is_heartbeat_time_exit_due = lambda s, now_utc: True
    return ex


def test_heartbeat_branch_skips_suppressed_seat_log_only(caplog):
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _hb_executor(s)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        for _ in range(3):
            asyncio.run(ex._run_heartbeat_time_exit())
    assert ex.flatten_calls == []
    assert ex.report_calls == []
    assert ex.page_calls == []
    assert len(_logs(caplog, HB_SKIP)) == 1


def test_heartbeat_branch_quarantined_unsuppressed_takes_old_path():
    s = _strategy(orphan_quarantined_at=QTS)
    ex = _hb_executor(s)
    asyncio.run(ex._run_heartbeat_time_exit())
    assert ex.flatten_calls == [1308]
    assert ex.report_calls == [(1308, {"suppress_recovery": True})]


def test_heartbeat_branch_unlatched_seat_unchanged():
    ex = _hb_executor(_strategy())
    asyncio.run(ex._run_heartbeat_time_exit())
    asyncio.run(ex._run_heartbeat_time_exit())
    assert ex.flatten_calls == [1308, 1308]


# ---- claim predicate == original claim refusal logic (incl. transfer nuance) ----

@pytest.mark.parametrize("orphan_sup", [False, True])
@pytest.mark.parametrize("session_sup", [False, True, None])
@pytest.mark.parametrize("quarantined", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_refusal_predicate_matches_original_claim_logic(orphan_sup, session_sup, quarantined, allow):
    s = _strategy(
        orphan_recovery_suppressed=orphan_sup,
        orphan_quarantined_at=QTS if quarantined else None,
    )
    if session_sup is not None:
        s._session_close_recovery_suppressed = session_sup
    transfer = bool(allow and quarantined and not orphan_sup)
    original = bool(orphan_sup or bool(session_sup) or (quarantined and not transfer))
    SE = ex_mod.StrategyExecutor
    assert SE._close_intent_claim_refused_as_latched(
        s, allow_unconfirmed_entry_quarantine=allow,
    ) is original
    if not allow:
        assert SE._close_intent_latched(s) is original


def test_transfer_quarantine_is_not_latched_for_transfer_callers():
    s = _strategy(orphan_quarantined_at=QTS)
    SE = ex_mod.StrategyExecutor
    assert SE._close_intent_latched(s) is True
    assert SE._close_intent_claim_refused_as_latched(
        s, allow_unconfirmed_entry_quarantine=True,
    ) is False


def test_claim_refusal_still_logs_and_returns_false_for_latched(caplog):
    s = _strategy(orphan_recovery_suppressed=True)
    ex = _executor([s])
    with caplog.at_level(logging.CRITICAL, logger=ex_mod.log.name):
        assert ex_mod.StrategyExecutor._claim_ambiguous_close_intent(ex, s, "CL NOV26") is False
    assert any("close_intent_already_claimed_no_resend" in r.getMessage() for r in caplog.records)


# ---- split log in _flatten_with_verify ----

def _verify_executor(strategy):
    ex = _executor([strategy])
    del ex._flatten_with_verify  # use the real method
    ex._is_cme_exit_send_safe = lambda instrument=None: True
    return ex


@pytest.mark.parametrize("latch", SUPPRESSED_LATCHES + [{"orphan_quarantined_at": QTS}])
def test_flatten_with_verify_logs_latched_refusal_distinctly(latch, caplog):
    s = _strategy(**latch)
    ex = _verify_executor(s)
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        ok = asyncio.run(ex._flatten_with_verify(s, "CL NOV26"))
    assert ok is False
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("flatten_send_blocked_close_intent_latched") for m in msgs)
    assert not any("flatten_send_blocked_intent_not_durable" in m for m in msgs)


def test_flatten_with_verify_keeps_not_durable_for_commit_failure(caplog):
    s = _strategy()
    ex = _verify_executor(s)
    ex._claim_ambiguous_close_intent = lambda *a, **k: False  # commit failed
    with caplog.at_level(logging.WARNING, logger=ex_mod.log.name):
        ok = asyncio.run(ex._flatten_with_verify(s, "CL NOV26"))
    assert ok is False
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("flatten_send_blocked_intent_not_durable") for m in msgs)
    assert not any("flatten_send_blocked_close_intent_latched" in m for m in msgs)
