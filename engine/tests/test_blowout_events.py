"""#2022 keeps historical blowout persistence but stops MDD diagnostics stamping it."""

import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

for _mod in [
    "src.database.connection", "src.database.models", "src.tradovate.auth",
    "src.tradovate.client", "src.tradovate.contracts", "src.tradovate.data",
    "src.tradovate.trading", "src.tradovate.ibkr_feed", "src.crosstrade.auth",
    "src.crosstrade.client", "src.crosstrade.trading", "src.config", "sqlalchemy",
]:
    sys.modules.setdefault(_mod, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}

for _poisoned in ("src.live.executor", "src.live.risk"):
    if isinstance(sys.modules.get(_poisoned), MagicMock):
        del sys.modules[_poisoned]

from src.live.executor import StrategyExecutor  # noqa: E402
from src.live.risk import RiskManager  # noqa: E402


def _call(rm, **overrides):
    values = dict(
        strategy_id=243, current_position=0, daily_pnl=0.0, total_pnl=-2500.0,
        max_positions=None, daily_loss_limit=None, max_drawdown=2000.0,
    )
    values.update(overrides)
    return rm.can_trade(**values)


class TestMaxDrawdownDiagnosticsDoNotCreateBlowoutEvents:
    def test_inmemory_observation_does_not_stamp_or_disable(self):
        rm = RiskManager()
        assert _call(rm) == (True, "")
        assert rm._last_cliff_detail == {}
        assert rm.is_disabled(243) is False

    def test_real_observation_does_not_stamp_or_disable(self):
        rm = RiskManager()
        assert _call(
            rm, current_balance=7000.0, high_water_mark=10000.0,
            has_real_account=True,
        ) == (True, "")
        assert rm._last_cliff_detail == {}
        assert rm.is_disabled(243) is False

    def test_existing_explicit_disable_has_no_phantom_blowout_stamp(self):
        rm = RiskManager()
        rm.disable_strategy(243)
        assert _call(rm) == (False, "emergency_disabled")
        assert rm._last_cliff_detail == {}


def _fake_strategy():
    return SimpleNamespace(
        id=243,
        winner_id="11111111-2222-3333-4444-555555555555",
        sim_account_id=12,
        real_firm="Apex",
    )


def _fake_self(detail):
    return SimpleNamespace(risk=SimpleNamespace(
        _last_cliff_detail=({243: detail} if detail else {})
    ))


@contextmanager
def _ok_db(captured):
    db = MagicMock()
    db.execute.side_effect = lambda query, params: captured.append((query, params))
    yield db


@contextmanager
def _failing_db():
    raise RuntimeError("db down")
    yield  # pragma: no cover


class TestHistoricalBlowoutPersistence:
    """Historical producer behavior remains self-gated by an authoritative stamp."""

    @pytest.mark.asyncio
    async def test_writes_existing_authoritative_stamp_and_pops_it(self):
        detail = {
            "reason": "manual_historical_cliff",
            "cliff_pnl": -3000.0,
            "max_drawdown_threshold": 2000.0,
        }
        slf = _fake_self(detail)
        captured = []
        with patch("src.live.executor.get_db", lambda: _ok_db(captured)):
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        assert len(captured) == 1
        _, params = captured[0]
        assert params == {
            "strategy_id": 243,
            "winner_id": "11111111-2222-3333-4444-555555555555",
            "sim_account_id": 12,
            "firm": "Apex",
            "reason": "manual_historical_cliff",
            "cliff_pnl": -3000.0,
            "max_drawdown_threshold": 2000.0,
        }
        assert 243 not in slf.risk._last_cliff_detail

    @pytest.mark.asyncio
    async def test_bench_stamp_preserves_null_firm_and_threshold(self):
        detail = {
            "reason": "manual_historical_bench_cliff",
            "cliff_pnl": -2500.0,
            "max_drawdown_threshold": None,
        }
        strategy = _fake_strategy()
        strategy.real_firm = None
        captured = []
        with patch("src.live.executor.get_db", lambda: _ok_db(captured)):
            await StrategyExecutor._maybe_record_blowout_event(_fake_self(detail), strategy)
        assert len(captured) == 1
        assert captured[0][1]["firm"] is None
        assert captured[0][1]["max_drawdown_threshold"] is None

    @pytest.mark.asyncio
    async def test_absent_stamp_is_a_noop(self):
        slf = _fake_self(None)
        get_db = MagicMock()
        with patch("src.live.executor.get_db", get_db):
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        get_db.assert_not_called()

    @pytest.mark.asyncio
    async def test_write_error_is_consumed_and_nonfatal(self, caplog):
        slf = _fake_self({
            "reason": "manual_historical_cliff",
            "cliff_pnl": -3000.0,
            "max_drawdown_threshold": 2000.0,
        })
        with caplog.at_level("ERROR"), patch("src.live.executor.get_db", _failing_db):
            await StrategyExecutor._maybe_record_blowout_event(slf, _fake_strategy())
        assert "🚨 blowout_event_write_failed" in caplog.text
        assert 243 not in slf.risk._last_cliff_detail
