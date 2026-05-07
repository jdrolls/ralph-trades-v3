"""Tests for the V4.1.34 startup follower-account validation gate (issue #195).

Cross-references every loaded LiveStrategy.follower_accounts entry against the
real CrossTrade /accounts list. Catches mismatches like
`prop_farm_accounts.account_name='APEX-257369-54'` vs the real
`APEX2573690000054` at executor load — before they generate hours of
false-positive follower_divergence alerts.

Logic-only: uses StrategyExecutor.__new__ to bypass broker constructors, mirrors
test_live_executor_news_gate.py. Skipped when running off the production VPS
because src.live.executor pulls in ib_async.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# ib_async is a hard requirement of src.live.executor; skip the file
# entirely when running off a workstation without it.
pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


def _strat(
    strat_id: int,
    follower_accounts: tuple[str, ...],
    winner_name: str = "Test Strat",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=strat_id,
        winner_name=winner_name,
        follower_accounts=list(follower_accounts),
    )


def _make_executor(
    *,
    broker: str = "crosstrade",
    strategies: list[SimpleNamespace] | None = None,
    ct_accounts: list[dict] | Exception | None = None,
) -> StrategyExecutor:
    """Build a StrategyExecutor with just enough state for the validator."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = broker
    ex.strategies = strategies or []
    ex.ct_trader = SimpleNamespace()
    if isinstance(ct_accounts, Exception):
        ex.ct_trader.get_accounts = AsyncMock(side_effect=ct_accounts)
    else:
        ex.ct_trader.get_accounts = AsyncMock(return_value=ct_accounts or [])
    # Stub the Telegram helper so the validator is logic-only in tests.
    ex._notify_follower_account_mismatch = AsyncMock(return_value=None)
    return ex


@pytest.mark.asyncio
async def test_skips_when_broker_is_not_crosstrade() -> None:
    """Tradovate path doesn't have copy-trade followers — skip silently."""
    ex = _make_executor(
        broker="tradovate",
        strategies=[_strat(1, ("APEX2573690000054",))],
    )
    await ex._validate_follower_accounts_against_broker()
    ex.ct_trader.get_accounts.assert_not_called()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_skips_when_no_strategy_has_followers() -> None:
    """Sim-only run — no follower_accounts to check, no broker call needed."""
    ex = _make_executor(
        strategies=[_strat(1, ()), _strat(2, ())],
        ct_accounts=[{"id": 1, "name": "Sim101"}],
    )
    await ex._validate_follower_accounts_against_broker()
    ex.ct_trader.get_accounts.assert_not_called()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_skips_when_get_accounts_raises() -> None:
    """Transient CT API failure must NOT crash startup or alert."""
    ex = _make_executor(
        strategies=[_strat(1, ("APEX2573690000054",))],
        ct_accounts=RuntimeError("ct down"),
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_skips_when_get_accounts_returns_empty() -> None:
    """Empty CT response (e.g. swallowed exception in client) must not alert."""
    ex = _make_executor(
        strategies=[_strat(1, ("APEX2573690000054",))],
        ct_accounts=[],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_passes_when_all_followers_present() -> None:
    """All-OK case logs info and does NOT alert."""
    ex = _make_executor(
        strategies=[
            _strat(1, ("APEX2573690000054",)),
            _strat(2, ("BX-M103090052061",)),
        ],
        ct_accounts=[
            {"id": 1, "name": "APEX2573690000054"},
            {"id": 2, "name": "BX-M103090052061"},
            {"id": 3, "name": "Sim101"},
        ],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_alerts_when_follower_missing_from_ct() -> None:
    """The exact issue #195 shape: DB has 'APEX-257369-54', CT has 'APEX2573690000054'."""
    ex = _make_executor(
        strategies=[
            _strat(56, ("APEX-257369-54",), winner_name="Azure Ranger M2K"),
        ],
        ct_accounts=[
            {"id": 1, "name": "APEX2573690000054"},
            {"id": 2, "name": "Sim101"},
        ],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_called_once()
    args = ex._notify_follower_account_mismatch.call_args.args
    missing, affected = args
    assert missing == ["APEX-257369-54"]
    assert len(affected) == 1
    strat_id, name, bad = affected[0]
    assert strat_id == 56
    assert name == "Azure Ranger M2K"
    assert bad == ["APEX-257369-54"]


@pytest.mark.asyncio
async def test_alerts_consolidate_across_strategies() -> None:
    """One alert, every affected strategy listed — not one per follower."""
    ex = _make_executor(
        strategies=[
            _strat(56, ("APEX-257369-54",), winner_name="Azure Ranger M2K"),
            _strat(92, ("BX103090-02 (→ BX-M103090052061)",), winner_name="Crimson Defender"),
            _strat(73, ("MFFUEVFLX582687001",), winner_name="Golden Eagle"),
        ],
        ct_accounts=[
            {"id": 1, "name": "MFFUEVFLX582687001"},
        ],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_called_once()
    missing, affected = ex._notify_follower_account_mismatch.call_args.args
    assert missing == sorted(
        ["APEX-257369-54", "BX103090-02 (→ BX-M103090052061)"]
    )
    affected_ids = sorted(a[0] for a in affected)
    assert affected_ids == [56, 92]


@pytest.mark.asyncio
async def test_partial_match_in_strategy_followers() -> None:
    """Strategy with one valid + one invalid follower reports only the bad one."""
    ex = _make_executor(
        strategies=[
            _strat(56, ("APEX2573690000054", "APEX-257369-54")),
        ],
        ct_accounts=[{"id": 1, "name": "APEX2573690000054"}],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_called_once()
    missing, affected = ex._notify_follower_account_mismatch.call_args.args
    assert missing == ["APEX-257369-54"]
    assert affected[0][2] == ["APEX-257369-54"]


@pytest.mark.asyncio
async def test_does_not_raise_on_mismatch() -> None:
    """Warn-loud, not fail-fast: validator must return cleanly even when alerting."""
    ex = _make_executor(
        strategies=[_strat(1, ("missing-account",))],
        ct_accounts=[{"id": 1, "name": "Sim101"}],
    )
    # Should not raise
    result = await ex._validate_follower_accounts_against_broker()
    assert result is None


@pytest.mark.asyncio
async def test_ignores_accounts_with_no_name_field() -> None:
    """Defensively handle CT entries that lack 'name' (shouldn't happen but)."""
    ex = _make_executor(
        strategies=[_strat(1, ("APEX2573690000054",))],
        ct_accounts=[
            {"id": 0},  # no name
            {"id": 1, "name": "APEX2573690000054"},
        ],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_not_called()


@pytest.mark.asyncio
async def test_empty_string_followers_are_ignored() -> None:
    """Empty-string follower entries (defensive shape) must not trigger alerts."""
    ex = _make_executor(
        strategies=[_strat(1, ("", "APEX2573690000054"))],
        ct_accounts=[{"id": 1, "name": "APEX2573690000054"}],
    )
    await ex._validate_follower_accounts_against_broker()
    ex._notify_follower_account_mismatch.assert_not_called()
