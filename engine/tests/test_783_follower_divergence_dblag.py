"""Tests for issue #783: follower-divergence & position-mismatch false positives
from DB-close lag after fast exit fills.

Two fixes:
  1. `_check_follower_divergence` compares the sim master's LIVE BROKER net
     (from the same unfiltered CT /positions fetch) against each follower's live
     broker net — NOT the lagging DB `current_position`. A stale DB row after a
     fast exit no longer manufactures a divergence; the genuine CRITICAL (sim
     flat at broker, follower still open) is preserved.
  2. `_reconcile_positions` PAGE-suppresses the position_mismatch Telegram for
     the benign `db_pos!=0 && nt_pos==0` case when a recent broker fill (via
     `_had_recent_broker_fill` over nt_executions) explains it. The audit row is
     still written; the orphan direction (db==0, nt!=0) and a no-recent-fill
     broker-flat/DB-open state still page.

Logic-only: StrategyExecutor.__new__ bypasses broker constructors (mirrors
test_follower_account_validation.py). Skipped without ib_async.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _pos(account: str, instrument: str, net: int) -> SimpleNamespace:
    """A CT /positions row-like (only the attrs the code reads)."""
    return SimpleNamespace(account_name=account, instrument=instrument, net_pos=net, avg_price=0.0)


def _strategy(
    *,
    sid: int = 340,
    sim_master: str = "SimCT-Apex-1",
    followers: tuple[str, ...] = ("BX103090-06",),
    db_pos: int = 0,
    instrument: str = "YM.v.0",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=sid,
        broker_account_name=sim_master,
        follower_accounts=list(followers),
        current_position=db_pos,
        live_instrument_id=instrument,
        instrument_id=instrument,
    )


def _executor_for_followers(get_positions_side) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.ct_trader = SimpleNamespace()
    if isinstance(get_positions_side, list):
        ex.ct_trader.get_positions = AsyncMock(side_effect=get_positions_side)
    else:
        ex.ct_trader.get_positions = AsyncMock(return_value=get_positions_side)
    return ex


# --------------------------------------------------------------------------
# Fix 1: _check_follower_divergence is broker-to-broker (DB lag irrelevant)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_divergence_when_brokers_agree_despite_db_lag():
    """The core false positive: broker flat on BOTH sim + follower, but DB
    current_position still shows +1 (post-exit lag). No divergence — DB ignored."""
    ex = _executor_for_followers([])  # both flat → no position rows at all
    strat = _strategy(db_pos=1)  # stale lagging DB value
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [], f"DB-lag false positive not suppressed: {result}"


@pytest.mark.asyncio
async def test_critical_divergence_sim_flat_follower_open_preserved():
    """The genuine CRITICAL: sim master flat at broker, follower still open."""
    positions = [_pos("BX103090-06", "YM SEP25", 1)]  # sim master absent == flat
    ex = _executor_for_followers([positions, positions])  # both reads agree → confirmed
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [("BX103090-06", 0, 1)], result


@pytest.mark.asyncio
async def test_divergence_follower_failed_to_replicate_sim_open():
    """Sim master open at broker, follower flat — copy-trade didn't replicate."""
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 1)]  # follower absent == flat
    ex = _executor_for_followers([positions, positions])
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [("BX103090-06", 1, 0)], result


@pytest.mark.asyncio
async def test_no_divergence_when_both_open_and_agree():
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 1), _pos("BX103090-06", "YM SEP25", 1)]
    ex = _executor_for_followers([positions, positions])
    strat = _strategy(db_pos=0)  # DB disagrees, but brokers agree → no divergence
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [], result


@pytest.mark.asyncio
async def test_anti_flap_clears_when_second_read_agrees():
    """First read diverges (replication in flight), second read agrees → no alert."""
    first = [_pos("BX103090-06", "YM SEP25", 1)]  # follower open, sim flat
    second: list = []  # follower closed too → both flat
    ex = _executor_for_followers([first, second])
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [], result


@pytest.mark.asyncio
async def test_ct_read_failure_returns_empty():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.ct_trader = SimpleNamespace(get_positions=AsyncMock(side_effect=RuntimeError("CT down")))
    strat = _strategy(db_pos=1)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == []


# --------------------------------------------------------------------------
# Fix 2a: _had_recent_broker_fill discriminant
# --------------------------------------------------------------------------


