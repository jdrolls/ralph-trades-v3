"""
Unit tests for the #387 real-balance drawdown gate and the #388 historical_pnl
carry-forward in RiskManager.can_trade.

Issue #387 (P1 trading-safety gap): risk.py had NO awareness of the linked
prop-firm account's real balance vs. its trailing-drawdown floor. A funded
account $749 from its blow floor looked safe to the executor because it only
saw a $2,000 max_drawdown headroom. The new ADDITIVE, FAIL-OPEN gate blocks new
entries when the account is closer to the firm floor than
`real_balance_safety_buffer` x worst-case single-trade loss.

Issue #388 (P2): live_strategies.total_pnl resets on strategy switch / data
refresh. The new `historical_pnl` kwarg carries forward prior cumulative P&L
into the max_drawdown breaker. Default 0.0 → behavior unchanged.

Design contract verified here:
  - ADDITIVE: the gate only ADDS a new block reason; existing gates intact.
  - FAIL-OPEN: any error (unknown firm, bad data) logs a warning and falls
    THROUGH to existing gates — never blocks all trading on a bug.
  - When real-balance data is None, behavior is byte-identical to before.

risk.py is dependency-light (logging / time / dataclasses / typing only) and
the gate's `from src.core.firm_configs import get_firm_config` is a real import
exercised here, so these tests need numpy/pandas available (they are on dora).
"""

import pytest

from src.live.risk import RiskManager  # noqa: E402


def _rm() -> RiskManager:
    return RiskManager()


# ---------------------------------------------------------------------------
# #387 — real-balance drawdown gate
# ---------------------------------------------------------------------------

class TestRealBalanceDrawdownGate:
    """The new gate blocks when the account is near its firm trailing floor."""

    def test_a_bulenox_near_floor_blocks(self):
        """(a) Bulenox 50K, balance=48249.06, hwm=50000 → floor=47500,
        distance=749.06 < 2 x 720 = 1440 → BLOCK."""
        ok, reason = _rm().can_trade(
            strategy_id=1,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48249.06,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="bulenox",
            drawdown_type="eod",
            contract_worst_case_loss=720.0,
            real_balance_safety_buffer=2.0,
        )
        assert ok is False, f"expected BLOCK, got reason={reason!r}"
        assert reason == "real_account_near_drawdown_floor"

    def test_b_bulenox_safe_distance_allows(self):
        """(b) Same firm but balance=49900 → floor=47500, distance=2400 >
        1440 → ALLOW."""
        ok, reason = _rm().can_trade(
            strategy_id=2,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=49900.0,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="bulenox",
            drawdown_type="eod",
            contract_worst_case_loss=720.0,
            real_balance_safety_buffer=2.0,
        )
        assert ok is True, f"expected ALLOW, got reason={reason!r}"
        assert reason == ""

    def test_apex_near_floor_blocks(self):
        """Apex 50K (trailing_drawdown=2000): balance=48249.06, hwm=50000 →
        floor=48000, distance=249.06 < 2 x 720 = 1440 → BLOCK. Regression for
        the 'Unknown firm: apex' fail-open that left Apex accounts unprotected."""
        ok, reason = _rm().can_trade(
            strategy_id=10,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48249.06,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="apex",
            drawdown_type="intraday",
            contract_worst_case_loss=720.0,
            real_balance_safety_buffer=2.0,
        )
        assert ok is False, f"expected BLOCK, got reason={reason!r}"
        assert reason == "real_account_near_drawdown_floor"

    def test_apex_safe_distance_allows(self):
        """Apex 50K: balance=49900, hwm=50000 → floor=48000, distance=1900 >
        1440 → ALLOW (gate resolves Apex, does not fail-open)."""
        ok, reason = _rm().can_trade(
            strategy_id=11,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=49900.0,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="apex",
            drawdown_type="intraday",
            contract_worst_case_loss=720.0,
            real_balance_safety_buffer=2.0,
        )
        assert ok is True, f"expected ALLOW, got reason={reason!r}"
        assert reason == ""


