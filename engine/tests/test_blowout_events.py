"""
Issue #624 — durable append-only blowout_events table (producer).

Two surfaces:
  1. RiskManager.can_trade stashes an authoritative per-strategy cliff detail
     (reason / cliff_pnl / max_drawdown_threshold) at the EXACT breaker site —
     distinct for the real-account drawdown path vs the in-memory effective_total
     path — without plumbing winner_id/sim_account_id into the hot signature.
  2. StrategyExecutor._record_blowout_event consumes that detail ONCE (pop), writes a
     durable row with the loaded LiveStrategy context, fails LOUD (greppable 🚨)
     but never crashes the trading loop, and records a fallback row if the detail
     is missing so a cliff is never silently dropped.

Pollution-immune: mirrors test_live_risk.py's import-time MagicMock shims so the
file is robust under full-suite collection regardless of order (see the graduated
sibling-pollution gotcha).
"""

import logging
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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
        assert d["cliff_pnl"] == pytest.approx(-2500.0)
        assert d["max_drawdown_threshold"] == pytest.approx(2000.0)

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
        assert rm._last_cliff_detail[8]["cliff_pnl"] == pytest.approx(-2300.0)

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
        assert d["cliff_pnl"] == pytest.approx(-3000.0)
        assert d["max_drawdown_threshold"] == pytest.approx(2000.0)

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


# ===========================================================================
# 2. StrategyExecutor._record_blowout_event — durable write (#624 ISC-2/4/5/6)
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
            await StrategyExecutor._record_blowout_event(slf, _fake_strategy())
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
            await StrategyExecutor._record_blowout_event(slf, strat)
        _q, params = captured[0]
        assert params["firm"] is None
        assert params["max_drawdown_threshold"] is None

    @pytest.mark.asyncio
    async def test_missing_detail_records_fallback_loudly(self, caplog):
        slf = _fake_self(None)  # no stashed detail
        captured = []
        with caplog.at_level(logging.ERROR), \
                patch("src.live.executor.get_db", lambda: _ok_db(captured)):
            await StrategyExecutor._record_blowout_event(slf, _fake_strategy())
        assert len(captured) == 1  # still records the cliff
        _q, params = captured[0]
        assert params["reason"] == "max_drawdown_circuit_breaker"
        assert params["cliff_pnl"] is None
        assert "🚨 blowout_event_missing_detail" in caplog.text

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
            await StrategyExecutor._record_blowout_event(slf, _fake_strategy())
        assert "🚨 blowout_event_write_failed" in caplog.text
        # detail was popped before the write attempt → not left dangling.
        assert 243 not in slf.risk._last_cliff_detail
