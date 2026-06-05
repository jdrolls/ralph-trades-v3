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
import asyncio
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
    ex.md_feed = SimpleNamespace(
        get_bars=MagicMock(return_value=bars),
        resubscribe_instrument=AsyncMock(return_value=True),
    )
    ex._notify_instrument_dark = AsyncMock()
    # issue #448 Layer 2: stub the recovery helper by default so the detection
    # tests stay isolated from src.config/get_settings; the recovery-specific
    # tests below exercise the real _recover_dark_instrument directly.
    ex._recover_dark_instrument = AsyncMock()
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


# ---------------------------------------------------------------------------
# issue #448 Layer 2: RECOVERY — advancing-bar resubscribe.
# Locks the contracts that, if broken, re-arm the MNQ-2026-06-01 outage on the
# recovery side: a detected-dark instrument must be RESUBSCRIBED (not just
# alerted), cooldown-gated against IB-Gateway thrash, kill-switchable, and
# exception-safe so recovery can never crash the watchdog.
# ---------------------------------------------------------------------------

def _settings(enabled=True, cooldown=300):
    return SimpleNamespace(
        ralph_dark_instrument_recovery_enabled=enabled,
        ralph_watchdog_resubscribe_cooldown_seconds=cooldown,
    )


def _recover_executor(monkeypatch, *, enabled=True, cooldown=300,
                      resub_return=True, resub_side_effect=None, settings_error=False):
    """Executor wired to exercise the REAL _recover_dark_instrument."""
    if settings_error:
        def _boom():
            raise RuntimeError("settings unavailable")
        monkeypatch.setattr("src.config.get_settings", _boom)
    else:
        monkeypatch.setattr("src.config.get_settings", lambda: _settings(enabled, cooldown))
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.md_feed = SimpleNamespace(
        resubscribe_instrument=AsyncMock(
            return_value=resub_return, side_effect=resub_side_effect,
        ),
    )
    # Stub the escalation notifier so failure tests don't hit src.config/Telegram.
    ex._notify_dark_recovery_failing = AsyncMock()
    return ex


async def test_dark_invokes_recovery(monkeypatch):
    # ISC-1: a detected-dark instrument routes through _recover_dark_instrument.
    monkeypatch.setattr(ex_mod, "datetime", _FixedDatetime)
    clock = {"t": 1000.0}
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock["t"])
    ex = _executor([_live_strategy()], _df("2026-06-01 12:00"))

    await ex._check_dark_instruments()                 # seed
    clock["t"] = 1000.0 + 601.0                          # > 600s, same frozen bar
    await ex._check_dark_instruments()                 # dark -> alert + recovery

    ex._notify_instrument_dark.assert_awaited_once()
    ex._recover_dark_instrument.assert_awaited_once_with("MNQ.v.0")


async def test_recover_resubscribes_when_enabled(monkeypatch):
    # ISC-1: recovery resubscribes the dark instrument and records the ledger;
    # a successful resubscribe clears any failure streak.
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _recover_executor(monkeypatch)
    ex._dark_recovery_failures = {"MNQ.v.0": 2}            # prior failures to clear
    await ex._recover_dark_instrument("MNQ.v.0")
    ex.md_feed.resubscribe_instrument.assert_awaited_once_with("MNQ.v.0")
    assert ex._watchdog_resubscribe_last_at["MNQ.v.0"] == 5000.0
    assert "MNQ.v.0" not in ex._dark_recovery_failures     # streak cleared on success
    ex._notify_dark_recovery_failing.assert_not_awaited()


async def test_recover_cooldown_gated(monkeypatch):
    # ISC-2: within the cooldown window, no second resubscribe; after it, yes.
    clock = {"t": 5000.0}
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock["t"])
    ex = _recover_executor(monkeypatch, cooldown=300)

    await ex._recover_dark_instrument("MNQ.v.0")          # fires
    clock["t"] = 5000.0 + 100.0                            # 100s later — inside cooldown
    await ex._recover_dark_instrument("MNQ.v.0")          # suppressed
    assert ex.md_feed.resubscribe_instrument.await_count == 1

    clock["t"] = 5000.0 + 400.0                            # 400s later — past cooldown
    await ex._recover_dark_instrument("MNQ.v.0")          # fires again
    assert ex.md_feed.resubscribe_instrument.await_count == 2


async def test_recover_shares_stale_path_ledger(monkeypatch):
    # ISC-2: the dark-path honors a cooldown already set by the stale-path
    # (shared _watchdog_resubscribe_last_at) — no double-resubscribe.
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5200.0)
    ex = _recover_executor(monkeypatch, cooldown=300)
    ex._watchdog_resubscribe_last_at = {"MNQ.v.0": 5000.0}  # stale-path fired 200s ago
    await ex._recover_dark_instrument("MNQ.v.0")
    ex.md_feed.resubscribe_instrument.assert_not_awaited()


