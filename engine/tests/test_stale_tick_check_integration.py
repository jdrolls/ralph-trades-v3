"""Integration tests for the executor's _check_stale_ticks seam (#571 Ask #2).

The pure detector is covered by test_stale_tick_detector.py; this file covers the
ORCHESTRATION seam in executor._check_stale_ticks where the two blocking bugs in
PR #902's first cut lived and where the isolated tests could not reach:
  * the `text(...)` SQL builder must be imported (else NameError, swallowed by the
    method's broad except -> feature silently dead every recovery cycle), and
  * `should_fire` is async and MUST be awaited (an un-awaited coroutine is always
    truthy -> dedup fully bypassed).

Requires the real executor import (ib_async) — runs on the VPS venv.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("ib_async")
pd = pytest.importorskip("pandas")

from src.live import executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def _bars_df(last_bar_utc):
    """Replicate the REAL md_feed.get_bars() return shape: a pd.DataFrame indexed
    by a UTC-naive DatetimeIndex (NOT a list of dicts). Using the true shape is
    load-bearing — a list-of-dicts stub would pass even against the broken
    `if bars: bars[-1].get(...)` extraction (Verifier-Fidelity)."""
    idx = pd.DatetimeIndex([pd.Timestamp(last_bar_utc).tz_localize(None)])
    return pd.DataFrame(
        {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1]},
        index=idx,
    )


def _make_executor(strategies, md_bars):
    ex = object.__new__(StrategyExecutor)
    ex.strategies = strategies
    ex._stale_tick_suspect_roots = set()
    ex._stale_tick_suspect_contracts = set()
    ex._stale_tick_suspect_counts = {}
    ex._nt_contract_key_for_strategy = lambda s: f"{s.instrument_id.replace('.v.0', '')} 06-26"
    md = mock.MagicMock()
    md.is_ready.return_value = True
    # md_bars maps instrument_id -> last IBKR bar UTC datetime; return the real
    # DataFrame shape get_bars produces (empty DataFrame when absent).
    md.get_bars.side_effect = lambda inst, limit=1, include_in_progress=False: (
        _bars_df(md_bars[inst]) if inst in md_bars and md_bars[inst] is not None
        else pd.DataFrame()
    )
    ex.md_feed = md
    return ex


def _fake_get_db(rows):
    @contextlib.contextmanager
    def _cm():
        db = mock.MagicMock()
        db.execute.return_value.fetchall.return_value = rows
        yield db
    return _cm


def _row(instrument, last_tick_utc):
    return SimpleNamespace(instrument=instrument, last_tick_utc=last_tick_utc)


def _run(ex, rows, *, should_fire_ret=True, get_db=None):
    notify = mock.AsyncMock()
    ex._notify_stale_tick_suspect = notify
    sf = mock.AsyncMock(return_value=should_fire_ret)
    gdb = get_db if get_db is not None else _fake_get_db(rows)
    settings = SimpleNamespace(
        ralph_stale_tick_detection_enabled=True,
        ralph_stale_tick_nt_threshold_seconds=60.0,
        ralph_stale_tick_ibkr_fresh_max_age_seconds=60.0,
        ralph_stale_tick_persistence_probes=2,
    )
    with mock.patch.object(ex_mod, "get_db", gdb), \
         mock.patch("src.config.get_settings", return_value=settings), \
         mock.patch("src.live._alert_dedup.should_fire", sf):
        asyncio.run(ex._check_stale_ticks())
    return notify, sf


def test_first_stale_probe_tracks_suspect_but_does_not_page():
    # The first suspect probe should update executor state only. It must not page
    # or mutate dedup until the second consecutive stale probe.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert sf.await_count == 0                     # first suspect probe must not mutate dedup
    assert ex._stale_tick_suspect_roots == {"GC"}
    assert ex._stale_tick_suspect_counts == {"GC": 1}


def test_second_consecutive_stale_probe_sends_one_rollup_and_awaits_dedup():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0"), SimpleNamespace(instrument_id="NQ.v.0")],
        {
            "GC.v.0": now - timedelta(seconds=5),
            "NQ.v.0": now - timedelta(seconds=6),
        },
    )
    rows = [
        _row("GC 06-26", now - timedelta(seconds=300)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert sf.await_count == 0
    assert ex._stale_tick_suspect_roots == {"GC", "NQ"}
    assert ex._stale_tick_suspect_counts == {"GC": 1, "NQ": 1}

    notify, sf = _run(ex, rows)
    assert notify.await_count == 1
    assert sf.await_count == 1                     # proves the await (async should_fire)
    assert sf.await_args.args == ("stale_tick_suspect", "rollup")
    assert sf.await_args.kwargs == {"window_minutes": 30}
    assert ex._stale_tick_suspect_roots == {"GC", "NQ"}
    assert ex._stale_tick_suspect_contracts == {"GC 06-26", "NQ 06-26"}
    assert ex._stale_tick_suspect_counts == {"GC": 2, "NQ": 2}
    (findings, _thresh) = notify.await_args.args
    assert [f.root for f in findings] == ["GC", "NQ"]
    assert [f.nt_contract for f in findings] == ["GC 06-26", "NQ 06-26"]


def test_dedup_suppresses_persistent_rollup_repeat():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=300))]
    notify, sf = _run(ex, rows)  # first suspect probe tracks only
    assert notify.await_count == 0
    assert sf.await_count == 0
    notify, sf = _run(ex, rows, should_fire_ret=False)  # dedup says "already fired"
    assert notify.await_count == 0                 # suppressed
    assert sf.await_count == 1                      # but the dedup WAS consulted+awaited
    assert ex._stale_tick_suspect_roots == {"GC"}   # suspect set still tracked
    assert ex._stale_tick_suspect_counts == {"GC": 2}


def test_cleared_root_resets_count_without_clearing_persistent_sibling():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0"), SimpleNamespace(instrument_id="NQ.v.0")],
        {
            "GC.v.0": now - timedelta(seconds=5),
            "NQ.v.0": now - timedelta(seconds=6),
        },
    )
    stale_rows = [
        _row("GC 06-26", now - timedelta(seconds=300)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    _run(ex, stale_rows)
    assert ex._stale_tick_suspect_counts == {"GC": 1, "NQ": 1}

    gc_cleared_rows = [
        _row("GC 06-26", now - timedelta(seconds=10)),
        _row("NQ 06-26", now - timedelta(seconds=240)),
    ]
    notify, sf = _run(ex, gc_cleared_rows)
    assert notify.await_count == 1
    assert sf.await_args.args == ("stale_tick_suspect", "rollup")
    assert ex._stale_tick_suspect_roots == {"NQ"}
    assert ex._stale_tick_suspect_counts == {"NQ": 2}


def test_fresh_heartbeat_no_alarm():
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    rows = [_row("GC 06-26", now - timedelta(seconds=10))]  # fresh NT tick
    notify, sf = _run(ex, rows)
    assert notify.await_count == 0
    assert ex._stale_tick_suspect_roots == set()
    assert ex._stale_tick_suspect_counts == {}


def test_empty_heartbeats_failsafe_no_alarm():
    # Fail-safe seam: empty nt_tick_heartbeats (addon not deployed) -> zero alarms.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )
    notify, sf = _run(ex, rows=[])
    assert notify.await_count == 0
    assert ex._stale_tick_suspect_roots == set()


def test_db_query_failure_is_failsafe_silent():
    # A DB error must not crash the recovery loop and must not fire an alarm.
    now = datetime.now(timezone.utc)
    ex = _make_executor(
        [SimpleNamespace(instrument_id="GC.v.0")],
        {"GC.v.0": now - timedelta(seconds=5)},
    )

    @contextlib.contextmanager
    def _boom():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    notify, sf = _run(ex, rows=[], get_db=_boom)
    assert notify.await_count == 0  # no crash, no alarm


def test_stale_tick_entry_gate_default_off_fail_open():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"GC"}
    ex._stale_tick_suspect_contracts = {"GC 06-26"}
    ex._nt_contract_key_for_strategy = lambda _s: "GC 06-26"
    strategy = SimpleNamespace(id=1, instrument_id="GC.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=SimpleNamespace()):
        assert ex._stale_tick_entry_block(strategy) is None


def test_stale_tick_entry_gate_blocks_exact_suspect_contract_only():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"SI"}
    ex._stale_tick_suspect_contracts = {"SI 07-26"}
    strategy = SimpleNamespace(id=1, instrument_id="SI.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True)):
        ex._nt_contract_key_for_strategy = lambda _s: "SI 09-26"
        assert ex._stale_tick_entry_block(strategy) is None
        ex._nt_contract_key_for_strategy = lambda _s: "SI 07-26"
        assert ex._stale_tick_entry_block(strategy) == "stale_tick_suspect"


def test_stale_tick_entry_gate_unresolved_contract_is_unknown_not_root_blocked():
    ex = object.__new__(StrategyExecutor)
    ex._stale_tick_suspect_roots = {"SI"}
    ex._stale_tick_suspect_contracts = set()
    ex._nt_contract_key_for_strategy = lambda _s: ""
    strategy = SimpleNamespace(id=1, instrument_id="SI.v.0", live_instrument_id=None)
    with mock.patch("src.config.get_settings", return_value=SimpleNamespace(ralph_stale_tick_entry_gate_enabled=True)):
        assert ex._stale_tick_entry_block(strategy) is None
