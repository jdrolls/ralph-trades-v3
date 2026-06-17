"""
Issue #624 — durable append-only blowout_events table (producer).

Two surfaces:
  1. RiskManager.can_trade stashes an authoritative per-strategy cliff detail
     (reason / cliff_pnl / max_drawdown_threshold) at the EXACT breaker site —
     distinct for the real-account drawdown path vs the in-memory effective_total
     path — without plumbing winner_id/sim_account_id into the hot signature.
  2. StrategyExecutor._maybe_record_blowout_event self-gates on that stamp: present
     ⟹ pop + write a durable row with the loaded LiveStrategy context, failing LOUD
     (greppable 🚨) on a DB error but never crashing the trading loop; absent ⟹ a
     cheap no-op (an ordinary soft-block). Driving off the stamp — not can_trade's
     returned reason — means an earlier-firing gate can never mask the record.

Pollution-immune: drops the poisoned src.live.{risk,executor} MagicMocks a sibling
(test_bar_export_alert.py) setdefaults, so the file is robust under full-suite
collection regardless of order (see the graduated
sibling-pollution gotcha).
"""

import logging
import sys
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch


def _firm_config_stub(trailing_drawdown=2500.0):
    """Inject a stub src.core.firm_configs into sys.modules so the #387 floor gate's
    `from src.core.firm_configs import get_firm_config` resolves WITHOUT importing
    the real module (which pulls numpy/pandas — MagicMocks under sibling pollution,
    breaking the import). Pollution-immune by construction."""
    stub = ModuleType("src.core.firm_configs")
    stub.get_firm_config = lambda firm, size: SimpleNamespace(
        trailing_drawdown=trailing_drawdown
    )
    return patch.dict(sys.modules, {"src.core.firm_configs": stub})

import pytest

# ---------------------------------------------------------------------------
# Mock heavy infrastructure modules before importing risk/executor.
# ---------------------------------------------------------------------------
for _mod in [
    "src.database.connection",
    "src.database.models",
    "src.tradovate.auth",
    "src.tradovate.client",
    "src.tradovate.contracts",
    "src.tradovate.data",
    "src.tradovate.trading",
    "src.tradovate.ibkr_feed",
    "src.crosstrade.auth",
    "src.crosstrade.client",
    "src.crosstrade.trading",
    "src.config",
    "sqlalchemy",
]:
    sys.modules.setdefault(_mod, MagicMock())

sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}

# Sibling-pollution immunity (graduated gotcha): test_bar_export_alert.py
# setdefaults src.live.risk / src.live.executor as MagicMock at import time. When
# it is collected BEFORE us, our `from src.live.risk import RiskManager` would
# otherwise bind that MagicMock → RiskManager() returns a MagicMock → can_trade()
# is unpackable-as-0 → ValueError. Drop ONLY the two modules WE import, by exact
# name, if they are MagicMock — so our import re-runs the REAL modules. The heavy
# deps above stay mocked (the real risk/executor import fine against them). We do
# NOT do a blanket src.* wipe — that would evict the polluter's own src.config
# stub it never re-imports.
for _poisoned in ("src.live.executor", "src.live.risk"):
    if isinstance(sys.modules.get(_poisoned), MagicMock):
        del sys.modules[_poisoned]

from src.live.risk import RiskManager  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


# ===========================================================================
# 1. RiskManager.can_trade — cliff-detail capture (#624 ISC-3)
# ===========================================================================