class TestApexFirmConfigResolution:
    """get_firm_config resolves Apex without raising, sourced from APEX_V4_ACCOUNTS."""

    def test_apex_resolves_and_matches_native_source(self):
        from src.core.apex import APEX_V4_ACCOUNTS
        from src.core.firm_configs import get_firm_config

        for size, native in APEX_V4_ACCOUNTS.items():
            cfg = get_firm_config("apex", size)
            assert cfg.firm_name == "apex"
            assert cfg.trailing_drawdown == native.trailing_drawdown
        # Case-insensitive, matches the executor's lowercased firm string.
        assert get_firm_config("APEX", 50000).trailing_drawdown == 2000

    def test_c_no_real_balance_allows(self):
        """(c) current_balance=None → no new behavior; falls to existing gates,
        which pass for this benign input → ALLOW."""
        ok, reason = _rm().can_trade(
            strategy_id=3,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=None,
            high_water_mark=None,
            account_size=None,
            firm=None,
            drawdown_type=None,
            contract_worst_case_loss=720.0,
        )
        assert ok is True, f"expected ALLOW, got reason={reason!r}"
        assert reason == ""

    def test_d_unknown_firm_fail_open_allows(self):
        """(d) firm='nonexistent' → get_firm_config raises KeyError; the gate
        is FAIL-OPEN so it logs a warning and falls through → ALLOW (no crash)."""
        ok, reason = _rm().can_trade(
            strategy_id=4,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=48000.0,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="nonexistent",
            drawdown_type="eod",
            contract_worst_case_loss=720.0,
        )
        assert ok is True, f"expected fail-open ALLOW, got reason={reason!r}"
        assert reason == ""

    def test_falls_back_to_daily_loss_limit_when_worst_case_missing(self):
        """When contract_worst_case_loss is None, the buffer is sized off
        daily_loss_limit. Goat 50K: floor=hwm-2000. balance=48100, hwm=50000 →
        floor=48000, distance=100 < 2 x daily_loss_limit(1250)=2500 → BLOCK."""
        ok, reason = _rm().can_trade(
            strategy_id=5,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=1250.0,
            max_drawdown=2000.0,
            current_balance=48100.0,
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="goat",
            drawdown_type="eod",
            contract_worst_case_loss=None,
            real_balance_safety_buffer=2.0,
        )
        assert ok is False, f"expected BLOCK via daily_loss_limit fallback, got {reason!r}"
        assert reason == "real_account_near_drawdown_floor"

    def test_unsizable_buffer_skips_gate(self):
        """No worst_case and no positive daily_loss_limit → cannot size buffer →
        skip the gate (fail-open) even though the account is near the floor."""
        ok, reason = _rm().can_trade(
            strategy_id=6,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=0.0,
            max_positions=None,
            daily_loss_limit=0.0,  # treated as unconfigured
            max_drawdown=2000.0,
            current_balance=47600.0,  # just $100 above the bulenox floor
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="bulenox",
            drawdown_type="eod",
            contract_worst_case_loss=None,
            real_balance_safety_buffer=2.0,
        )
        assert ok is True, f"expected gate skipped (ALLOW), got reason={reason!r}"
        assert reason == ""

    def test_existing_max_drawdown_breaker_still_fires(self):
        """ADDITIVE proof: with safe real balance, the EXISTING max_drawdown
        breaker still trips on a catastrophic total_pnl."""
        ok, reason = _rm().can_trade(
            strategy_id=7,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-2500.0,  # below -max_drawdown
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=49900.0,  # safe distance — new gate would allow
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="bulenox",
            drawdown_type="eod",
            contract_worst_case_loss=720.0,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"


# ---------------------------------------------------------------------------
# #388 — historical_pnl carry-forward into the max_drawdown breaker
# ---------------------------------------------------------------------------

class TestHistoricalPnlCarryForward:
    """historical_pnl is added to total_pnl for the max_drawdown breaker."""

    def test_default_zero_unchanged(self):
        """Default historical_pnl=0.0 → behavior identical to before: a
        total_pnl above the floor is allowed."""
        ok, reason = _rm().can_trade(
            strategy_id=10,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-1500.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
        )
        assert ok is True, f"expected ALLOW, got reason={reason!r}"

    def test_carried_history_trips_breaker(self):
        """A fresh total_pnl=-500 looks safe, but a carried historical_pnl of
        -1700 pushes effective_total to -2200 <= -2000 → BLOCK. This is the
        exact reset-erases-drawdown bug #388 guards against."""
        ok, reason = _rm().can_trade(
            strategy_id=11,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-500.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            historical_pnl=-1700.0,
        )
        assert ok is False
        assert reason == "max_drawdown_circuit_breaker"

    def test_positive_history_does_not_falsely_trip(self):
        """Positive carried history must not push a losing strategy over the
        floor incorrectly — it makes the effective total LESS negative."""
        ok, reason = _rm().can_trade(
            strategy_id=12,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-1900.0,
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            historical_pnl=500.0,  # effective_total = -1400 > -2000
        )
        assert ok is True, f"expected ALLOW, got reason={reason!r}"
