"""issue #448: unit tests for the instrument-dark watchdog (_check_dark_instruments).

Locks the contracts that, if broken, silently re-arm the MNQ-2026-06-01 outage:
  - frozen newest bar for > threshold during session  -> alert fires exactly once
  - advancing bars                                     -> no alert + recovery acks dedup
  - bench (SimRalph-) strategy                         -> never alerts
  - CME maintenance hour (17 ET)                       -> skipped

Pattern (per pr-test-analyzer): StrategyExecutor.__new__ (no broker constructors),
SimpleNamespace strategy proxies + SimpleNamespace md_feed, _time_mod.monotonic and
the module-level datetime monkeypatched for determinism, _notify_instrument_dark
stubbed as AsyncMock to sidestep src.config/Telegram, and _alert_dedup.acknowledge
patched at the source module (the methods import it lazily).
"""
from datetime import datetime as _dt, time as _time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

pytest.importorskip("ib_async")

import src.live.executor as ex_mod
from src.live.executor import StrategyExecutor, ET


def _df(ts):
    return pd.DataFrame([{"Close": 1.0}], index=pd.DatetimeIndex([ts]))


class _FixedDatetime:
    """datetime stand-in whose now() returns a fixed in-session, non-maintenance ET time."""

    _fixed = _dt(2026, 6, 1, 12, 0, 0, tzinfo=ET)  # 12:00 ET Mon — in RTH, hour != 17

    @classmethod
    def now(cls, tz=None):
        return cls._fixed if tz is None else cls._fixed.astimezone(tz)


def _live_strategy(instr="MNQ.v.0", active=True, account="SimCT-Apex-1"):
    return SimpleNamespace(
        id=1, winner_name="W", broker_account_name=account,
        instrument_id=instr, live_instrument_id=None,
        session=SimpleNamespace(is_active=lambda dt=None: active),
    )


def _executor(strategies, bars):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.strategies = strategies
    ex._dark_watch = {}
    ex._dark_watch_active = set()
    ex._dark_watch_last_check = 0.0
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=bars))
    ex._notify_instrument_dark = AsyncMock()
    return ex


async def test_frozen_bar_alerts_once_after_threshold(monkeypatch):
    monkeypatch.setattr(ex_mod, "datetime", _FixedDatetime)
    clock = {"t": 1000.0}
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock["t"])
    ex = _executor([_live_strategy()], _df("2026-06-01 12:00"))

    await ex._check_dark_instruments()                 # pass 1: seed, no alert
    ex._notify_instrument_dark.assert_not_called()

    clock["t"] = 1000.0 + 601.0                          # > 600s later, same frozen bar
    await ex._check_dark_instruments()                 # pass 2: fire exactly once
    ex._notify_instrument_dark.assert_awaited_once()
    assert "MNQ.v.0" in ex._dark_watch_active


async def test_advancing_bar_no_alert_and_acks_recovery(monkeypatch):
    monkeypatch.setattr(ex_mod, "datetime", _FixedDatetime)
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ack = AsyncMock()
    monkeypatch.setattr("src.live._alert_dedup.acknowledge", ack)

    ex = _executor([_live_strategy()], _df("2026-06-01 12:01"))
    ex._dark_watch_active.add("MNQ.v.0")                  # prior dark episode to clear
    ex._dark_watch["MNQ.v.0"] = (pd.Timestamp("2026-06-01 12:00"), 0.0)

    await ex._check_dark_instruments()
    ex._notify_instrument_dark.assert_not_called()
    ack.assert_awaited_once()                              # recovery acked the dedup row
    assert "MNQ.v.0" not in ex._dark_watch_active


async def test_bench_strategy_never_alerts(monkeypatch):
    monkeypatch.setattr(ex_mod, "datetime", _FixedDatetime)
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 9000.0)
    ex = _executor([_live_strategy(account="SimRalph-6")], _df("2026-06-01 12:00"))
    ex._dark_watch["MNQ.v.0"] = (pd.Timestamp("2026-06-01 12:00"), 0.0)  # already frozen
    await ex._check_dark_instruments()
    ex._notify_instrument_dark.assert_not_called()


async def test_cme_maintenance_hour_skips(monkeypatch):
    class _MaintDatetime(_FixedDatetime):
        _fixed = _dt(2026, 6, 1, 17, 30, 0, tzinfo=ET)   # 17:30 ET — CME maintenance

    monkeypatch.setattr(ex_mod, "datetime", _MaintDatetime)
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 9000.0)
    ex = _executor([_live_strategy()], _df("2026-06-01 12:00"))
    ex._dark_watch["MNQ.v.0"] = (pd.Timestamp("2026-06-01 12:00"), 0.0)  # already frozen
    await ex._check_dark_instruments()
    ex._notify_instrument_dark.assert_not_called()
