"""Hermetic tests for issue #1694: off-loop DB waits on the live hot path.

No live Postgres. Fakes replace get_db / get_db_bounded. StrategyExecutor is
constructed via __new__ so IBKR/network constructors never run.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.live.executor import StrategyExecutor
from src.tradovate.ibkr_feed import IBKRFeed, LIVE_BARS_QUEUE_MAX


ENGINE_ROOT = Path(__file__).resolve().parents[1]
CONN_SRC = (ENGINE_ROOT / "src/database/connection.py").read_text()
EXEC_SRC = (ENGINE_ROOT / "src/live/executor.py").read_text()
FEED_SRC = (ENGINE_ROOT / "src/tradovate/ibkr_feed.py").read_text()


class _EmptyBars:
    empty = True
    index = []
    iloc = {}


class _Iloc:
    def __init__(self, close: float) -> None:
        self._close = close

    def __getitem__(self, idx):  # iloc[-1] -> row mapping
        return {"Close": self._close}


class _FakeBars:
    empty = False

    def __init__(self, ts, close: float) -> None:
        self.index = [ts]
        self.iloc = _Iloc(close)


def _strategy(sid: int = 10, instrument_id: str = "ES.v.0") -> SimpleNamespace:
    return SimpleNamespace(
        id=sid,
        instrument_id=instrument_id,
        point_value=50.0,
        unrealized_pnl=99.0,
        session=None,
    )


def _pos(pid: int, strategy_id: int = 10, qty: int = 1, entry: float = 100.0):
    return SimpleNamespace(
        id=pid,
        live_strategy_id=strategy_id,
        quantity=qty,
        avg_entry_price=entry,
        contract_symbol="ES",
        entry_v0_mark=None,
        opened_at=None,
        current_price=None,
        unrealized_pnl=None,
    )


def _stub_executor(strategies=None, bars_by_instrument=None) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.strategies = list(strategies or [])
    mapping = bars_by_instrument or {}

    def _get_bars(instrument_id, limit=1):
        return mapping.get(instrument_id, _EmptyBars())

    ex.md_feed = SimpleNamespace(get_bars=_get_bars)
    ex._last_position_mark_bar_ts = {}
    ex._basis_drift_last_alert = {}
    ex._basis_drift_tasks = set()
    return ex


class _RecordingSession:
    def __init__(self) -> None:
        self.ops: list[tuple[str, dict | None]] = []
        self._positions = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.ops.append((sql, params))
        if "SELECT" in sql.upper() and "live_positions" in sql.lower():
            return SimpleNamespace(fetchall=lambda: list(self._positions))
        return SimpleNamespace(rowcount=1, fetchall=lambda: [])


def _patch_bounded(monkeypatch, sessions: list, positions: list):
    @contextmanager
    def bounded(*_a, **_k):
        sess = _RecordingSession()
        sess._positions = positions
        sessions.append(sess)
        yield sess

    monkeypatch.setattr("src.live.executor.get_db_bounded", bounded)
    return bounded


# --------------------------------------------------------------------------
# 1. Slow SQL does not stall the loop
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slow_sql_does_not_stall_the_loop():
    ex = _stub_executor()

    def slow_select():
        time.sleep(0.25)
        return []

    ex._select_open_positions = slow_select

    ticks = {"n": 0}
    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            ticks["n"] += 1
            await asyncio.sleep(0.02)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.03)
    before = ticks["n"]
    await ex._update_position_prices()
    after = ticks["n"]
    stop.set()
    await task
    assert after - before >= 5, (
        f"event loop stalled during price-refresh SQL (delta={after - before})"
    )


@pytest.mark.asyncio
async def test_select_failure_preserves_unrealized_and_does_not_raise():
    strat = _strategy()
    strat.unrealized_pnl = 77.0
    ex = _stub_executor(strategies=[strat])

    def boom():
        raise RuntimeError("statement timeout")

    ex._select_open_positions = boom
    await ex._update_position_prices()
    assert strat.unrealized_pnl == 77.0


# --------------------------------------------------------------------------
# 2. Unchanged bar timestamp skips the UPDATE; in-memory pnl still updates
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unchanged_bar_timestamp_skips_update(monkeypatch):
    ts = datetime(2026, 5, 22, 16, 0)
    strat = _strategy()
    positions = [_pos(1)]
    bars_box = {"ES.v.0": _FakeBars(ts, 101.0)}
    ex = _stub_executor(strategies=[strat], bars_by_instrument=bars_box)
    sessions: list[_RecordingSession] = []
    _patch_bounded(monkeypatch, sessions, positions)

    await ex._update_position_prices()
    first_updates = [
        op
        for s in sessions
        for op in s.ops
        if "UPDATE" in op[0].upper() and "live_positions" in op[0].lower()
    ]
    assert len(first_updates) == 1
    assert strat.unrealized_pnl == 50.0  # (101-100)*1*50

    sessions.clear()
    bars_box["ES.v.0"] = _FakeBars(ts, 102.0)  # price moved, timestamp same
    await ex._update_position_prices()
    second_updates = [
        op
        for s in sessions
        for op in s.ops
        if "UPDATE" in op[0].upper() and "live_positions" in op[0].lower()
    ]
    assert second_updates == []
    assert strat.unrealized_pnl == 100.0  # (102-100)*1*50 still accumulated

    sessions.clear()
    bars_box["ES.v.0"] = _FakeBars(datetime(2026, 5, 22, 16, 1), 102.0)
    await ex._update_position_prices()
    third_updates = [
        op
        for s in sessions
        for op in s.ops
        if "UPDATE" in op[0].upper() and "live_positions" in op[0].lower()
    ]
    assert len(third_updates) == 1


# --------------------------------------------------------------------------
# 3. Eligible marks are batched into ONE get_db_bounded session
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eligible_marks_are_batched_in_one_session(monkeypatch):
    ts_a = datetime(2026, 5, 22, 16, 0)
    ts_b = datetime(2026, 5, 22, 16, 0)
    s1 = _strategy(10, "ES.v.0")
    s2 = _strategy(20, "NQ.v.0")
    s2.point_value = 20.0
    positions = [_pos(1, 10), _pos(2, 20, entry=200.0)]
    bars = {
        "ES.v.0": _FakeBars(ts_a, 101.0),
        "NQ.v.0": _FakeBars(ts_b, 201.0),
    }
    ex = _stub_executor(strategies=[s1, s2], bars_by_instrument=bars)
    sessions: list[_RecordingSession] = []
    _patch_bounded(monkeypatch, sessions, positions)
    await ex._update_position_prices()
    update_sessions = [
        s
        for s in sessions
        if any(
            "UPDATE" in op[0].upper() and "live_positions" in op[0].lower()
            for op in s.ops
        )
    ]
    assert len(update_sessions) == 1, (
        f"expected one UPDATE session, got {len(update_sessions)}"
    )
    update_ops = [
        op
        for op in update_sessions[0].ops
        if "UPDATE" in op[0].upper() and "live_positions" in op[0].lower()
    ]
    assert len(update_ops) == 2
    written_ids = {op[1]["id"] for op in update_ops}
    assert written_ids == {1, 2}
    assert all("closed_at IS NULL" in op[0] for op in update_ops)


# --------------------------------------------------------------------------
# 4. Pre-send failure still blocks entry
# --------------------------------------------------------------------------


def test_presend_to_thread_before_execute_crosstrade():
    src = inspect.getsource(StrategyExecutor._send_order_now)
    thread_at = src.find("await asyncio.to_thread(self._quarantine_unconfirmed_entry")
    if thread_at == -1:
        # #2134: the claim is offloaded through the cancellation-safe wrapper,
        # which runs it via asyncio.to_thread under shield.
        thread_at = src.find("await StrategyExecutor._offload_through_cancel(\n"
                             "                        self._quarantine_unconfirmed_entry")
        assert "asyncio.to_thread(" in inspect.getsource(StrategyExecutor._offload_through_cancel)
    exec_at = src.find("self._execute_crosstrade")
    assert thread_at != -1, "pre-send persist must be offloaded via asyncio.to_thread"
    assert exec_at != -1
    assert thread_at < exec_at, "quarantine must complete before _execute_crosstrade"
    assert "if not self._quarantine_unconfirmed_entry(" not in src


def test_quarantine_returns_false_on_db_exception(monkeypatch):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    strategy = SimpleNamespace(id=7, orphan_quarantined_at=None)

    @contextmanager
    def boom():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr("src.live.executor.get_db_bounded", boom)
    assert ex._quarantine_unconfirmed_entry(strategy, "ES.v.0", 0) is False
    assert strategy.orphan_quarantined_at is None


# --------------------------------------------------------------------------
# 5. Timeouts exist
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closed_position_is_not_stamped_after_skipped_update(monkeypatch):
    """A close that wins the race must not be recorded as a successful mark."""
    ts = datetime(2026, 5, 22, 16, 0)
    strat = _strategy()
    positions = [_pos(1)]
    ex = _stub_executor(
        strategies=[strat], bars_by_instrument={"ES.v.0": _FakeBars(ts, 101.0)}
    )
    sessions: list[_RecordingSession] = []
    _patch_bounded(monkeypatch, sessions, positions)

    def skip_closed(marks):
        return []  # rowcount 0 — position closed between SELECT and UPDATE

    ex._batch_update_position_marks = skip_closed
    await ex._update_position_prices()
    assert 1 not in ex._last_position_mark_bar_ts


def test_apply_hot_path_timeouts_rejects_invalid_duration():
    from src.database.connection import apply_hot_path_timeouts

    class _Sess:
        def execute(self, *_a, **_k):
            raise AssertionError("invalid duration must not reach SQL")

    with pytest.raises(ValueError, match="invalid statement_timeout"):
        apply_hot_path_timeouts(_Sess(), statement_timeout="1; DROP TABLE live_positions")
    with pytest.raises(ValueError, match="invalid lock_timeout"):
        apply_hot_path_timeouts(_Sess(), lock_timeout="abc")


def test_hot_path_timeouts_exist_in_source():
    assert "connect_timeout" in CONN_SRC
    assert 'connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS}' in CONN_SRC
    assert 'connect_args={"timeout": CONNECT_TIMEOUT_SECONDS}' in CONN_SRC
    assert "set_config('statement_timeout'" in CONN_SRC or "SET LOCAL statement_timeout" in CONN_SRC
    assert "def apply_hot_path_timeouts" in CONN_SRC
    assert "def get_db_bounded" in CONN_SRC
    assert "set_config(" in CONN_SRC

    update_src = inspect.getsource(StrategyExecutor._update_position_prices)
    select_src = inspect.getsource(StrategyExecutor._select_open_positions)
    batch_src = inspect.getsource(StrategyExecutor._batch_update_position_marks)
    combined = update_src + select_src + batch_src
    assert "get_db_bounded" in combined or "apply_hot_path_timeouts" in combined
    assert "get_db_bounded" in FEED_SRC or "apply_hot_path_timeouts" in FEED_SRC
    assert "_flush_live_bars_batch" in FEED_SRC
    qsrc = inspect.getsource(StrategyExecutor._quarantine_unconfirmed_entry)
    assert "get_db_bounded" in qsrc
    assert "PRE_SEND_STATEMENT_TIMEOUT" in qsrc
    assert "with get_db() as db:" not in qsrc


# --------------------------------------------------------------------------
# 6. Live-bars overflow is visible
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_bars_overflow_is_visible(caplog):
    feed = IBKRFeed()
    feed._ensure_live_bars_drain_task = lambda: None
    rec = {
        "timestamp": datetime(2026, 5, 22, 16, 0),
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 10,
    }
    caplog.set_level(logging.WARNING)
    for _ in range(LIVE_BARS_QUEUE_MAX + 1):
        feed._record_live_bars("ES.v.0", [rec], source="live")
    assert feed._live_bars_overflow_count > 0
    assert feed._live_bars_backlog == LIVE_BARS_QUEUE_MAX
    assert any("live_bars_audit_overflow" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------
# 7. Heartbeat log includes event_loop_lag_ms
# --------------------------------------------------------------------------


def test_heartbeat_log_includes_event_loop_lag_ms():
    src = inspect.getsource(StrategyExecutor._heartbeat_loop)
    assert "event_loop_lag_ms=%.1f" in src
    assert "self._event_loop_lag_ms" in src
    assert "await asyncio.sleep(30)" in src
