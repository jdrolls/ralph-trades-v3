"""Issue #1315 (wave 5 of #1310): the money-path alert paths actually write rows.

`test_alert_fires_audit.py` pins the helper's contract and statically proves no
Telegram sender is missing a `record_fire` call. That guard cannot see whether the
call is reached, whether it carries the right outcome, or whether the row survives
the thread hop the risk gate performs. These tests exercise the real functions.

Three shapes are covered, one per way an alert can end:

  * dedup suppression — the row #1311 needs most, and the one an early-return is
    most likely to skip;
  * a successful send — `delivered=True` plus the message hash;
  * a transport failure — `delivered=False`, with the alert path's own swallow of
    the exception unchanged.

Plus the risk manager's off-loop page, which is the one caller that cannot find the
event loop itself: `_post_unloaded_persistent_telegram` runs on a daemon thread, so
without the loop captured by its spawner every row it writes would be dropped.
"""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live import _alert_audit  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


class _CapturingInsert:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def __call__(self, row: dict) -> None:
        self.rows.append(row)


@pytest.fixture
def capture(monkeypatch):
    """Replace the DB write with an in-memory capture — no Postgres, ever."""
    capturing = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capturing)
    _alert_audit._pending.clear()
    yield capturing
    _alert_audit._pending.clear()


async def _drain() -> None:
    """Let every scheduled audit task run to completion."""
    for _ in range(5):
        await asyncio.sleep(0)


def _settings() -> SimpleNamespace:
    return SimpleNamespace(telegram_bot_token="token", telegram_chat_id="chat")


@pytest.mark.asyncio
async def test_dedup_suppressed_alert_still_appends_a_drop_row(capture):
    """AC1: a suppressed fire is a fire — it must reach the ledger."""
    ex = StrategyExecutor.__new__(StrategyExecutor)

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=False)):
        await ex._notify_critical_task_down("feed_recovery_loop", "task exited")
    await _drain()

    assert len(capture.rows) == 1
    row = capture.rows[0]
    assert row["alert_type"] == "critical_task_down"
    assert row["subject_id"] == "feed_recovery_loop"
    assert row["delivery_action"] == "drop"
    assert row["delivered"] is False
    assert row["source"] == "engine/src/live/executor.py"


@pytest.mark.asyncio
async def test_delivered_alert_appends_one_immediate_row_with_the_message_hash(capture):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    client = AsyncMock()
    client.__aenter__.return_value = client

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch(
        "src.config.get_settings", return_value=_settings()
    ), patch("httpx.AsyncClient", return_value=client):
        await ex._notify_critical_task_down("feed_recovery_loop", "task exited")
    await _drain()

    client.post.assert_awaited_once()
    sent_text = client.post.await_args.kwargs["json"]["text"]

    assert len(capture.rows) == 1
    row = capture.rows[0]
    assert row["delivery_action"] == "immediate"
    assert row["delivered"] is True
    assert row["message_hash"] == hashlib.sha256(sent_text.encode()).hexdigest()


@pytest.mark.asyncio
async def test_failed_transport_is_recorded_as_undelivered(capture):
    """The alert path keeps swallowing the error; the ledger records the loss."""
    ex = StrategyExecutor.__new__(StrategyExecutor)

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch(
        "src.config.get_settings", return_value=_settings()
    ), patch("httpx.AsyncClient", side_effect=RuntimeError("network down")):
        # Must NOT raise — #1315 AC2: alerting behaviour is unchanged.
        await ex._notify_critical_task_down("feed_recovery_loop", "task exited")
    await _drain()

    assert len(capture.rows) == 1
    assert capture.rows[0]["delivered"] is False
    assert capture.rows[0]["delivery_action"] == "immediate"


@pytest.mark.asyncio
async def test_missing_credentials_records_a_drop_row(capture):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    blank = SimpleNamespace(telegram_bot_token="", telegram_chat_id="")

    with patch("src.live._alert_dedup.should_fire", AsyncMock(return_value=True)), patch(
        "src.config.get_settings", return_value=blank
    ):
        await ex._notify_critical_task_down("feed_recovery_loop", "task exited")
    await _drain()

    assert len(capture.rows) == 1
    assert capture.rows[0]["delivery_action"] == "drop"
    assert capture.rows[0]["delivered"] is False


@pytest.mark.asyncio
async def test_risk_gate_page_survives_the_thread_hop(capture, monkeypatch):
    """The risk manager's page is sent from a daemon thread — its row must still land.

    This is the regression test for the failure mode that makes wave 5 pointless for
    `risk.py`: the worker thread has no running loop, so a `record_fire` that tries to
    discover one itself logs `alert_fires_skipped_no_loop` and writes nothing at all.
    """
    import sys

    from src.live import risk as risk_mod

    posted: list[str] = []

    class _FakeRequests:
        @staticmethod
        def post(url, json=None, timeout=None):
            posted.append(json["text"])
            return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
    monkeypatch.setattr(
        sys.modules["src.config"], "get_settings", lambda: _settings()
    )

    # Called from ON the event loop, exactly as can_trade() does.
    risk_mod._send_unloaded_persistent_telegram(278, 900.0)

    # The POST happens on a daemon thread; give it real time, then drain the loop.
    for _ in range(100):
        if posted and capture.rows:
            break
        await asyncio.sleep(0.05)

    assert posted, "risk page never sent"
    assert len(capture.rows) == 1, (
        "risk-gate page produced no alert_fires row — the executor loop was not "
        "handed to the worker thread (#1315)"
    )
    row = capture.rows[0]
    assert row["source"] == "engine/src/live/risk.py"
    assert row["alert_type"] == "unloaded_persistent"
    assert row["subject_id"] == "278"
    assert row["delivered"] is True
    assert row["message_hash"] == hashlib.sha256(posted[0].encode()).hexdigest()
