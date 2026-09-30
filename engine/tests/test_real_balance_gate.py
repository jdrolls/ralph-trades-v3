"""Regression tests for real-balance and carried-P&L diagnostics in RiskManager.

Issue #2022 makes the former #387 near-floor and #388 max-drawdown entry
breakers observational. The configured daily loss limit remains an entry gate;
firm-floor distance and historical losses must remain visible without vetoing
an enabled strategy. Unknown firms and missing balances cannot veto entries.
"""

import pytest

from src.live.risk import RiskManager  # noqa: E402


def _rm() -> RiskManager:
    return RiskManager()


# ---------------------------------------------------------------------------
# #387 — real-balance drawdown gate
# ---------------------------------------------------------------------------

class TestRealBalanceDrawdownGate:
    """Firm-floor distance is recorded but never blocks configured entries."""

    def test_a_bulenox_near_floor_observed(self, caplog):
        """Bulenox: $749.06 floor distance < $1,440 proxy buffer."""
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
        assert (ok, reason) == (True, "")
        assert "real_account_near_drawdown_floor_observed" in caplog.text
        assert "distance=749.06" in caplog.text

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

    def test_apex_near_floor_observed(self, caplog):
        """Apex floor is resolved and diagnosed, not treated as an entry veto."""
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
        assert (ok, reason) == (True, "")
        assert "real_account_near_drawdown_floor_observed" in caplog.text
        assert "firm=apex" in caplog.text
        assert "distance=249.06" in caplog.text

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

    def test_daily_loss_limit_proxy_is_observational_when_worst_case_missing(self, caplog):
        """Goat's $100 floor distance is logged using the DLL proxy, not vetoed."""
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
        assert (ok, reason) == (True, "")
        assert "real_account_near_drawdown_floor_observed" in caplog.text
        assert "worst_case=1250.00" in caplog.text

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

    def test_max_drawdown_with_low_real_balance_is_observational(self, caplog):
        """Even measured real drawdown logs a diagnostic rather than vetoing."""
        ok, reason = _rm().can_trade(
            strategy_id=7,
            current_position=0,
            daily_pnl=0.0,
            total_pnl=-2500.0,  # below -max_drawdown
            max_positions=None,
            daily_loss_limit=0.0,
            max_drawdown=2000.0,
            current_balance=47400.0,  # below the observed firm floor
            high_water_mark=50000.0,
            account_size=50000.0,
            firm="bulenox",
            drawdown_type="eod",
            contract_worst_case_loss=720.0,
        )
        assert (ok, reason) == (True, "")
        assert "max_drawdown_hit_observed_real" in caplog.text
        assert "real_dd=-2600.00" in caplog.text


# ---------------------------------------------------------------------------
# #388 — historical_pnl carry-forward into max-drawdown observations
# ---------------------------------------------------------------------------

class TestHistoricalPnlCarryForward:
    """historical_pnl is included in max-drawdown diagnostics, not entry vetoes."""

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

    def test_carried_history_is_observed_without_veto(self, caplog):
        """The carried loss remains visible after a strategy reset but cannot block."""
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
        assert (ok, reason) == (True, "")
        assert "max_drawdown_hit_observed" in caplog.text
        assert "effective_total=-2200.0" in caplog.text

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
