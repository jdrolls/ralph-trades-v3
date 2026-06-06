"""Tests for reload-time follower account refresh (issue #445)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = broker
    ex.strategies = strategies or []
    ex._validate_follower_accounts_against_broker = AsyncMock(return_value=None)
    return ex


@pytest.mark.asyncio
async def test_unchanged_followers_rereads_db_without_revalidation() -> None:
    ex = _make_executor(
        strategies=[
            _strat(1, ("APEX2573690000054", "BX-M103090052061")),
        ],
    )
    called_ids: list[list[int]] = []

    def fake_read(ids: list[int]) -> dict[int, list[str]]:
        called_ids.append(ids)
        return {1: ["BX-M103090052061", "APEX2573690000054"]}

    ex._read_follower_accounts_from_db = fake_read

    await ex._maybe_refresh_follower_accounts()

    assert called_ids == [[1]]
    assert ex.strategies[0].follower_accounts == [
        "APEX2573690000054",
        "BX-M103090052061",
    ]
    ex._validate_follower_accounts_against_broker.assert_not_called()


@pytest.mark.asyncio
async def test_changed_follower_set_updates_in_place_and_revalidates_once() -> None:
    ex = _make_executor(
        strategies=[
            _strat(1, ("APEX2573690000054",)),
            _strat(2, ("MFFUEVFLX582687001",)),
        ],
    )

    def fake_read(ids: list[int]) -> dict[int, list[str]]:
        assert ids == [1, 2]
        return {
            1: ["APEX2573690000054", "BX-M103090052061"],
            2: ["MFFUEVFLX582687001"],
        }

    ex._read_follower_accounts_from_db = fake_read

    await ex._maybe_refresh_follower_accounts()

    assert ex.strategies[0].follower_accounts == [
        "APEX2573690000054",
        "BX-M103090052061",
    ]
    assert ex.strategies[1].follower_accounts == ["MFFUEVFLX582687001"]
    ex._validate_follower_accounts_against_broker.assert_called_once()


@pytest.mark.asyncio
async def test_bad_name_corrected_updates_and_revalidates() -> None:
    ex = _make_executor(
        strategies=[
            _strat(56, ("APEX-257369-54",), winner_name="Azure Ranger M2K"),
        ],
    )

    def fake_read(ids: list[int]) -> dict[int, list[str]]:
        assert ids == [56]
        return {56: ["APEX2573690000054"]}

    ex._read_follower_accounts_from_db = fake_read

    await ex._maybe_refresh_follower_accounts()

    assert ex.strategies[0].follower_accounts == ["APEX2573690000054"]
    ex._validate_follower_accounts_against_broker.assert_called_once()


@pytest.mark.asyncio
async def test_db_read_error_does_not_crash_reload_refresh() -> None:
    ex = _make_executor(strategies=[_strat(1, ("APEX2573690000054",))])

    def fake_read(ids: list[int]) -> dict[int, list[str]]:
        raise RuntimeError(f"db unavailable for {ids}")

    ex._read_follower_accounts_from_db = fake_read

    result = await ex._maybe_refresh_follower_accounts()

    assert result is None
    assert ex.strategies[0].follower_accounts == ["APEX2573690000054"]
    ex._validate_follower_accounts_against_broker.assert_not_called()


@pytest.mark.asyncio
async def test_non_crosstrade_broker_skips_db_read_and_revalidation() -> None:
    ex = _make_executor(
        broker="tradovate",
        strategies=[_strat(1, ("APEX2573690000054",))],
    )

    def fake_read(ids: list[int]) -> dict[int, list[str]]:
        raise AssertionError(f"unexpected DB read for {ids}")

    ex._read_follower_accounts_from_db = fake_read

    await ex._maybe_refresh_follower_accounts()

    assert ex.strategies[0].follower_accounts == ["APEX2573690000054"]
    ex._validate_follower_accounts_against_broker.assert_not_called()


@pytest.mark.asyncio
async def test_revalidation_timeout_is_caught_not_propagated() -> None:
    """Heartbeat safety — a hung CrossTrade /accounts call (the revalidation
    awaits HTTP I/O) must NOT propagate out of the per-tick refresh path, or it
    would stall the main loop until the watchdog SIGTERMs the executor. The
    in-place follower update still lands; the revalidation is simply deferred."""
    ex = _make_executor(strategies=[_strat(1, ("APEX-257369-54",))])

    ex._read_follower_accounts_from_db = lambda ids: {1: ["APEX2573690000054"]}

    async def hang() -> None:
        # Stand in for asyncio.wait_for firing on a hung CT socket.
        raise asyncio.TimeoutError()

    ex._validate_follower_accounts_against_broker = hang

    # Must complete without raising.
    await ex._maybe_refresh_follower_accounts()

    # The in-place correction (which precedes the revalidation) still applied.
    assert ex.strategies[0].follower_accounts == ["APEX2573690000054"]
