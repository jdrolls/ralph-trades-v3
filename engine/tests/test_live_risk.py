"""
Unit tests for live risk gating and hot-reload field detection.

Covers:
- Bug #80 / #85: daily_loss_limit=0 should be treated as "no limit"
- Bug #80: _maybe_reload_strategies must detect field changes, not just ID-set changes
"""

import asyncio
import importlib.util
import logging
import sys
from datetime import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from datetime import time as _time

# ---------------------------------------------------------------------------
# Mock heavy infrastructure modules before importing executor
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

# config.MINI_INSTRUMENT_MAP needs to be a real dict
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}

from src.live.risk import RiskManager  # noqa: E402
from src.live.executor import _unrealized_dll_breached  # noqa: E402
from src.live.session import get_session_config  # noqa: E402


def _load_real_config_module():
    config_path = Path(__file__).resolve().parents[1] / "src" / "config.py"
    spec = importlib.util.spec_from_file_location("real_config_for_defaults", config_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Settings defaults
# ---------------------------------------------------------------------------

def test_firm_floor_snapshot_max_age_default_pinned(monkeypatch, tmp_path):
    monkeypatch.delenv("RALPH_FIRM_FLOOR_SNAPSHOT_MAX_AGE_SECONDS", raising=False)
    monkeypatch.chdir(tmp_path)
    config = _load_real_config_module()

    config.get_settings.cache_clear()
    try:
        assert (
            config.get_settings().ralph_firm_floor_snapshot_max_age_seconds
            == pytest.approx(900.0)
        )
    finally:
        config.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# RiskManager.can_trade — daily_loss_limit=0 / None behaviour
# ---------------------------------------------------------------------------

class TestDailyLossLimitGate:
    """daily_loss_limit=0 must be treated as 'no limit', same as None."""

    def _rm(self) -> RiskManager:
        return RiskManager()

    def test_zero_limit_zero_pnl_allows_trade(self):
        ok, reason = self._rm().can_trade(
            strategy_id=1,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
        )
        assert ok is True, f"expected can_trade=True, got reason={reason!r}"
        assert reason == ""

    def test_zero_limit_negative_pnl_allows_trade(self):
        """Any negative pnl with limit=0 must not block — zero means unconfigured."""
        ok, reason = self._rm().can_trade(
            strategy_id=2,
            current_position=0,
            daily_pnl=-500.0,
            total_pnl=-500.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
        )
        assert ok is True, f"expected can_trade=True, got reason={reason!r}"

    def test_none_limit_allows_trade(self):
        ok, reason = self._rm().can_trade(
            strategy_id=3,
            current_position=0,
            daily_pnl=-9999.0,
            total_pnl=-9999.0,
            max_positions=None,
            daily_loss_limit=None,
            max_drawdown=99999.0,
        )
        assert ok is True

    def test_positive_limit_blocks_when_exceeded(self):
        ok, reason = self._rm().can_trade(
            strategy_id=4,
            current_position=0,
            daily_pnl=-1001.0,
            total_pnl=-1001.0,
            max_positions=None,
            daily_loss_limit=1000.0,
            max_drawdown=2000.0,
        )
        assert ok is False
        assert reason == "daily_loss_limit"

    def test_positive_limit_allows_trade_when_under(self):
        ok, reason = self._rm().can_trade(
            strategy_id=5,
            current_position=0,
            daily_pnl=-999.0,
            total_pnl=-999.0,
            max_positions=None,
            daily_loss_limit=1000.0,
            max_drawdown=2000.0,
        )
        assert ok is True


class TestMaxDrawdownDisabled:
    """max_drawdown None/0 disables the per-seat maxDD breaker."""

    def _rm(self, faithful: bool = False) -> RiskManager:
        rm = RiskManager()
        rm._backtest_faithful = faithful
        return rm

    def test_none_max_drawdown_non_real_allows_huge_negative_total(self):
        ok, reason = self._rm().can_trade(
            strategy_id=56501,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-999999.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            has_real_account=False,
        )
        assert ok is True
        assert reason == ""

    def test_zero_max_drawdown_non_real_allows_huge_negative_total(self):
        ok, reason = self._rm().can_trade(
            strategy_id=56502,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-999999.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=0.0,
            has_real_account=False,
        )
        assert ok is True
        assert reason == ""

    def test_none_max_drawdown_real_loaded_allows_and_warns_once(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = self._rm()

        ok, reason = rm.can_trade(
            strategy_id=56503,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            current_balance=1.0,
            high_water_mark=100000.0,
            real_balance_stale=False,
            has_real_account=True,
        )

        assert ok is True
        assert reason == ""
        assert caplog.text.count("🚨 real_account_max_drawdown_disabled") == 1

        caplog.clear()
        ok, reason = rm.can_trade(
            strategy_id=56503,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            current_balance=1.0,
            high_water_mark=100000.0,
            real_balance_stale=False,
            has_real_account=True,
        )

        assert ok is True
        assert reason == ""
        assert "🚨 real_account_max_drawdown_disabled" not in caplog.text

    def test_none_max_drawdown_real_unloaded_soft_blocks_without_typeerror(self):
        ok, reason = self._rm().can_trade(
            strategy_id=56504,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-999999.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            current_balance=None,
            high_water_mark=None,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"

    def test_none_max_drawdown_real_unloaded_still_alarms_once(self, caplog):
        """#565 review (Forge H4): the one-shot disarm alarm must fire even in
        the unloaded-balance window (which can persist for HOURS) — it sits
        BEFORE the use_real split, not inside it."""
        caplog.set_level(logging.ERROR)
        rm = self._rm()

        ok, reason = rm.can_trade(
            strategy_id=56506,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            current_balance=None,
            high_water_mark=None,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert caplog.text.count("🚨 real_account_max_drawdown_disabled") == 1

        caplog.clear()
        ok, reason = rm.can_trade(
            strategy_id=56506,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=None,
            current_balance=None,
            high_water_mark=None,
            has_real_account=True,
        )
        assert ok is False
        assert "🚨 real_account_max_drawdown_disabled" not in caplog.text

    def test_positive_max_drawdown_real_breach_still_disables(self):
        ok, reason = self._rm().can_trade(
            strategy_id=56505,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47000.0,
            high_water_mark=50000.0,
            real_balance_stale=False,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"


class TestUnrealizedDllBreached:
    """Pure helper for realized + unrealized daily-loss force-flatten."""

    def test_none_limit_is_disabled(self):
        assert _unrealized_dll_breached(-500.0, 0.0, None) is False

    def test_zero_limit_is_disabled(self):
        assert _unrealized_dll_breached(-500.0, 0.0, 0.0) is False

    def test_positive_limit_breaches_when_combined_pnl_exceeds_limit(self):
        assert _unrealized_dll_breached(-250.0, -251.0, 500.0) is True

    def test_positive_limit_allows_when_combined_pnl_under_limit(self):
        assert _unrealized_dll_breached(-250.0, -249.0, 500.0) is False


class TestMaxDrawdownRealAccount:
    """#476 max_drawdown breaker uses real account drawdown when available."""

    def _rm(self, faithful: bool = False) -> RiskManager:
        rm = RiskManager()
        rm._backtest_faithful = faithful
        return rm

    def test_funded_fresh_healthy_real_dd_allows(self, caplog):
        caplog.set_level(logging.ERROR)
        # Phantom total_pnl (−3540) WOULD breach, but the healthy real_dd (−957)
        # is the deciding value → allowed. The 243 regression case.
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47601,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,
            historical_pnl=0.0,
            real_balance_stale=False,
        )
        assert ok is True
        assert reason == ""
        # IMP-4: prove the legacy phantom path did NOT fire — neither the plain
        # disable marker nor the real-dd disable marker should appear.
        assert "max_drawdown_hit_disabling" not in caplog.text

    def test_funded_fresh_real_dd_at_exact_floor_disables(self):
        # IMP-1: breaker is `<= -max_drawdown` (inclusive). real_dd exactly -2000
        # must disable; an off-by-one to `<` would silently pass every other test.
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47611,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47876.0,
            high_water_mark=49876.0,  # real_dd == -2000.0 exactly
            historical_pnl=0.0,
            real_balance_stale=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"

    def test_funded_fresh_stale_none_behaves_like_false(self, caplog):
        # IMP-2: real_balance_stale=None with real data present must behave like
        # False — trust real_dd, no strict fallback, no strict-fallback warning.
        caplog.set_level(logging.WARNING)
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47612,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,  # phantom; must be ignored when None→fresh-trust
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,  # real_dd −957 healthy
            historical_pnl=0.0,
            real_balance_stale=None,
        )
        assert ok is True
        assert reason == ""
        assert "real_balance_stale_using_strict_fallback" not in caplog.text

    def test_stale_real_dd_stricter_no_warning_disables_on_real_dd(self, caplog):
        # IMP-3: stale, but real_dd (−2500) is stricter than effective_total (−500).
        # min() picks real_dd; the strict-fallback warning must NOT fire (it only
        # fires when the phantom is the stricter value), yet the breaker disables.
        caplog.set_level(logging.WARNING)
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47613,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-500.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47376.0,
            high_water_mark=49876.0,  # real_dd −2500
            historical_pnl=0.0,
            real_balance_stale=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert "real_balance_stale_using_strict_fallback" not in caplog.text
        assert "max_drawdown_hit_disabling_real" in caplog.text

    def test_funded_fresh_breach_real_dd_disables(self):
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47602,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47800.0,
            high_water_mark=49876.0,
            historical_pnl=0.0,
            real_balance_stale=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"

    def test_bench_no_real_data_uses_total_pnl(self):
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47603,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"

    def test_faithful_mode_bench_no_real_account_uses_effective_total(self):
        # Post-#550b: faithful mode ignores real_dd ONLY for a seat with no real
        # account (has_real_account omitted → False). A real seat in faithful mode
        # now DOES use real_dd (see TestMaxDrawdownRealBalanceUnloaded faithful
        # cases). Here, balance present but no follower account → effective_total.
        ok, reason = self._rm(faithful=True).can_trade(
            strategy_id=47604,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,
            historical_pnl=0.0,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"

    def test_stale_balance_strict_fallback_disables(self, caplog):
        caplog.set_level(logging.WARNING)
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47605,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,
            historical_pnl=0.0,
            real_balance_stale=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        # ISC-5/ISC-6: stale path must emit the distinct strict-fallback warning
        # (phantom −3540 effective_total is stricter than the healthy −957 real_dd)
        # AND fire the real-dd disable marker so the operator sees both.
        assert "real_balance_stale_using_strict_fallback" in caplog.text
        assert "max_drawdown_hit_disabling_real" in caplog.text

    def test_funded_fresh_breach_emits_distinct_real_marker(self, caplog):
        # Real-dd breach (−2076) on a FRESH funded account → disabled, and the
        # distinct real-dd marker (not the legacy phantom marker) is emitted.
        caplog.set_level(logging.ERROR)
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=47606,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47800.0,
            high_water_mark=49876.0,
            historical_pnl=0.0,
            real_balance_stale=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert "max_drawdown_hit_disabling_real" in caplog.text


class TestMaxDrawdownRealBalanceUnloaded:
    """#550 — open-time staleness gap: a real (funded/eval) seat whose in-memory
    real-balance is not yet loaded must be HELD (soft-warn), not phantom-disabled
    on the in-memory effective_total (the gold .v.0 opening-mark phantom)."""

    def _rm(self, faithful: bool = False) -> RiskManager:
        rm = RiskManager()
        rm._backtest_faithful = faithful
        return rm

    def test_funded_unloaded_balance_soft_blocks_not_disables(self, caplog):
        # The exact 243 regression: phantom total_pnl (−3297) WOULD breach via the
        # legacy elif, but the seat IS a real account (has_real_account=True) whose
        # balance is not yet loaded (current_balance/high_water_mark None). Must
        # SOFT-BLOCK (False, distinct reason) + NOT persist-disable + NOT emit the
        # phantom disable marker.
        caplog.set_level(logging.ERROR)
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=243,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        # The bug's harm is the PERSISTED disable — assert it never happened, so the
        # seat auto-recovers the instant its balance loads.
        assert 243 not in rm._disabled_strategies
        assert "max_drawdown_hit_disabling" not in caplog.text

    def test_funded_unloaded_warning_logged(self, caplog):
        caplog.set_level(logging.WARNING)
        ok, reason = self._rm(faithful=False).can_trade(
            strategy_id=2431,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert "max_drawdown_real_balance_unloaded" in caplog.text

    def test_repeated_calls_stay_blocked_and_undisabled(self):
        # Idempotent soft-block: calling many times in the gap never disables.
        rm = self._rm(faithful=False)
        for _ in range(5):
            ok, reason = rm.can_trade(
                strategy_id=2432,
                current_position=0,
                daily_pnl=0.0,
                total_pnl=-3297.08,
                max_positions=None,
                daily_loss_limit=0.0,
                max_drawdown=2000.0,
                current_balance=None,
                high_water_mark=None,
                historical_pnl=0.0,
                has_real_account=True,
            )
            assert ok is False
            assert reason == "max_drawdown_real_balance_unloaded"
        assert 2432 not in rm._disabled_strategies

    def test_healthy_total_pnl_unloaded_still_soft_blocks(self):
        # pr-test gap 1: the soft-block is unconditional on the in-memory total_pnl —
        # even a HEALTHY (non-breaching) total_pnl is blocked while unmeasurable,
        # because we cannot trust the in-memory value at all. Proves the branch is
        # entered on the unloaded+real condition, not on the phantom magnitude.
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=2437,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-50.0,  # nowhere near -max_drawdown
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert 2437 not in rm._disabled_strategies

    def test_partial_none_balance_soft_blocks(self):
        # SFH LOW: use_real requires BOTH balance fields; a half-populated real seat
        # (one None) cannot compute real_dd, so it must take the safe soft-block,
        # never the phantom-disable path.
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=2438,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=None,  # partial — real_dd uncomputable
            historical_pnl=0.0,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert 2438 not in rm._disabled_strategies

    def test_persistent_unloaded_escalates_once(self, caplog):
        # HIGH-2 / SFH MEDIUM-2: a seat unmeasurable past the escalation threshold
        # emits a ONE-SHOT ERROR alarm the operator monitors can grep.
        caplog.set_level(logging.ERROR)
        rm = self._rm(faithful=False)
        rm._unloaded_balance_escalate_seconds = 0.0  # escalate on first sight
        for _ in range(3):
            ok, reason = rm.can_trade(
                strategy_id=2439,
                current_position=0,
                daily_pnl=0.0,
                total_pnl=-3297.08,
                max_positions=None,
                daily_loss_limit=0.0,
                max_drawdown=2000.0,
                current_balance=None,
                high_water_mark=None,
                historical_pnl=0.0,
                has_real_account=True,
            )
            assert ok is False
        # Fires exactly once despite repeated unmeasurable cycles.
        assert caplog.text.count("max_drawdown_real_balance_unloaded_persistent") == 1
        assert 2439 in rm._unloaded_balance_escalated

    def test_load_clears_unloaded_tracking(self):
        # A seat that was unloaded, then loads, must forget its tracking so a LATER
        # gap (next session open) escalates fresh rather than against a stale stamp.
        rm = self._rm(faithful=False)
        rm.can_trade(
            strategy_id=2440, current_position=0, daily_pnl=0.0, total_pnl=-3297.08,
            max_positions=None, daily_loss_limit=0.0, max_drawdown=2000.0,
            current_balance=None, high_water_mark=None, historical_pnl=0.0,
            has_real_account=True,
        )
        assert 2440 in rm._first_unloaded_balance_seen
        # Balance loads, healthy real_dd → use_real path clears the tracking.
        ok, reason = rm.can_trade(
            strategy_id=2440, current_position=0, daily_pnl=0.0, total_pnl=-3297.08,
            max_positions=None, daily_loss_limit=0.0, max_drawdown=2000.0,
            current_balance=48919.38, high_water_mark=49876.46, historical_pnl=0.0,
            real_balance_stale=False, has_real_account=True,
        )
        assert ok is True
        assert reason == ""
        assert 2440 not in rm._first_unloaded_balance_seen
        assert 2440 not in rm._unloaded_balance_escalated

    def test_bench_unloaded_still_phantom_disables(self):
        # has_real_account defaults False (bench/SimRalph — no followers). The
        # legacy phantom path MUST be byte-identical: phantom total_pnl disables.
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=2433,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert 2433 in rm._disabled_strategies

    def test_faithful_real_account_unloaded_soft_blocks(self):
        # #550b: a REAL seat in faithful mode with an unloaded balance must
        # SOFT-BLOCK (not phantom-disable) — the prod config is faithful, and this
        # is the exact 243 path. The soft-block branch is now gated on
        # has_real_account, not `not faithful`.
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2434,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert 2434 not in rm._disabled_strategies

    def test_faithful_bench_unloaded_still_phantom_disables(self):
        # Byte-identical for bench/eval in faithful mode: no real account
        # (has_real_account False) → effective_total phantom path, disables.
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2441,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3297.08,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=False,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert 2441 in rm._disabled_strategies

    def test_faithful_real_account_loaded_uses_real_dd_not_phantom(self):
        # #550b core fix — the 243 prod case: faithful mode, real seat, balance
        # LOADED healthy (real_dd −957) while phantom total_pnl (−3540) would breach.
        # Must use real_dd → ALLOW, NOT phantom-disable.
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2442,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,  # real_dd −957 healthy
            historical_pnl=0.0,
            real_balance_stale=False,
            has_real_account=True,
        )
        assert ok is True
        assert reason == ""
        assert 2442 not in rm._disabled_strategies

    def test_faithful_real_account_loaded_breach_disables(self):
        # A genuinely-blown real account in faithful mode still disables on real_dd
        # (real money ground truth) — the ungating never weakens a measurable breach.
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2443,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=700.0,
            current_balance=47000.0,
            high_water_mark=48531.48,  # real_dd −1531.48 vs −700
            historical_pnl=0.0,
            real_balance_stale=False,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert 2443 in rm._disabled_strategies

    def test_faithful_real_account_stale_healthy_trusts_real_dd(self, caplog):
        # #550b / Forge HIGH: faithful + real + STALE balance. real_dd is healthy
        # (−957) but effective_total is the gold phantom (−3540). The old
        # min(real_dd, effective_total) would pick the phantom and disable. The fix
        # trusts real_dd for a real seat → ALLOW, NOT disable, and must NOT emit the
        # legacy strict-fallback marker (that folds in the phantom).
        caplog.set_level(logging.WARNING)
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2444,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,  # gold .v.0 phantom
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,  # real_dd −957 healthy
            historical_pnl=0.0,
            real_balance_stale=True,
            has_real_account=True,
        )
        assert ok is True
        assert reason == ""
        assert 2444 not in rm._disabled_strategies
        assert "real_balance_stale_using_strict_fallback" not in caplog.text
        assert "real_balance_stale_real_account_trusting_real_dd" in caplog.text

    def test_faithful_real_account_stale_breach_still_disables(self):
        # A stale real_dd that ITSELF breaches still disables — trusting real_dd
        # never weakens a real measured breach, it only refuses to fold in the
        # phantom effective_total.
        rm = self._rm(faithful=True)
        ok, reason = rm.can_trade(
            strategy_id=2445,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-100.0,  # healthy phantom — must NOT be the deciding value
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47376.0,
            high_water_mark=49876.0,  # real_dd −2500 breach
            historical_pnl=0.0,
            real_balance_stale=True,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert 2445 in rm._disabled_strategies

    def test_loaded_balance_still_uses_real_dd_despite_flag(self, caplog):
        # When the balance IS loaded, has_real_account must NOT shadow the real-dd
        # path: a healthy real_dd (−957) allows even with a phantom total_pnl, and
        # the new soft-hold warning must NOT fire (use_real wins).
        caplog.set_level(logging.WARNING)
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=2435,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-3540.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,  # real_dd −957 healthy
            historical_pnl=0.0,
            real_balance_stale=False,
            has_real_account=True,
        )
        assert ok is True
        assert reason == ""
        assert "max_drawdown_real_balance_unloaded" not in caplog.text

    def test_loaded_balance_real_dd_breach_still_disables_with_flag(self):
        # The genuinely-losing real account (235-class) must STILL disable on the
        # real-dd path even with has_real_account=True — the flag only governs the
        # unloaded gap, never weakens a measurable breach.
        rm = self._rm(faithful=False)
        ok, reason = rm.can_trade(
            strategy_id=2436,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=700.0,
            current_balance=47000.0,
            high_water_mark=48531.48,  # real_dd −1531.48 vs −700 limit
            historical_pnl=0.0,
            real_balance_stale=False,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert 2436 in rm._disabled_strategies


class TestHasRealAccountWiring:
    """#550/#553 — the executor derives has_real_account as the UNION of two
    balance-INDEPENDENT real-account signals:
        has_real_account = strategy.has_real_prop_account or bool(strategy.follower_accounts)
    follower_accounts (#550) is account_name-gated; has_real_prop_account (#553) is
    an EXISTS over any non-terminal prop_farm row WITHOUT the account_name filter,
    so a funded row with a NULL account_name is still recognized as real (#553 fix).
    Pin both field contracts the derivation relies on, or a truthiness regression
    silently reintroduces the #550/#553 phantom-disable."""

    def test_follower_accounts_field_defaults_to_list_not_none(self):
        import dataclasses
        from src.live.executor import LiveStrategy  # noqa: E402
        f = next(
            fld for fld in dataclasses.fields(LiveStrategy)
            if fld.name == "follower_accounts"
        )
        # default_factory=list → the field is ALWAYS a list, so bool(...) is a safe
        # has_real_account discriminant (empty=bench→False, populated=real→True).
        assert f.default_factory is list

    def test_has_real_prop_account_field_defaults_to_false(self):
        # #553: the new flag must default False so a defensively-constructed
        # LiveStrategy (tests, bench seats with no prop row) keeps byte-identical
        # phantom-path behavior — only a seat the SQL marks True opts in.
        import dataclasses
        from src.live.executor import LiveStrategy  # noqa: E402
        f = next(
            fld for fld in dataclasses.fields(LiveStrategy)
            if fld.name == "has_real_prop_account"
        )
        assert f.default is False

    def test_has_real_account_union_discriminant(self):
        # Assert the EXACT production derivation by calling the real helper the
        # executor call site uses — NOT a local re-implementation (which would
        # pass even if production used `and`). pr-test/Forge #553.
        from src.live.executor import _derive_has_real_account as derive  # noqa: E402

        # bench/SimRalph: no prop row, no followers → False (phantom path, unchanged)
        assert derive(False, []) is False
        # funded with account_name: both signals True → True
        assert derive(True, ["APEX2573690000056"]) is True
        # #553 fix: funded row with NULL account_name → follower_accounts empty,
        # but has_real_prop_account True → has_real_account stays True (was False
        # before #553, which dropped the seat to the phantom .v.0 path).
        assert derive(True, []) is True
        # mid-session refresh edge: prop EXISTS not yet recomputed, but
        # follower_accounts refreshed truthy → union still True.
        assert derive(False, ["APEX2573690000056"]) is True
        # guard the OR vs AND regression explicitly: AND would make this False.
        assert derive(True, []) is True and derive(False, ["x"]) is True

    def test_has_real_prop_account_hydrated_and_status_parity(self):
        # The SQL EXISTS flag → field hydration and the EXISTS status set are not
        # DB-unit-testable here, so pin them at source level so a deletion / drift
        # regresses LOUDLY (pr-test #553 MED-2 + LOW-1).
        import inspect
        from src.live import executor as ex  # noqa: E402
        src = inspect.getsource(ex)
        # 1. hydration line present — dropping it leaves the field at False default
        #    and silently reintroduces the #553 phantom-disable.
        assert "has_real_prop_account=bool(row.has_real_prop_account)" in src
        # 2. call site routes through the pinned helper.
        assert "has_real_account=_derive_has_real_account(" in src
        # 3. status-tuple parity: the #553 EXISTS list MUST match the 6 non-terminal
        #    statuses the followers join uses; drift would silently narrow the fix.
        #    The EXISTS subquery (account_name-INDEPENDENT) carries the parity copy.
        assert "pfa_real.status IN (" in src
        # both the followers join and the #553 EXISTS reference all 6 statuses
        for st in ("'eval'", "'eval_passed'", "'pa_pending'", "'pa_active'", "'funded'", "'payout_received'"):
            assert src.count(st) >= 3, f"status {st} missing from a SQL fragment (followers / real_bal / #553 EXISTS)"


class TestStaleNoDllFloorAlarm:
    """#553 — one-shot operator alarm for the DLL=0 stale-window residual.

    A REAL seat trading on a STALE balance whose only intraday floor would be
    daily_loss_limit, but DLL is None/0 (e.g. Apex intraday-trail pre-#470), has
    NO intraday maxDD floor until the twice-daily balance feed refreshes. The
    alarm surfaces the lagging feed; it is deduped per strategy and re-arms when
    the balance is fresh again. It must NOT fire for a seat that has a DLL floor,
    a fresh balance, or no real account.
    """

    TOKEN = "real_account_stale_balance_no_intraday_floor"

    def _rm(self, faithful: bool = True) -> RiskManager:
        # Production runs faithful; the alarm rides the has_real_account disjunct.
        rm = RiskManager()
        rm._backtest_faithful = faithful
        return rm

    def _call(self, rm, sid, *, stale, dll, has_real=True):
        # Healthy real_dd (−957) well inside max_drawdown so the breaker does NOT
        # disable — isolates the alarm from the disable path.
        return rm.can_trade(
            strategy_id=sid,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=dll,
            max_drawdown=2000.0,
            current_balance=48919.38,
            high_water_mark=49876.46,
            historical_pnl=0.0,
            real_balance_stale=stale,
            has_real_account=has_real,
        )

    def test_stale_real_no_dll_fires_once(self, caplog):
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        ok1, _ = self._call(rm, 55301, stale=True, dll=0.0)
        ok2, _ = self._call(rm, 55301, stale=True, dll=0.0)  # same seat, still stale
        assert ok1 is True and ok2 is True  # alarm does not block trading
        # Deduped: exactly one alarm line across the two stale ticks.
        assert caplog.text.count(self.TOKEN) == 1

    def test_stale_real_none_dll_also_fires(self, caplog):
        # DLL None (not just 0) is equally floorless.
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        self._call(rm, 55302, stale=True, dll=None)
        assert caplog.text.count(self.TOKEN) == 1

    def test_stale_real_with_dll_floor_no_alarm(self, caplog):
        # A positive daily_loss_limit IS an intraday floor → no residual → no alarm.
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        self._call(rm, 55303, stale=True, dll=500.0)
        assert self.TOKEN not in caplog.text

    def test_fresh_real_no_alarm(self, caplog):
        # Fresh balance → real_dd is current → no stale residual → no alarm.
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        self._call(rm, 55304, stale=False, dll=0.0)
        assert self.TOKEN not in caplog.text

    def test_non_real_seat_no_alarm(self, caplog):
        # has_real_account=False (non-faithful bench-with-balance) → gated out.
        caplog.set_level(logging.ERROR)
        rm = self._rm(faithful=False)
        self._call(rm, 55305, stale=True, dll=0.0, has_real=False)
        assert self.TOKEN not in caplog.text

    def test_rearms_when_balance_fresh_again(self, caplog):
        # stale (fire) → fresh (clears) → stale again (fires anew) = 2 total.
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        self._call(rm, 55306, stale=True, dll=0.0)   # fire #1
        self._call(rm, 55306, stale=False, dll=0.0)  # balance fresh → re-arm
        self._call(rm, 55306, stale=True, dll=0.0)   # fire #2
        assert caplog.text.count(self.TOKEN) == 2

    def test_alarm_and_disable_coexist_on_breaching_tick(self, caplog):
        # pr-test #553: a stale real seat whose real_dd ALSO breaches max_drawdown
        # must BOTH alarm (it sits before the breaker) AND disable on the same tick —
        # proving the alarm is not on an early-return path that skips the disable.
        caplog.set_level(logging.ERROR)
        rm = self._rm()
        ok, reason = rm.can_trade(
            strategy_id=55307,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,          # no intraday floor → alarm eligible
            max_drawdown=2000.0,
            current_balance=47800.0,       # real_dd = -2076 → breaches -2000
            high_water_mark=49876.0,
            historical_pnl=0.0,
            real_balance_stale=True,
            has_real_account=True,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"
        assert self.TOKEN in caplog.text                       # alarm still fired
        assert "max_drawdown_hit_disabling_real" in caplog.text  # and the disable


class TestComputeRealBalanceStale:
    """#476 — pure staleness helper feeding the max_drawdown breaker.

    Fails toward STALE (stricter breaker) whenever freshness cannot be proven,
    never toward optimistic trust.
    """

    def _fn(self):
        from src.live.executor import _compute_real_balance_stale  # noqa: E402
        return _compute_real_balance_stale

    def test_fresh_balance_not_stale(self):
        from datetime import datetime as _dt, timedelta
        now = _dt(2026, 6, 5, 13, 30, 0)
        ts = now - timedelta(days=3)  # within the 4.5d window
        assert self._fn()(ts, now) is False

    def test_old_balance_is_stale(self):
        from datetime import datetime as _dt, timedelta
        now = _dt(2026, 6, 5, 13, 30, 0)
        ts = now - timedelta(days=5)  # beyond the 4.5d window
        assert self._fn()(ts, now) is True

    def test_exact_boundary_not_stale(self):
        # threshold is `> threshold_seconds` (strict), so exactly 4.5d → NOT stale.
        from datetime import datetime as _dt, timedelta
        now = _dt(2026, 6, 5, 13, 30, 0)
        ts = now - timedelta(seconds=4.5 * 24 * 3600)
        assert self._fn()(ts, now) is False

    def test_none_timestamp_is_stale_failsafe(self):
        # Real balance present but never timestamped → cannot prove fresh → STALE.
        from datetime import datetime as _dt
        now = _dt(2026, 6, 5, 13, 30, 0)
        assert self._fn()(None, now) is True

    def test_tz_aware_timestamp_normalized_not_raises(self):
        # DB column is naive UTC, but a tz-aware value must not raise the
        # subtraction TypeError — it is normalized to naive UTC first.
        from datetime import datetime as _dt, timedelta, timezone as _tz
        now = _dt(2026, 6, 5, 13, 30, 0)  # naive UTC
        ts = (now - timedelta(days=1)).replace(tzinfo=_tz.utc)  # aware, 1d old
        assert self._fn()(ts, now) is False  # 1d < 4.5d, and no exception


# ---------------------------------------------------------------------------
# _strategy_field_fingerprint + hot-reload detection
# ---------------------------------------------------------------------------

def _make_strategy(
    sid: int = 1,
    daily_loss_limit=5000.0,
    max_drawdown=2000.0,
    contract_size=1.0,
    max_positions=None,
    session_start=None,
    session_end=None,
    trading_days=None,
    orphan_quarantined_at=None,
    entry_timing_mode="signal_close",
    role="bench",
    executor_revision="stable",
):
    """Build a minimal LiveStrategy-like object for fingerprint tests."""
    session = get_session_config(
        session_start=session_start,
        session_end=session_end,
        trading_days=trading_days,
    )
    strat = MagicMock()
    strat.id = sid
    strat.daily_loss_limit = daily_loss_limit
    strat.max_drawdown = max_drawdown
    strat.contract_size = contract_size
    strat.max_positions = max_positions
    strat.session = session
    strat.orphan_quarantined_at = orphan_quarantined_at
    # V4.1.44 (issue #313): the executor fingerprint includes entry_timing_mode
    # via getattr(s, "entry_timing_mode", "signal_close"). On a bare MagicMock
    # that getattr auto-creates a child mock, which never compares equal to the
    # DB-side string. Set a concrete value so the in-memory fingerprint matches.
    strat.entry_timing_mode = entry_timing_mode
    strat.role = role
    strat.executor_revision = executor_revision
    return strat


def _make_db_row(**kwargs):
    """Minimal row namespace matching _maybe_reload_strategies SELECT."""
    defaults = dict(
        id=1,
        daily_loss_limit=5000.0,
        max_drawdown=2000.0,
        contract_size=1.0,
        max_positions=None,
        session_start=None,
        session_end=None,
        trading_days=None,
        orphan_quarantined_at=None,
        # V4.1.44 (issue #313): _maybe_reload_strategies selects ls.entry_timing_mode
        # and reads row.entry_timing_mode. Without this key the SimpleNamespace row
        # raises AttributeError in the dispatch path.
        entry_timing_mode="signal_close",
        # #1097: both fields are selected and compared by the reload path.
        role="bench",
        executor_revision="stable",
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _db_fp(row) -> tuple:
    """Reproduce the DB-side fingerprint computed in _maybe_reload_strategies."""
    return (
        float(row.daily_loss_limit) if row.daily_loss_limit is not None else None,
        float(row.max_drawdown) if row.max_drawdown is not None else None,
        float(row.contract_size or 1.0),
        row.max_positions,
        row.session_start or _time(9, 30),
        row.session_end or _time(16, 0),
        row.trading_days or "Mon,Tue,Wed,Thu,Fri",
        row.orphan_quarantined_at is not None,
        # V4.1.44 (issue #313): mirror the executor's trailing fingerprint element
        # so both sides compare with the same arity and ordering.
        row.entry_timing_mode or "signal_close",
        row.role or "",
        row.executor_revision or "stable",
    )


class TestHotReloadFingerprint:
    """_strategy_field_fingerprint detects all tracked field changes."""

    def _fp(self, strat):
        from src.live.executor import StrategyExecutor
        return StrategyExecutor._strategy_field_fingerprint(strat)

    def test_unchanged_fingerprint_matches(self):
        strat = _make_strategy(sid=1, daily_loss_limit=5000.0)
        row = _make_db_row(id=1, daily_loss_limit=5000.0)
        assert _db_fp(row) == self._fp(strat)

    def test_detects_daily_loss_limit_change(self):
        strat = _make_strategy(sid=1, daily_loss_limit=0.0)
        row = _make_db_row(id=1, daily_loss_limit=5000.0)
        assert _db_fp(row) != self._fp(strat)

    def test_detects_max_drawdown_change(self):
        strat = _make_strategy(sid=1, max_drawdown=1000.0)
        row = _make_db_row(id=1, max_drawdown=3000.0)
        assert _db_fp(row) != self._fp(strat)

    def test_unchanged_none_max_drawdown_matches(self):
        strat = _make_strategy(sid=1, max_drawdown=None)
        row = _make_db_row(id=1, max_drawdown=None)
        assert _db_fp(row) == self._fp(strat)

    def test_detects_contract_size_change(self):
        strat = _make_strategy(sid=1, contract_size=0.5)
        row = _make_db_row(id=1, contract_size=1.0)
        assert _db_fp(row) != self._fp(strat)

    def test_detects_max_positions_change(self):
        strat = _make_strategy(sid=1, max_positions=1)
        row = _make_db_row(id=1, max_positions=3)
        assert _db_fp(row) != self._fp(strat)

    def test_detects_role_change(self):
        strat = _make_strategy(sid=1, role="bench")
        row = _make_db_row(id=1, role="live")
        assert _db_fp(row) != self._fp(strat)

    def test_detects_executor_revision_change(self):
        strat = _make_strategy(sid=1, executor_revision="stable")
        row = _make_db_row(id=1, executor_revision="canary")
        assert _db_fp(row) != self._fp(strat)

    def test_detects_orphan_quarantined_at_set_to_null(self):
        """Issue #237: clear_orphan.py sets orphan_quarantined_at = NULL in DB.

        In-memory LiveStrategy still has the timestamp; DB has NULL. Fingerprint
        must diverge so the reload tick rebuilds the in-memory state with the
        cleared value, otherwise the strategy stays blocked until executor
        restart.
        """
        from datetime import datetime
        strat = _make_strategy(sid=1, orphan_quarantined_at=datetime(2026, 5, 14, 13, 0))
        row = _make_db_row(id=1, orphan_quarantined_at=None)
        assert _db_fp(row) != self._fp(strat)

    def test_detects_orphan_quarantined_at_set_to_timestamp(self):
        """Symmetric case: in-memory was clear, DB is now quarantined.

        Should also trigger reload so the in-memory state catches up to the
        quarantine flag and the strategy is blocked on the next risk gate.
        """
        from datetime import datetime
        strat = _make_strategy(sid=1, orphan_quarantined_at=None)
        row = _make_db_row(id=1, orphan_quarantined_at=datetime(2026, 5, 14, 13, 0))
        assert _db_fp(row) != self._fp(strat)

    def test_unchanged_orphan_quarantined_at_matches(self):
        """Both sides set to the same timestamp → fingerprint encodes
        only the boolean, so the equality holds even if exact ts differ.
        """
        from datetime import datetime
        strat = _make_strategy(sid=1, orphan_quarantined_at=datetime(2026, 5, 14, 12, 0))
        row = _make_db_row(id=1, orphan_quarantined_at=datetime(2026, 5, 14, 18, 0))
        # Both encoded as `True` for the is-set flag → equal.
        assert _db_fp(row) == self._fp(strat)


class TestFeatureRouterSnapshotLoad:
    """#1097 feature config reads are immutable snapshots and fail closed."""

    def test_loads_known_feature_phases_inside_savepoint(self):
        from src.live.executor import StrategyExecutor

        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [
            SimpleNamespace(feature_name="canary_selfcheck", phase="canary")
        ]

        router = StrategyExecutor._feature_router_from_db(db)

        db.begin_nested.assert_called_once_with()
        assert router.enabled(
            "canary_selfcheck", role="bench", executor_revision="canary"
        ) is True
        assert router.enabled(
            "canary_selfcheck", role="live", executor_revision="canary"
        ) is False

    def test_db_error_returns_empty_router(self):
        from src.live.executor import StrategyExecutor

        db = MagicMock()
        db.execute.side_effect = RuntimeError("feature table unavailable")

        router = StrategyExecutor._feature_router_from_db(db)

        db.begin_nested.assert_called_once_with()
        assert router.enabled(
            "canary_selfcheck", role="bench", executor_revision="canary"
        ) is False


class TestHotReloadDispatch:
    """_maybe_reload_strategies triggers reload when fields diverge."""

    def _executor(self, strategies):
        from src.live.executor import StrategyExecutor
        executor = StrategyExecutor.__new__(StrategyExecutor)
        executor.strategies = strategies
        executor._reload_strategies = AsyncMock()
        executor._ensure_strategy_subscriptions = AsyncMock()
        executor._maybe_refresh_follower_accounts = AsyncMock()
        return executor

    def _run(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    def _patched_db(self, rows):
        mock_db = MagicMock()
        mock_db.execute.return_value.fetchall.return_value = rows
        ctx = MagicMock()
        ctx.__enter__ = MagicMock(return_value=mock_db)
        ctx.__exit__ = MagicMock(return_value=False)
        return patch("src.live.executor.get_db", return_value=ctx)

    def test_reload_triggered_on_field_change(self):
        """daily_loss_limit changes from 0→5000 in DB → _reload_strategies called."""
        strat = _make_strategy(sid=1, daily_loss_limit=0.0)
        executor = self._executor([strat])
        row = _make_db_row(id=1, daily_loss_limit=5000.0)

        with self._patched_db([row]):
            self._run(executor._maybe_reload_strategies())

        executor._reload_strategies.assert_called_once()

    def test_no_reload_when_fields_match(self):
        """No reload when DB and in-memory values match exactly."""
        strat = _make_strategy(sid=1, daily_loss_limit=5000.0)
        executor = self._executor([strat])
        row = _make_db_row(id=1, daily_loss_limit=5000.0)

        with self._patched_db([row]):
            self._run(executor._maybe_reload_strategies())

        executor._reload_strategies.assert_not_called()

    def test_reload_triggered_on_id_set_change(self):
        """Adding a new strategy ID still triggers reload."""
        strat = _make_strategy(sid=1, daily_loss_limit=5000.0)
        executor = self._executor([strat])
        rows = [
            _make_db_row(id=1, daily_loss_limit=5000.0),
            _make_db_row(id=2, daily_loss_limit=5000.0),  # new
        ]

        with self._patched_db(rows):
            self._run(executor._maybe_reload_strategies())

        executor._reload_strategies.assert_called_once()

    def test_reload_triggered_on_orphan_quarantined_at_clear(self):
        """Issue #237 regression test: simulate the clear_orphan.py flow.

        In-memory strategy carries an orphan_quarantined_at timestamp; the DB
        row is now NULL (clear_orphan.py just ran). Reload detector MUST fire
        so the in-memory LiveStrategy is rebuilt with the cleared value and
        the next signal_pipeline tick removes the strategy from
        risk_block_breakdown.orphan_quarantined.
        """
        from datetime import datetime
        strat = _make_strategy(
            sid=1, daily_loss_limit=5000.0,
            orphan_quarantined_at=datetime(2026, 5, 14, 13, 0),
        )
        executor = self._executor([strat])
        # Same id, same fields, orphan_quarantined_at toggled from set → NULL.
        row = _make_db_row(id=1, daily_loss_limit=5000.0, orphan_quarantined_at=None)

        with self._patched_db([row]):
            self._run(executor._maybe_reload_strategies())

        executor._reload_strategies.assert_called_once()


# ---------------------------------------------------------------------------
# #576 ask 3 — persistent unloaded-balance alarm must reach Telegram
# ---------------------------------------------------------------------------

class TestUnloadedPersistentTelegram:
    """#576: on 2026-06-11 the one-shot 🚨 max_drawdown_real_balance_unloaded_persistent
    ERROR reached only the journal and seat 278 stayed soft-blocked all session
    (76 blocks). The escalation must also page via Telegram — fire-and-forget,
    one-shot per seat per gap, and NEVER able to break the risk gate."""

    @staticmethod
    def _mod():
        """Return the REAL src.live.risk module, healing sibling sys.modules
        pollution: test_bar_export_alert.py stubs src.live.risk as a MagicMock
        (sys.modules.setdefault) when it is collected first, which turns every
        call in this file into a silent MagicMock no-op. risk.py is
        dependency-light (its src.config import is lazy inside __init__), so
        re-importing the real module here is safe under the sibling's stubs."""
        import importlib
        mod = sys.modules.get("src.live.risk")
        if mod is None or isinstance(mod, MagicMock):
            sys.modules.pop("src.live.risk", None)
            mod = importlib.import_module("src.live.risk")
        return mod

    def _rm(self, faithful: bool = False):
        rm = self._mod().RiskManager()
        rm._backtest_faithful = faithful
        return rm

    def _unloaded_call(self, rm, sid: int):
        return rm.can_trade(
            strategy_id=sid,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-50.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            historical_pnl=0.0,
            has_real_account=True,
        )

    def test_persistent_escalation_sends_telegram_once(self, monkeypatch):
        # The Telegram send fires exactly once per gap, alongside the one-shot
        # journal ERROR — repeated unmeasurable cycles must not re-page.
        risk_mod = self._mod()
        calls: list[tuple[int, float]] = []
        monkeypatch.setattr(
            risk_mod, "_send_unloaded_persistent_telegram",
            lambda sid, dur: calls.append((sid, dur)),
        )
        rm = self._rm(faithful=False)
        rm._unloaded_balance_escalate_seconds = 0.0  # escalate on first sight
        for _ in range(3):
            ok, reason = self._unloaded_call(rm, 5760)
            assert ok is False
            assert reason == "max_drawdown_real_balance_unloaded"
        assert len(calls) == 1
        assert calls[0][0] == 5760

    def test_pre_escalation_warning_does_not_page(self, monkeypatch):
        # Below the 900s threshold the recurring WARNING is journal-only.
        risk_mod = self._mod()
        calls: list[tuple[int, float]] = []
        monkeypatch.setattr(
            risk_mod, "_send_unloaded_persistent_telegram",
            lambda sid, dur: calls.append((sid, dur)),
        )
        rm = self._rm(faithful=False)  # default 900s threshold — not reached
        ok, reason = self._unloaded_call(rm, 5761)
        assert ok is False
        assert reason == "max_drawdown_real_balance_unloaded"
        assert calls == []

    def test_post_body_sends_with_alarm_token(self, monkeypatch):
        # Sync body: posts to the Telegram API with the greppable alarm token,
        # token/chat from pydantic settings (NOT os.environ).
        risk_mod = self._mod()
        posted: dict = {}

        class _FakeRequests:
            @staticmethod
            def post(url, json=None, timeout=None):
                posted["url"] = url
                posted["json"] = json
                posted["timeout"] = timeout
                return SimpleNamespace(status_code=200, text="ok")

        monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
        monkeypatch.setattr(
            sys.modules["src.config"], "get_settings",
            lambda: SimpleNamespace(telegram_bot_token="TOK576", telegram_chat_id="CHAT576"),
        )
        risk_mod._post_unloaded_persistent_telegram(278, 900.0)
        assert "TOK576" in posted["url"]
        assert posted["json"]["chat_id"] == "CHAT576"
        assert "max_drawdown_real_balance_unloaded_persistent" in posted["json"]["text"]
        assert "strategy_id=278" in posted["json"]["text"]
        assert posted["timeout"] == 10

    def test_post_body_logs_non_200(self, monkeypatch, caplog):
        # feedback_curl_silent_telegram_failure: a non-200 must be surfaced.
        risk_mod = self._mod()
        caplog.set_level(logging.WARNING, logger="src.live.risk")

        class _FakeRequests:
            @staticmethod
            def post(url, json=None, timeout=None):
                return SimpleNamespace(status_code=500, text="server error")

        monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
        monkeypatch.setattr(
            sys.modules["src.config"], "get_settings",
            lambda: SimpleNamespace(telegram_bot_token="T", telegram_chat_id="C"),
        )
        risk_mod._post_unloaded_persistent_telegram(278, 900.0)
        assert "telegram_send_non_200" in caplog.text
        assert "\U0001f6a8" in caplog.text  # 🚨 — must clear the monitor-grep threshold

    def test_post_body_never_raises(self, monkeypatch, caplog):
        # A Telegram failure can NEVER break the risk gate.
        risk_mod = self._mod()
        caplog.set_level(logging.WARNING, logger="src.live.risk")

        class _FakeRequests:
            @staticmethod
            def post(url, json=None, timeout=None):
                raise RuntimeError("network down")

        monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
        monkeypatch.setattr(
            sys.modules["src.config"], "get_settings",
            lambda: SimpleNamespace(telegram_bot_token="T", telegram_chat_id="C"),
        )
        risk_mod._post_unloaded_persistent_telegram(278, 900.0)  # must not raise
        assert "telegram_send_exception" in caplog.text
        assert "\U0001f6a8" in caplog.text  # 🚨 — must clear the monitor-grep threshold

    def test_post_body_skips_when_unconfigured(self, monkeypatch):
        risk_mod = self._mod()
        posted: list = []

        class _FakeRequests:
            @staticmethod
            def post(url, json=None, timeout=None):
                posted.append(url)
                return SimpleNamespace(status_code=200, text="ok")

        monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
        monkeypatch.setattr(
            sys.modules["src.config"], "get_settings",
            lambda: SimpleNamespace(telegram_bot_token="", telegram_chat_id=""),
        )
        risk_mod._post_unloaded_persistent_telegram(278, 900.0)
        assert posted == []

    def test_wrapper_executes_post_on_thread(self, monkeypatch):
        # The wrapper must actually run the POST (on a daemon thread, so the
        # event loop is never blocked).
        import threading as _threading
        risk_mod = self._mod()
        done = _threading.Event()

        class _FakeRequests:
            @staticmethod
            def post(url, json=None, timeout=None):
                done.set()
                return SimpleNamespace(status_code=200, text="ok")

        monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
        monkeypatch.setattr(
            sys.modules["src.config"], "get_settings",
            lambda: SimpleNamespace(telegram_bot_token="T", telegram_chat_id="C"),
        )
        risk_mod._send_unloaded_persistent_telegram(278, 900.0)
        assert done.wait(timeout=10), "telegram POST never executed on the worker thread"