async def test_recover_kill_switch_disables(monkeypatch):
    # ISC-5: kill-switch off -> recovery is a no-op (detection still ran upstream).
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _recover_executor(monkeypatch, enabled=False)
    await ex._recover_dark_instrument("MNQ.v.0")
    ex.md_feed.resubscribe_instrument.assert_not_awaited()


async def test_recover_swallows_resubscribe_exception(monkeypatch):
    # ISC-3: a resubscribe exception is swallowed — recovery never crashes the
    # watchdog. Ledger is still written (so the failure honors the cooldown) and
    # the failure streak increments.
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _recover_executor(monkeypatch, resub_side_effect=RuntimeError("ib down"))
    await ex._recover_dark_instrument("MNQ.v.0")           # must NOT raise
    assert ex._watchdog_resubscribe_last_at["MNQ.v.0"] == 5000.0
    assert ex._dark_recovery_failures["MNQ.v.0"] == 1


async def test_recover_swallows_timeout(monkeypatch):
    # ISC-3 / silent-failure-hunter HIGH: a hung resubscribe times out (15s
    # wait_for) and is swallowed — never stalls the heartbeat. Counts as a failure.
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _recover_executor(monkeypatch, resub_side_effect=asyncio.TimeoutError())
    await ex._recover_dark_instrument("MNQ.v.0")           # must NOT raise
    assert ex._dark_recovery_failures["MNQ.v.0"] == 1
    assert ex._watchdog_resubscribe_last_at["MNQ.v.0"] == 5000.0


async def test_recover_false_increments_and_escalates(monkeypatch):
    # pr-test-analyzer gap + silent-failure-hunter HIGH: resubscribe returning
    # False increments the streak; after _DARK_RECOVERY_ESCALATE_AFTER
    # consecutive failures a distinct escalation alert fires.
    monkeypatch.setattr(ex_mod, "_DARK_RECOVERY_ESCALATE_AFTER", 2)
    clock = {"t": 5000.0}
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: clock["t"])
    ex = _recover_executor(monkeypatch, cooldown=300, resub_return=False)

    await ex._recover_dark_instrument("MNQ.v.0")           # fail #1 — no escalation yet
    ex._notify_dark_recovery_failing.assert_not_awaited()
    assert ex._dark_recovery_failures["MNQ.v.0"] == 1

    clock["t"] = 5000.0 + 400.0                            # past cooldown
    await ex._recover_dark_instrument("MNQ.v.0")           # fail #2 — escalate
    assert ex._dark_recovery_failures["MNQ.v.0"] == 2
    ex._notify_dark_recovery_failing.assert_awaited_once_with("MNQ.v.0", 2)


async def test_recover_settings_error_swallowed(monkeypatch):
    # pr-test-analyzer gap: if get_settings() throws, recovery bails safely —
    # no resubscribe, no raise (detection alert already fired upstream).
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _recover_executor(monkeypatch, settings_error=True)
    await ex._recover_dark_instrument("MNQ.v.0")           # must NOT raise
    ex.md_feed.resubscribe_instrument.assert_not_awaited()


async def test_recover_missing_killswitch_defaults_on(monkeypatch):
    # pr-test-analyzer gap: a settings object MISSING the kill-switch attr
    # defaults to recovery ON (getattr default True) — fail-open, never silently
    # disables the self-heal because of a config refactor.
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    bare = SimpleNamespace(ralph_watchdog_resubscribe_cooldown_seconds=300)
    monkeypatch.setattr("src.config.get_settings", lambda: bare)
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.md_feed = SimpleNamespace(resubscribe_instrument=AsyncMock(return_value=True))
    ex._notify_dark_recovery_failing = AsyncMock()
    await ex._recover_dark_instrument("MNQ.v.0")
    ex.md_feed.resubscribe_instrument.assert_awaited_once_with("MNQ.v.0")


async def test_advancing_does_not_recover(monkeypatch):
    # pr-test-analyzer gap: an ADVANCING instrument must NOT trigger recovery.
    monkeypatch.setattr(ex_mod, "datetime", _FixedDatetime)
    monkeypatch.setattr(ex_mod._time_mod, "monotonic", lambda: 5000.0)
    ex = _executor([_live_strategy()], _df("2026-06-01 12:05"))
    ex._dark_watch["MNQ.v.0"] = (pd.Timestamp("2026-06-01 12:00"), 0.0)  # older -> advancing
    await ex._check_dark_instruments()
    ex._notify_instrument_dark.assert_not_called()
    ex._recover_dark_instrument.assert_not_awaited()
