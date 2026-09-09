"""
Unit tests for the #829 firm-floor snapshot breaker.

The composite-critical gap: real live seats whose per-seat daily_loss_limit is
NULL/0 (tradeify/bulenox/lucid/mffu/tradeday/blueguardian + Apex-intraday) have
NO effective intraday account-floor protection in backtest-faithful mode — the
#247 order-time gate was never built, the #387 near-floor gate is skipped in
faithful mode (which prod runs), and the #476 real-balance breaker reads a
~daily balance feed treated fresh for 4.5 days. #829 closes it by gating NEW
entries on FRESH 60s nt_account_snapshots broker truth, failing CLOSED.

Covers the four mandated design constraints:
  (a) FAIL CLOSED — a missing OR stale snapshot BLOCKS entries (never skips).
  (b) event-driven freshness (verified via _compute_snapshot_stale threshold).
  (c) freshness computed from NOW − received_at (snapshot arrival ts).
  (d) daily-reset boundary honored — a cross-day-stale snapshot blocks (the
      freshness threshold is ≪ one trading day; EOD HWM ratchet owns the reset).
"""

import logging
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Mock heavy infrastructure modules before importing risk/executor (mirrors
# test_live_risk.py). src.core.firm_configs is deliberately NOT mocked — the
# breaker's floor math uses the REAL firm config (tradeify: trailing_drawdown
# 2000, daily_loss_limit 0) so the test pins production floor arithmetic.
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
from src.live.executor import (  # noqa: E402
    _compute_snapshot_stale,
    NT_SNAPSHOT_STALENESS_SECONDS,
)


# Real NULL-DLL firm used throughout: floor = hwm − 2000.
FIRM = "tradeify"
ACCOUNT_SIZE = 50000
TRAILING = 2000.0
HWM = 52000.0
FLOOR = HWM - TRAILING  # 50000.0


def _armed_rm(faithful: bool = True) -> RiskManager:
    """A RiskManager with the firm-floor breaker ARMED. Prod runs faithful, so
    default the test to faithful too (proves the breaker works when #387 is
    disarmed)."""
    rm = RiskManager()
    rm._backtest_faithful = faithful
    rm._firm_floor_breaker_enabled = True
    return rm


def _can_trade(rm: RiskManager, **overrides):
    """can_trade for a real NULL-DLL seat with sane defaults; override per test."""
    kwargs = dict(
        strategy_id=829,
        current_position=0,
        daily_pnl=0.0,
        total_pnl=0.0,
        max_positions=None,
        daily_loss_limit=0.0,          # NULL/0 DLL → inert per-seat floor
        max_drawdown=None,             # NULL maxDD (the worst-case seat 210/259)
        current_balance=HWM,           # daily balance loaded + healthy
        high_water_mark=HWM,
        account_size=float(ACCOUNT_SIZE),
        firm=FIRM,
        real_balance_stale=False,
        has_real_account=True,
        contract_worst_case_loss=500.0,  # buffer = 2.0 × 500 = 1000
    )
    kwargs.update(overrides)
    return rm.can_trade(**kwargs)


# ---------------------------------------------------------------------------
# Core breaker behavior — breaching / safe / missing / stale
# ---------------------------------------------------------------------------

class TestFirmFloorSnapshotBreaker:

    def test_breaching_snapshot_blocks(self):
        """Fresh snapshot within the buffer of the firm floor → BLOCK."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=50500.0,   # distance 500 <= required 1000
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "firm_floor_snapshot_breaker"

    def test_through_floor_snapshot_blocks(self):
        """Fresh snapshot at/through the floor (distance <= 0) → BLOCK."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=49000.0,   # below the floor entirely
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "firm_floor_snapshot_breaker"

    def test_safe_snapshot_allows(self):
        """Fresh snapshot comfortably above floor+buffer → ALLOW."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=53000.0,   # distance 3000 > required 1000
            snapshot_stale=False,
        )
        assert ok is True
        assert reason == ""

    def test_missing_snapshot_blocks_fail_closed(self):
        """No snapshot (balance None) → BLOCK (fail-closed), NOT skip."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=None,
            snapshot_stale=True,
        )
        assert ok is False
        assert reason == "firm_floor_no_snapshot"

    def test_stale_snapshot_blocks_fail_closed(self):
        """Stale snapshot (fresh-looking balance but snapshot_stale True) → BLOCK."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=53000.0,   # would be SAFE if trusted
            snapshot_stale=True,        # but it is stale → must not be trusted
        )
        assert ok is False
        assert reason == "firm_floor_stale_snapshot"

    def test_unknown_freshness_blocks_fail_closed(self):
        """snapshot_stale None (freshness not proven) → BLOCK."""
        ok, reason = _can_trade(
            _armed_rm(),
            snapshot_balance=53000.0,
            snapshot_stale=None,
        )
        assert ok is False
        assert reason == "firm_floor_stale_snapshot"

    def test_missing_firm_config_blocks_fail_closed(self):
        """A real NULL-DLL seat reaching the gate with firm=None (unsizable floor)
        → BLOCK (fail-closed) — opposite of #387's fail-open."""
        ok, reason = _can_trade(
            _armed_rm(),
            firm=None,
            snapshot_balance=53000.0,
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "firm_floor_config_missing"

    def test_fallback_worst_case_keeps_a_cushion(self):
        """No contract_worst_case_loss → fixed-dollar fallback cushion (500) still
        blocks a near-floor seat (never degrades to a zero-buffer fail-open)."""
        # fallback worst_case 500 × buffer 2.0 = 1000 required.
        ok, reason = _can_trade(
            _armed_rm(),
            contract_worst_case_loss=None,
            snapshot_balance=50500.0,   # distance 500 <= 1000
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "firm_floor_snapshot_breaker"


# ---------------------------------------------------------------------------
# Scope: the gate must be a no-op for non-target seats (never halts them)
# ---------------------------------------------------------------------------

class TestFirmFloorSnapshotScope:

    def test_disarmed_flag_is_noop(self):
        """Flag OFF → byte-identical: a real NULL-DLL seat with NO snapshot still
        trades (the pre-#829 behavior). Proves default-OFF is a true no-op."""
        rm = RiskManager()
        rm._backtest_faithful = True
        rm._firm_floor_breaker_enabled = False
        ok, reason = _can_trade(rm, snapshot_balance=None, snapshot_stale=True)
        assert ok is True
        assert reason == ""

    def test_non_real_seat_is_noop(self):
        """has_real_account False (bench/paper) → gate never engages."""
        ok, reason = _can_trade(
            _armed_rm(),
            has_real_account=False,
            snapshot_balance=None,
            snapshot_stale=True,
        )
        assert ok is True
        assert reason == ""

    def test_working_dll_seat_is_noop(self):
        """A seat WITH a positive daily_loss_limit already has an intraday floor;
        the snapshot breaker leaves it byte-identical — even with NO snapshot."""
        ok, reason = _can_trade(
            _armed_rm(),
            daily_loss_limit=1000.0,    # real DLL → gate skips this seat
            daily_pnl=0.0,
            snapshot_balance=None,
            snapshot_stale=True,
        )
        assert ok is True
        assert reason == ""


# ---------------------------------------------------------------------------
# Precedence: a genuine maxDD breach still disables + records BEFORE the
# softer snapshot soft-block (so the durable blowout record is never masked).
# ---------------------------------------------------------------------------

class TestFirmFloorPrecedence:

    def test_maxdd_breach_disables_before_snapshot_block(self):
        """Real seat that has breached its max_drawdown must emergency-disable
        (max_drawdown_circuit_breaker), NOT be soft-blocked by the snapshot gate."""
        rm = _armed_rm()
        ok, reason = _can_trade(
            rm,
            max_drawdown=2000.0,
            current_balance=49000.0,     # real_dd = -3000 <= -2000 → breach
            high_water_mark=52000.0,
            snapshot_balance=50500.0,    # would be a snapshot soft-block
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert rm.is_disabled(829) is True

    def test_daily_loss_limit_still_wins(self):
        """The per-seat daily_loss_limit gate (when configured) still fires first."""
        ok, reason = _can_trade(
            _armed_rm(),
            daily_loss_limit=500.0,
            daily_pnl=-600.0,            # breaches DLL
            snapshot_balance=53000.0,
            snapshot_stale=False,
        )
        assert ok is False
        assert reason == "daily_loss_limit"


# ---------------------------------------------------------------------------
# Freshness helper — NOW − received_at (snapshot arrival ts), fail-closed
# ---------------------------------------------------------------------------

class TestComputeSnapshotStale:

    def test_default_snapshot_staleness_threshold_pinned(self):
        assert NT_SNAPSHOT_STALENESS_SECONDS == 900.0

    def test_none_received_at_is_stale(self):
        assert _compute_snapshot_stale(None, datetime.utcnow()) is True

    def test_fresh_snapshot_not_stale(self):
        now = datetime.utcnow()
        received = now - timedelta(seconds=30)  # well within threshold
        assert _compute_snapshot_stale(received, now) is False

    def test_old_snapshot_is_stale(self):
        now = datetime.utcnow()
        received = now - timedelta(seconds=NT_SNAPSHOT_STALENESS_SECONDS + 60)
        assert _compute_snapshot_stale(received, now) is True

    def test_cross_day_snapshot_is_stale_reset_boundary(self):
        """Constraint (d): a snapshot from a prior trading day is far beyond the
        freshness threshold → stale → BLOCK. The freshness window is ≪ one
        firm trading day, so no cross-day snapshot is ever trusted."""
        now = datetime.utcnow()
        yesterday = now - timedelta(days=1)
        assert _compute_snapshot_stale(yesterday, now) is True

    def test_future_dated_snapshot_is_stale(self):
        """Clock-skew / bad data: a received_at well ahead of now is not trusted."""
        now = datetime.utcnow()
        future = now + timedelta(seconds=300)
        assert _compute_snapshot_stale(future, now) is True

    def test_small_future_skew_tolerated(self):
        """A few seconds of benign skew is not treated as stale."""
        now = datetime.utcnow()
        slight_future = now + timedelta(seconds=5)
        assert _compute_snapshot_stale(slight_future, now) is False

    def test_tz_aware_received_at_normalized(self):
        """tz-aware received_at (defensive) is normalized to naive UTC, no raise."""
        now = datetime.utcnow()
        aware = (now - timedelta(seconds=30)).replace(tzinfo=timezone.utc)
        assert _compute_snapshot_stale(aware, now) is False


# ---------------------------------------------------------------------------
# Direct decision-method unit tests (branches not reachable via can_trade)
# ---------------------------------------------------------------------------

class TestDecisionMethodDirect:

    def test_hwm_none_config_missing(self):
        rm = _armed_rm()
        reason = rm._firm_floor_snapshot_decision(
            strategy_id=1,
            daily_loss_limit=0.0,
            snapshot_balance=53000.0,
            snapshot_stale=False,
            high_water_mark=None,
            firm=FIRM,
            account_size=float(ACCOUNT_SIZE),
            contract_worst_case_loss=500.0,
            real_balance_safety_buffer=2.0,
        )
        assert reason == "firm_floor_config_missing"

    def test_positive_dll_short_circuits(self):
        rm = _armed_rm()
        reason = rm._firm_floor_snapshot_decision(
            strategy_id=1,
            daily_loss_limit=1000.0,
            snapshot_balance=None,
            snapshot_stale=True,
            high_water_mark=HWM,
            firm=FIRM,
            account_size=float(ACCOUNT_SIZE),
            contract_worst_case_loss=500.0,
            real_balance_safety_buffer=2.0,
        )
        assert reason == ""

    def test_firm_config_error_fails_closed(self):
        """get_firm_config raising (unknown/misconfigured firm) → BLOCK, opposite
        of #387's fail-open. Verifies the config_error branch explicitly."""
        rm = _armed_rm()
        with patch(
            "src.core.firm_configs.get_firm_config", side_effect=RuntimeError("boom")
        ):
            reason = rm._firm_floor_snapshot_decision(
                strategy_id=1,
                daily_loss_limit=0.0,
                snapshot_balance=53000.0,
                snapshot_stale=False,
                high_water_mark=HWM,
                firm="some_unknown_firm",
                account_size=float(ACCOUNT_SIZE),
                contract_worst_case_loss=500.0,
                real_balance_safety_buffer=2.0,
            )
        assert reason == "firm_floor_config_error"


# ---------------------------------------------------------------------------
# _read_latest_account_snapshot — the load-bearing broker-truth DB read.
# Exercised via the unbound method on a minimal fake self (the real __init__ is
# heavy); get_db is patched with a fake context manager. Every error path must
# degrade to None → the breaker BLOCKS (fail-closed).
# ---------------------------------------------------------------------------

class TestReadLatestAccountSnapshot:

    def _fake_self(self):
        from src.live.executor import StrategyExecutor
        fake = SimpleNamespace(_snapshot_cache={}, _snapshot_cache_ttl_s=5.0)
        return StrategyExecutor._read_latest_account_snapshot, fake

    def _ctx(self, row, recorder=None):
        class _DB:
            def execute(self, *a, **k):
                if recorder is not None:
                    recorder["args"] = a
                    recorder["kwargs"] = k
                return SimpleNamespace(fetchone=lambda: row)
        class _Ctx:
            def __enter__(self):
                return _DB()
            def __exit__(self, *a):
                return False
        return _Ctx()

    def test_none_account_name_returns_none(self):
        method, fake = self._fake_self()
        assert method(fake, None) is None
        assert method(fake, "") is None

    def test_row_returns_min_of_cash_and_netliq(self):
        method, fake = self._fake_self()
        received = datetime.utcnow()
        row = SimpleNamespace(
            cash_value=48500.0,
            net_liquidation=48200.0,
            received_at=received,
        )
        with patch("src.live.executor.get_db", return_value=self._ctx(row)):
            result = method(fake, "TDFY123")
        # conservative equity = min(cash, netliq); received_at passed through.
        assert result == (48200.0, received)

    def test_idle_account_old_observed_at_fresh_received_at_is_fresh(self):
        """#929: idle accounts can have old observed_at while snapshots keep arriving."""
        method, fake = self._fake_self()
        now = datetime.utcnow()
        old_observed = now - timedelta(hours=13)
        fresh_received = now - timedelta(seconds=52)
        row = SimpleNamespace(
            cash_value=48500.0,
            net_liquidation=48200.0,
            observed_at=old_observed,
            received_at=fresh_received,
        )
        with patch("src.live.executor.get_db", return_value=self._ctx(row)):
            result = method(fake, "BX103090-08")
        assert result == (48200.0, fresh_received)
        assert _compute_snapshot_stale(result[1], now) is False

    def test_query_orders_latest_snapshot_by_received_at(self):
        method, fake = self._fake_self()
        received = datetime.utcnow()
        row = SimpleNamespace(
            cash_value=48500.0,
            net_liquidation=48200.0,
            received_at=received,
        )
        recorder = {}
        with patch("sqlalchemy.text", side_effect=lambda sql: sql):
            with patch("src.live.executor.get_db", return_value=self._ctx(row, recorder)):
                result = method(fake, "TDFY123")
        assert result == (48200.0, received)
        sql = recorder["args"][0]
        assert "SELECT cash_value, net_liquidation, received_at" in sql
        assert "FROM nt_latest_account_snapshots" in sql
        assert "ORDER BY" not in sql
        assert "observed_at" not in sql

    def test_no_row_returns_none(self):
        method, fake = self._fake_self()
        with patch("src.live.executor.get_db", return_value=self._ctx(None)):
            assert method(fake, "TDFY123") is None

    def test_db_exception_returns_none_fail_closed(self):
        method, fake = self._fake_self()
        with patch("src.live.executor.get_db", side_effect=RuntimeError("db down")):
            # Any error → None (caller treats None as no snapshot → BLOCK).
            assert method(fake, "TDFY123") is None

    def test_null_received_at_returns_none(self):
        method, fake = self._fake_self()
        row = SimpleNamespace(cash_value=48500.0, net_liquidation=48200.0, received_at=None)
        with patch("src.live.executor.get_db", return_value=self._ctx(row)):
            assert method(fake, "TDFY123") is None

    def test_no_usable_balance_returns_none(self):
        method, fake = self._fake_self()
        row = SimpleNamespace(cash_value=None, net_liquidation=None, received_at=datetime.utcnow())
        with patch("src.live.executor.get_db", return_value=self._ctx(row)):
            assert method(fake, "TDFY123") is None

    def test_cache_hit_skips_db(self):
        method, fake = self._fake_self()
        received = datetime.utcnow()
        row = SimpleNamespace(cash_value=48500.0, net_liquidation=48500.0, received_at=received)
        with patch("src.live.executor.get_db", return_value=self._ctx(row)) as gdb:
            first = method(fake, "TDFY123")
            # second call within TTL must NOT hit the DB again.
            second = method(fake, "TDFY123")
        assert first == second == (48500.0, received)
        assert gdb.call_count == 1
