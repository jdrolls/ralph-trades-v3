"""Tests for the Bulenox news-lockout gate inside StrategyExecutor.

The gate is a pure-logic helper that takes a LiveStrategy-shaped object
and a tz-aware datetime, then consults the in-memory news calendar. We
test it without invoking broker constructors by using
`StrategyExecutor.__new__(StrategyExecutor)` to get a bound method.

Note: skipped when running outside the production VPS — `src.live.executor`
imports `ib_async` for IBKR market data, which is not part of the dev-mode
install. CI on dora picks these tests up; local runs skip cleanly.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

# ib_async is a hard requirement of src.live.executor; skip the file
# entirely when running off a workstation without it.
pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402

UTC = ZoneInfo("UTC")
ET = ZoneInfo("America/New_York")


@pytest.fixture
def executor() -> StrategyExecutor:
    """Build a StrategyExecutor without invoking broker constructors."""
    return StrategyExecutor.__new__(StrategyExecutor)


def _strat(
    follower_firms: tuple[str, ...] = (),
    follower_accounts: tuple[str, ...] = (),
) -> SimpleNamespace:
    """Build a LiveStrategy-shaped proxy for the gate."""
    return SimpleNamespace(
        id=1,
        winner_name="Test Strat",
        sim_account_id=10,
        broker_account_name="SimCT-Bulenox-1",
        follower_firms=list(follower_firms),
        follower_accounts=list(follower_accounts),
    )


def test_no_followers_returns_none(executor: StrategyExecutor) -> None:
    """Sim-only strategy must not be suppressed even inside lockout window."""
    strategy = _strat(follower_firms=(), follower_accounts=())
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, inside) is None


def test_non_bulenox_follower_returns_none(executor: StrategyExecutor) -> None:
    """Follower on a non-Bulenox firm must NOT trigger suppression (ISC-10 anti)."""
    strategy = _strat(follower_firms=("apex",), follower_accounts=("APEX-1",))
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, inside) is None


def test_tradeify_follower_returns_none(executor: StrategyExecutor) -> None:
    """Tradeify follower in lockout window must NOT be suppressed."""
    strategy = _strat(follower_firms=("tradeify",), follower_accounts=("TDFY-1",))
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, inside) is None


def test_bulenox_follower_outside_window_returns_none(
    executor: StrategyExecutor,
) -> None:
    """Bulenox follower OUTSIDE lockout window must not be suppressed."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    outside = datetime(2026, 5, 6, 16, 0, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, outside) is None


def test_bulenox_follower_inside_fomc_returns_event_name(
    executor: StrategyExecutor,
) -> None:
    """Bulenox follower inside FOMC window — gate returns FOMC event name."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    reason = executor._check_firm_news_lockout(strategy, inside)
    assert reason is not None
    assert "FOMC" in reason


def test_bulenox_inside_cpi_returns_event_name(executor: StrategyExecutor) -> None:
    """Bulenox follower inside CPI window — gate returns CPI event name."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    inside = datetime(2026, 5, 14, 8, 32, tzinfo=ET).astimezone(UTC)
    reason = executor._check_firm_news_lockout(strategy, inside)
    assert reason is not None
    assert "CPI" in reason


def test_bulenox_inside_nfp_returns_event_name(executor: StrategyExecutor) -> None:
    """Bulenox follower inside NFP window — gate returns NFP event name."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    inside = datetime(2026, 5, 1, 8, 30, tzinfo=ET).astimezone(UTC)
    reason = executor._check_firm_news_lockout(strategy, inside)
    assert reason is not None
    assert "NFP" in reason


def test_naive_datetime_handled_as_utc(executor: StrategyExecutor) -> None:
    """Gate accepts naive datetimes by treating them as UTC."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    inside_utc_naive = (
        datetime(2026, 5, 6, 14, 30, tzinfo=ET)
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    reason = executor._check_firm_news_lockout(strategy, inside_utc_naive)
    assert reason is not None


def test_mixed_firms_with_bulenox_suppresses(executor: StrategyExecutor) -> None:
    """Strategy with multiple firms including Bulenox is suppressed (ISC-10)."""
    strategy = _strat(
        follower_firms=("apex", "bulenox", "tradeify"),
        follower_accounts=("APEX-1", "BX-1", "TDFY-1"),
    )
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    reason = executor._check_firm_news_lockout(strategy, inside)
    assert reason is not None


def test_apex_only_not_suppressed_during_fomc(executor: StrategyExecutor) -> None:
    """ISC-21 anti: pure-Apex strategy is unaffected by Bulenox calendar."""
    strategy = _strat(follower_firms=("apex",), follower_accounts=("APEX-1",))
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, inside) is None


def test_just_outside_fomc_window_lower_bound(
    executor: StrategyExecutor,
) -> None:
    """1 sec before lockout_start must NOT suppress — fence-post check."""
    strategy = _strat(follower_firms=("bulenox",), follower_accounts=("BX-1",))
    just_before = datetime(2026, 5, 6, 14, 14, 59, tzinfo=ET).astimezone(UTC)
    assert executor._check_firm_news_lockout(strategy, just_before) is None


def test_news_backstop_mirror_matches_registry() -> None:
    """#599 (Cato re-verify): the except-path backstop mirror MUST equal the live
    news-enforced registry, or a second enrolled firm would silently fail-OPEN on
    a calendar-import fault. Pins the invariant so the two cannot drift."""
    from src.core import firm_news_calendar
    from src.live import executor as executor_module

    assert set(executor_module._KNOWN_NEWS_ENFORCED_FIRMS) == set(
        firm_news_calendar.news_enforced_firms()
    )