class TestCliffDetailCapture:
    """The breaker must stash reason/cliff_pnl/max_drawdown_threshold matching
    the path that actually tripped."""

    def test_inmemory_cliff_captures_detail(self):
        rm = RiskManager()
        ok, reason = rm.can_trade(
            strategy_id=7,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-2500.0,     # effective_total = -2500 <= -2000
            max_positions=None,
            daily_loss_limit=None,
            max_drawdown=2000.0,
            has_real_account=False,  # no real balance → in-memory path
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        d = rm._last_cliff_detail[7]
        assert d["reason"] == "max_drawdown_hit_disabling"
        assert d["cliff_pnl"] == -2500.0
        assert d["max_drawdown_threshold"] == 2000.0

    def test_inmemory_cliff_includes_historical_pnl(self):
        """effective_total = total_pnl + historical_pnl; cliff_pnl reflects it."""
        rm = RiskManager()
        ok, reason = rm.can_trade(
            strategy_id=8,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-1500.0,
            max_positions=None,
            daily_loss_limit=None,
            max_drawdown=2000.0,
            historical_pnl=-800.0,   # effective_total = -2300 <= -2000
            has_real_account=False,
        )
        assert reason == "max_drawdown_circuit_breaker"
        assert rm._last_cliff_detail[8]["cliff_pnl"] == -2300.0

    def test_real_cliff_captures_real_detail(self):
        """Real-account drawdown path → reason '..._real', cliff_pnl = real_dd."""
        rm = RiskManager()
        ok, reason = rm.can_trade(
            strategy_id=243,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=None,
            max_drawdown=2000.0,
            current_balance=7000.0,
            high_water_mark=10000.0,   # real_dd = -3000 <= -2000
            account_size=50000.0,
            firm="Apex",
            real_balance_stale=False,
            has_real_account=True,     # real path engages even in faithful mode
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        d = rm._last_cliff_detail[243]
        assert d["reason"] == "max_drawdown_hit_disabling_real"
        assert d["cliff_pnl"] == -3000.0
        assert d["max_drawdown_threshold"] == 2000.0

    def test_no_cliff_leaves_detail_empty(self):
        rm = RiskManager()
        ok, reason = rm.can_trade(
            strategy_id=9,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-100.0,         # nowhere near -2000
            max_positions=None,
            daily_loss_limit=None,
            max_drawdown=2000.0,
            has_real_account=False,
        )
        assert ok is True
        assert 9 not in rm._last_cliff_detail

    def test_detail_fires_once_then_short_circuits(self):
        """After the trip, every later tick short-circuits to emergency_disabled
        WITHOUT overwriting the stashed detail (one record per cliff episode)."""
        rm = RiskManager()
        rm.can_trade(
            strategy_id=11, current_position=0, daily_pnl=0.0, total_pnl=-2500.0,
            max_positions=None, daily_loss_limit=None, max_drawdown=2000.0,
            has_real_account=False,
        )
        snapshot = dict(rm._last_cliff_detail[11])
        # Next tick: now in _disabled_strategies → short-circuit at top of can_trade.
        ok, reason = rm.can_trade(
            strategy_id=11, current_position=0, daily_pnl=0.0, total_pnl=-9999.0,
            max_positions=None, daily_loss_limit=None, max_drawdown=2000.0,
            has_real_account=False,
        )
        assert reason == "emergency_disabled"
        assert rm._last_cliff_detail[11] == snapshot  # unchanged

    def test_earlier_gate_masks_cliff_then_unmask_stamps_detail(self):
        """Forge #624: can_trade returns the FIRST matching gate, so a seat past
        max_drawdown that ALSO trips daily_loss_limit returns 'daily_loss_limit'
        and the maxDD branch never runs → NO stamp (the seat is soft-blocked, not
        disabled). When the earlier gate clears on a later tick, the maxDD branch
        runs and DOES stamp. Proves the mask DEFERS the durable record, never
        loses it — and that the producer must drive off the stamp, not the reason."""
        rm = RiskManager()
        # Tick 1: daily_loss_limit fires first (daily_pnl=-600 <= -500); total_pnl
        # is already past maxDD but the breaker branch is never reached.
        ok, reason = rm.can_trade(
            strategy_id=21, current_position=0, daily_pnl=-600.0, total_pnl=-2500.0,
            max_positions=None, daily_loss_limit=500.0, max_drawdown=2000.0,
            has_real_account=False,
        )
        assert ok is False
        assert reason == "daily_loss_limit"
        assert 21 not in rm._last_cliff_detail   # NO premature stamp (not disabled)

        # Tick 2: the daily limit has cleared (daily_pnl=0), maxDD still breached →
        # the breaker branch now runs and stamps.
        ok, reason = rm.can_trade(
            strategy_id=21, current_position=0, daily_pnl=0.0, total_pnl=-2500.0,
            max_positions=None, daily_loss_limit=500.0, max_drawdown=2000.0,
            has_real_account=False,
        )
        assert reason == "max_drawdown_circuit_breaker"
        d = rm._last_cliff_detail[21]
        assert d["reason"] == "max_drawdown_hit_disabling"
        assert d["cliff_pnl"] == -2500.0

    def test_near_floor_AND_breached_disables_not_floor_blocks(self):
        """Forge #624 (re-verify): the #387 near-floor gate is now DEFERRED past
        the maxDD breaker. A non-faithful real seat that is BOTH near its trailing
        floor AND has breached max_drawdown must emergency-disable (and stamp the
        cliff) — NOT be permanently soft-blocked by the floor gate. real_dd=-4000
        (<= -2000 breached); floor distance -1500 < required 1000 → #387 would
        have fired first under the old order."""
        rm = RiskManager()
        rm._backtest_faithful = False  # #387 floor gate is LIVE-ONLY
        with _firm_config_stub():
            ok, reason = rm.can_trade(
                strategy_id=55, current_position=0, daily_pnl=0.0, total_pnl=0.0,
                max_positions=None, daily_loss_limit=500.0, max_drawdown=2000.0,
                current_balance=46000.0, high_water_mark=50000.0,  # real_dd = -4000
                account_size=50000.0, firm="Apex", real_balance_stale=False,
                has_real_account=True,
            )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"   # NOT real_account_near_drawdown_floor
        d = rm._last_cliff_detail[55]
        assert d["reason"] == "max_drawdown_hit_disabling_real"
        assert d["cliff_pnl"] == -4000.0

    def test_near_floor_NOT_breached_still_floor_blocks_no_stamp(self):
        """The deferral must NOT change the non-breached case: a near-floor seat
        that has NOT breached maxDD still returns the floor block and stamps
        nothing (byte-identical to the original behavior). real_dd=-1900 (> -2000,
        not breached); floor distance 600 < required 1000 → #387 fires."""
        rm = RiskManager()
        rm._backtest_faithful = False
        with _firm_config_stub():
            ok, reason = rm.can_trade(
                strategy_id=56, current_position=0, daily_pnl=0.0, total_pnl=0.0,
                max_positions=None, daily_loss_limit=500.0, max_drawdown=2000.0,
                current_balance=48100.0, high_water_mark=50000.0,  # real_dd = -1900
                account_size=50000.0, firm="Apex", real_balance_stale=False,
                has_real_account=True,
            )
        assert ok is False
        assert reason == "real_account_near_drawdown_floor"
        assert 56 not in rm._last_cliff_detail   # no cliff → no stamp


# ===========================================================================
# 2. StrategyExecutor._maybe_record_blowout_event — durable write (#624 ISC-2/4/5/6)
# ===========================================================================

def _fake_strategy():
    return SimpleNamespace(
        id=243,
        winner_id="11111111-2222-3333-4444-555555555555",
        sim_account_id=12,
        real_firm="Apex",
    )


def _fake_self(detail):
    risk = SimpleNamespace(_last_cliff_detail=({243: detail} if detail else {}))
    return SimpleNamespace(risk=risk)


@contextmanager
def _ok_db(captured):
    db = MagicMock()
    db.execute.side_effect = lambda q, p: captured.append((q, p))
    yield db


@contextmanager
def _failing_db():
    raise RuntimeError("db down")
    yield  # pragma: no cover


class TestRecordBlowoutEvent:

    @pytest.mark.asyncio
    async def test_writes_row_and_pops_detail(self):
        detail = {
            "reason": "max_drawdown_hit_disabling_real",
            "cliff_pnl": -3000.0,
            "max_drawdown_threshold": 2000.0,
        }
        slf = _fake_self(detail)
        captured = []
        with patch("src.live.executor.get_db", lambda: _ok_db(captured)):
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        assert len(captured) == 1
        _q, params = captured[0]
        assert params["strategy_id"] == 243
        assert params["winner_id"] == "11111111-2222-3333-4444-555555555555"
        assert params["sim_account_id"] == 12
        assert params["firm"] == "Apex"
        assert params["reason"] == "max_drawdown_hit_disabling_real"
        assert params["cliff_pnl"] == -3000.0
        assert params["max_drawdown_threshold"] == 2000.0
        # consume-once: detail popped.
        assert 243 not in slf.risk._last_cliff_detail

    @pytest.mark.asyncio
    async def test_bench_seat_null_firm_and_threshold(self):
        """Bench cliff: firm=None, NULL max_drawdown_threshold must pass through."""
        detail = {
            "reason": "max_drawdown_hit_disabling",
            "cliff_pnl": -2500.0,
            "max_drawdown_threshold": None,
        }
        strat = _fake_strategy()
        strat.real_firm = None
        slf = _fake_self(detail)
        captured = []
        with patch("src.live.executor.get_db", lambda: _ok_db(captured)):
            await StrategyExecutor._maybe_record_blowout_event(slf, strat)
        _q, params = captured[0]
        assert params["firm"] is None
        assert params["max_drawdown_threshold"] is None

    @pytest.mark.asyncio
    async def test_no_stamp_is_a_noop_no_write(self):
        """Self-gating: the executor calls this on EVERY risk-block, so the common
        case (an ordinary soft-block with no maxDD stamp) must be a silent no-op —
        no DB write, no error. This is what makes driving off the stamp (not the
        reason string) safe to call unconditionally."""
        slf = _fake_self(None)  # no stashed detail (plain soft-block)
        captured = []
        db_called = MagicMock()
        with patch("src.live.executor.get_db", db_called):
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        assert captured == []          # nothing written
        db_called.assert_not_called()  # get_db never even opened

    @pytest.mark.asyncio
    async def test_db_failure_is_loud_but_does_not_raise(self, caplog):
        detail = {
            "reason": "max_drawdown_hit_disabling",
            "cliff_pnl": -2500.0,
            "max_drawdown_threshold": 2000.0,
        }
        slf = _fake_self(detail)
        with caplog.at_level(logging.ERROR), \
                patch("src.live.executor.get_db", _failing_db):
            # Must NOT raise — the trading loop continues.
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        assert "🚨 blowout_event_write_failed" in caplog.text
        # detail was popped before the write attempt → not left dangling.
        assert 243 not in slf.risk._last_cliff_detail
