"""#2191: every dispatched candidate gets a durable live_signal_decisions receipt.

Root cause: ``_schedule_candidate_evidence_write`` capped in-flight writes at 2
and DROPPED the receipt when full, so a session-open burst lost receipts while
``live_orders.decision_fingerprint`` still pointed at them. These tests pin the
replacement contract: no concurrency drop, fire-and-forget (dispatch never
awaits the receipt), background retry with backoff, loud abandonment, bounded
shutdown flush.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from src.live.signal_evidence import build_candidate_decision_evidence


def _executor_module():
    pytest.importorskip("ib_async")
    from src.live import executor

    return executor


def _bars(count=40):
    return [
        {"timestamp": datetime(2026, 10, 9, 13, 0, tzinfo=timezone.utc) + timedelta(minutes=minute),
         "Open": 2350 + minute, "High": 2351 + minute, "Low": 2349 + minute,
         "Close": 2350.5 + minute, "Volume": 10 + minute}
        for minute in range(count)
    ]


def _receipt(strategy_id=913):
    return build_candidate_decision_evidence(
        live_strategy_id=strategy_id,
        candidate_time=datetime(2026, 10, 9, 13, 30, tzinfo=timezone.utc),
        action="Buy", reason="entry_long", source_bars=_bars(),
        strategy_parameters={"fast_ema": 9, "slow_ema": 33}, base_timeframe="1m",
    )


def _dispatch_strategy(strategy_id=913):
    return SimpleNamespace(
        id=strategy_id,
        winner_name="ReceiptDurable",
        strategy_type_id="micro_scalp",
        instrument_id="GC.v.0",
        live_instrument_id=None,
        broker_account_name="SimCT-Bulenox-2",
        follower_accounts=[],
        follower_firms=[],
        has_real_prop_account=False,
        real_firm=None,
        real_account_status=None,
        real_apex_trail_type=None,
        tick_size=0.1,
        contract_size=1,
        live_quantity=None,
        parameters={"sl_ticks": 8, "tp_ticks": 16, "base_timeframe": "1m"},
        current_position=0,
        last_signal_time=None,
        last_trade_date=None,
        entries_today=0,
    )


def _dispatch_subject(executor, submit_side_effect=None):
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject.broker = "tradovate"
    subject._in_cme_maintenance_halt = lambda: False
    subject._candidate_evidence_tasks = set()
    subject._execute_tradovate = AsyncMock(
        return_value=SimpleNamespace(status="Filled", error=None, order_id=42),
        side_effect=submit_side_effect,
    )
    subject._check_firm_news_lockout = MagicMock(return_value=None)
    subject._save_strategy_state = MagicMock(return_value=None)
    subject._record_order = MagicMock(return_value=999)
    subject._notify_trade = AsyncMock(return_value=None)
    subject._pending_orders = []
    subject.md_feed = SimpleNamespace(
        get_bars=MagicMock(return_value=pd.DataFrame([{
            "Open": 2350.0, "High": 2351.0, "Low": 2349.0, "Close": 2350.5,
        }]))
    )
    return subject


def _filled():
    return SimpleNamespace(status="Filled", error=None, order_id=42)


@pytest.fixture
def fast_retry(monkeypatch):
    executor = _executor_module()
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_RETRY_BASE_S", 0.001)
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_RETRY_MAX_S", 0.005)
    return executor


@pytest.mark.asyncio
async def test_burst_of_back_to_back_schedules_persists_every_receipt(monkeypatch, caplog):
    """Regression: origin/main dropped everything past 2 in flight."""
    executor = _executor_module()
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._candidate_evidence_tasks = set()
    persisted = []
    lock = threading.Lock()

    def persist(_factory, evidence, *, logger):
        time.sleep(0.02)  # keep writers overlapping for the whole burst
        with lock:
            persisted.append(evidence["decision_fingerprint"])
        return True

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)
    receipts = [_receipt(strategy_id=1000 + index) for index in range(12)]

    for evidence in receipts:
        subject._schedule_candidate_evidence_write(evidence)
    tasks = list(subject._candidate_evidence_tasks)
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    await asyncio.sleep(0)

    assert sorted(persisted) == sorted(r["decision_fingerprint"] for r in receipts)
    assert len(set(persisted)) == 12
    assert "dropped" not in caplog.text
    assert "candidate_decision_evidence_abandoned" not in caplog.text
    assert subject._candidate_evidence_tasks == set()


@pytest.mark.asyncio
async def test_burst_of_concurrent_dispatches_links_every_order_to_a_receipt(
    monkeypatch, caplog,
):
    """Ten seats dispatching at the same bar close: ten orders, ten receipts."""
    executor = _executor_module()
    subject = _dispatch_subject(executor)
    persisted = []
    lock = threading.Lock()

    def persist(_factory, evidence, *, logger):
        time.sleep(0.01)
        with lock:
            persisted.append(evidence["decision_fingerprint"])
        return True

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)
    receipts = [_receipt(strategy_id=2000 + index) for index in range(10)]

    await asyncio.wait_for(asyncio.gather(*[
        subject._send_order_now(
            _dispatch_strategy(evidence["live_strategy_id"]),
            {"action": "Buy", "reason": "entry_long",
             "_candidate_decision_evidence": evidence},
        )
        for evidence in receipts
    ]), timeout=10)
    await asyncio.wait_for(
        asyncio.gather(*list(subject._candidate_evidence_tasks)), timeout=5
    )

    linked = sorted(
        call.kwargs["decision_fingerprint"]
        for call in subject._record_order.call_args_list
    )
    assert subject._execute_tradovate.await_count == 10
    assert linked == sorted(r["decision_fingerprint"] for r in receipts)
    assert sorted(persisted) == linked  # every live_orders fingerprint has a receipt
    assert "dropped" not in caplog.text


@pytest.mark.asyncio
async def test_hung_receipt_write_never_delays_broker_submit(monkeypatch, fast_retry):
    """Fire-and-forget: dispatch reaches submit without awaiting the receipt."""
    executor = fast_retry
    events = []
    release = threading.Event()
    attempts = []

    async def submit(*_args, **_kwargs):
        events.append("submit")
        return _filled()

    subject = _dispatch_subject(executor, submit_side_effect=submit)

    def persist(_factory, _evidence, *, logger):
        attempts.append(threading.current_thread().name)
        if len(attempts) == 1:
            release.wait(timeout=5)  # hung DB until the test releases it
            return False
        events.append("persist")
        return True

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)
    evidence = _receipt()
    started = time.monotonic()
    try:
        await asyncio.wait_for(subject._send_order_now(_dispatch_strategy(), {
            "action": "Buy", "reason": "entry_long",
            "_candidate_decision_evidence": evidence,
        }), timeout=2.0)
        elapsed = time.monotonic() - started

        assert elapsed < 0.25  # no receipt wait anywhere on the dispatch path
        assert events == ["submit"]
        assert subject._execute_tradovate.await_count == 1
        assert subject._record_order.call_args.kwargs["decision_fingerprint"] == (
            evidence["decision_fingerprint"]
        )
        (task,) = list(subject._candidate_evidence_tasks)
        assert not task.done()
    finally:
        release.set()

    # The hung attempt fails, the background retry then persists it.
    assert await asyncio.wait_for(task, timeout=2.0) is True
    assert events == ["submit", "persist"]
    assert len(attempts) == 2
    assert all(name.startswith("candidate-evidence") for name in attempts)


def test_dispatch_path_has_no_receipt_wait():
    executor = _executor_module()
    assert not hasattr(executor, "CANDIDATE_EVIDENCE_PRE_SUBMIT_DEADLINE_S")
    assert not hasattr(executor.StrategyExecutor, "_await_candidate_evidence_before_submit")


@pytest.mark.asyncio
async def test_failing_write_retries_with_backoff_until_it_persists(
    monkeypatch, fast_retry, caplog,
):
    executor = fast_retry
    caplog.set_level(logging.INFO, logger=executor.log.name)
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._candidate_evidence_tasks = set()
    outcomes = iter([False, RuntimeError("db restarting"), False, True])
    attempts = []

    def persist(_factory, _evidence, *, logger):
        attempts.append(1)
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)

    task = subject._schedule_candidate_evidence_write(_receipt())
    assert await asyncio.wait_for(task, timeout=5) is True

    assert len(attempts) == 4
    assert caplog.text.count("candidate_decision_evidence_write_retry_scheduled") == 3
    assert "candidate_decision_evidence_persisted_after_retry" in caplog.text
    assert "candidate_decision_evidence_abandoned" not in caplog.text


@pytest.mark.asyncio
async def test_exhausted_retries_log_error_abandonment(monkeypatch, fast_retry, caplog):
    executor = fast_retry
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_MAX_ATTEMPTS", 3)
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._candidate_evidence_tasks = set()
    attempts = []

    def persist(_factory, _evidence, *, logger):
        attempts.append(1)
        return False

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)
    evidence = _receipt()

    task = subject._schedule_candidate_evidence_write(evidence)
    assert await asyncio.wait_for(task, timeout=5) is False
    await asyncio.sleep(0)

    assert len(attempts) == 3
    abandoned = [
        record for record in caplog.records
        if "candidate_decision_evidence_abandoned" in record.getMessage()
    ]
    assert len(abandoned) == 1
    assert abandoned[0].levelno == logging.ERROR
    assert "reason=retries_exhausted" in abandoned[0].getMessage()
    assert evidence["decision_fingerprint"][:12] in abandoned[0].getMessage()
    assert subject._candidate_evidence_tasks == set()


@pytest.mark.asyncio
async def test_shutdown_flush_waits_bounded_then_abandons_loudly(monkeypatch, fast_retry, caplog):
    executor = fast_retry
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._candidate_evidence_tasks = set()
    persisted = []

    def persist(_factory, evidence, *, logger):
        if evidence["live_strategy_id"] == 1:
            persisted.append(1)
            return True
        return False  # never lands: retried until the flush gives up

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_RETRY_BASE_S", 0.2)
    monkeypatch.setattr(executor, "CANDIDATE_EVIDENCE_RETRY_MAX_S", 1.0)
    good = subject._schedule_candidate_evidence_write(_receipt(strategy_id=1))
    bad = subject._schedule_candidate_evidence_write(_receipt(strategy_id=2))

    started = time.monotonic()
    await subject._flush_candidate_evidence_writes(0.3)
    await asyncio.gather(good, bad, return_exceptions=True)

    assert time.monotonic() - started < 1.5
    assert good.result() is True and persisted == [1]
    assert bad.cancelled()
    assert "candidate_decision_evidence_flush_incomplete: pending=1" in caplog.text
    assert "reason=cancelled" in caplog.text