def _executor_for_db(fetchone_result):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_result
    ctx = MagicMock()
    ctx.__enter__.return_value = db
    ctx.__exit__.return_value = False
    return ex, ctx


def test_had_recent_broker_fill_true_when_row_present():
    ex, ctx = _executor_for_db((1,))
    with patch("src.live.executor.get_db", return_value=ctx):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM") is True


def test_had_recent_broker_fill_false_when_no_row():
    ex, ctx = _executor_for_db(None)
    with patch("src.live.executor.get_db", return_value=ctx):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM") is False


def test_had_recent_broker_fill_empty_account_false():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    assert ex._had_recent_broker_fill("", "YM") is False


def test_had_recent_broker_fill_fails_open_on_error():
    """Any DB error → False → reconcile still PAGES (never silently swallow)."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    with patch("src.live.executor.get_db", side_effect=RuntimeError("pg down")):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM") is False


# --------------------------------------------------------------------------
# Fix 2b: _notify_reconcile_mismatch(suppress_telegram=True) keeps audit, drops page
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_suppress_records_audit_no_telegram():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._record_rejection_event = MagicMock()
    strat = _strategy(db_pos=1)
    # suppress branch must run BEFORE any settings/httpx access — if it touched
    # get_settings this would raise (not patched), proving no Telegram path.
    await ex._notify_reconcile_mismatch(strat, "YM.v.0", db_pos=1, nt_pos=0, suppress_telegram=True)
    ex._record_rejection_event.assert_called_once()
    kwargs = ex._record_rejection_event.call_args.kwargs
    assert kwargs["event_type"] == "position_mismatch"
    assert kwargs["action_taken"] == "alert_suppressed_db_lag"


# --------------------------------------------------------------------------
# Fix 2c: _reconcile_positions wires the suppression decision correctly
# --------------------------------------------------------------------------


def _reconcile_executor(positions, *, recent_fill: bool, strat) -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = [strat]
    ex.ct_trader = SimpleNamespace(
        get_positions=AsyncMock(return_value=positions),
        flatten_position=AsyncMock(return_value=None),
    )
    ex._last_mismatch_alert_sent = {}
    ex._notify_reconcile_mismatch = AsyncMock(return_value=None)
    ex._had_recent_broker_fill = MagicMock(return_value=recent_fill)
    ex._close_position = MagicMock(return_value=None)
    ex._save_strategy_state = MagicMock(return_value=None)
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=SimpleNamespace(empty=True)))
    return ex


@pytest.mark.asyncio
async def test_reconcile_benign_db_lag_suppresses_page():
    """db_pos=+1, broker flat, recent fill → _notify called with suppress_telegram=True."""
    strat = _strategy(db_pos=1, followers=())  # no followers → skip follower sweep
    ex = _reconcile_executor([], recent_fill=True, strat=strat)  # broker flat
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        await ex._reconcile_positions()
    ex._notify_reconcile_mismatch.assert_called_once()
    assert ex._notify_reconcile_mismatch.call_args.kwargs.get("suppress_telegram") is True
    # dedup timer NOT bumped on a suppressed page
    assert ex._last_mismatch_alert_sent == {}


@pytest.mark.asyncio
async def test_reconcile_broker_flat_no_recent_fill_pages():
    """db_pos=+1, broker flat, NO recent fill → genuine unexpected close → PAGE."""
    strat = _strategy(db_pos=1, followers=())
    ex = _reconcile_executor([], recent_fill=False, strat=strat)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        await ex._reconcile_positions()
    ex._notify_reconcile_mismatch.assert_called_once()
    assert ex._notify_reconcile_mismatch.call_args.kwargs.get("suppress_telegram") in (None, False)
    assert strat.id in ex._last_mismatch_alert_sent  # dedup bumped on a real page


@pytest.mark.asyncio
async def test_reconcile_orphan_always_pages():
    """db_pos=0, broker holds +1 (orphan, the dangerous direction) → always PAGE,
    never suppressed even if a recent fill exists."""
    strat = _strategy(db_pos=0, followers=())
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 1)]
    ex = _reconcile_executor(positions, recent_fill=True, strat=strat)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        await ex._reconcile_positions()
    ex._notify_reconcile_mismatch.assert_called_once()
    assert ex._notify_reconcile_mismatch.call_args.kwargs.get("suppress_telegram") in (None, False)
    ex.ct_trader.flatten_position.assert_awaited_once()  # orphan gets flattened
