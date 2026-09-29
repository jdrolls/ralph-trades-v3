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

import asyncio
from datetime import datetime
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


class StrictReconcileBroker:
    """Full-snapshot fake whose flat state follows a modeled fill, never just an ACK."""

    def __init__(self, positions: list[SimpleNamespace]) -> None:
        self.positions = list(positions)
        self.flatten_position = AsyncMock(side_effect=self._send_closeposition)
        self.get_positions = AsyncMock(side_effect=self._get_positions)

    async def _get_positions(
        self, account_name: str | None = None, raise_on_degraded: bool = False,
    ) -> list[SimpleNamespace]:
        assert raise_on_degraded, "reconciliation reads must remain strict"
        if account_name is None:
            return list(self.positions)
        return [position for position in self.positions if position.account_name == account_name]

    async def _send_closeposition(self, account: str, instrument: str) -> bool:
        base_symbol = instrument.replace(".v.0", "")
        matching = [
            position for position in self.positions
            if position.account_name == account and position.instrument.startswith(base_symbol)
        ]
        if len(matching) != 1:
            raise AssertionError(
                f"closeposition must target exactly one open account/instrument position; got {matching!r}"
            )
        # The webhook ACK below is not evidence of flatness. Model the fill, then
        # let _flatten_with_verify prove that account's strict snapshot is empty.
        self.positions.remove(matching[0])
        return True

    def is_flat(self, account: str, instrument: str) -> bool:
        base_symbol = instrument.replace(".v.0", "")
        return not any(
            position.account_name == account and position.instrument.startswith(base_symbol)
            for position in self.positions
        )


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


@pytest.mark.asyncio
async def test_uses_raise_on_degraded():
    """#786 HIGH-1: the CT read MUST pass raise_on_degraded=True so a degraded
    body is not normalized to [] and mis-seen as confirmed all-flat."""
    ex = _executor_for_followers([])
    strat = _strategy(db_pos=1)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        await ex._check_follower_divergence(strat)
    assert ex.ct_trader.get_positions.call_args.kwargs.get("raise_on_degraded") is True


@pytest.mark.asyncio
async def test_second_read_failure_returns_empty():
    """First read diverges; the reconfirm read fails (degraded/raise) → conservative []
    (Engineer LOW gap — second_read None branch)."""
    first = [_pos("BX103090-06", "YM SEP25", 1)]
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.ct_trader = SimpleNamespace(
        get_positions=AsyncMock(side_effect=[first, RuntimeError("CT degraded on recheck")])
    )
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == []


@pytest.mark.asyncio
async def test_multiple_follower_rows_accumulate():
    """+= accumulation: two YM rows for the same follower net to +2 (Engineer LOW)."""
    positions = [_pos("BX103090-06", "YM SEP25", 1), _pos("BX103090-06", "YM DEC25", 1)]
    ex = _executor_for_followers([positions, positions])
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [("BX103090-06", 0, 2)], result


@pytest.mark.asyncio
async def test_sim_master_not_double_counted_as_follower():
    """elif guard: the sim master's own rows accumulate into sim_net only, never
    into a follower bucket (Engineer LOW). sim=+2, follower flat → divergence."""
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 1), _pos("SimCT-Apex-1", "YM DEC25", 1)]
    ex = _executor_for_followers([positions, positions])
    strat = _strategy(db_pos=0)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        result = await ex._check_follower_divergence(strat)
    assert result == [("BX103090-06", 2, 0)], result


# --------------------------------------------------------------------------
# Fix 2a: _had_recent_broker_fill discriminant
# --------------------------------------------------------------------------


def _executor_for_db(fetchone_result):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._exit_attribution_collisions = set()
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_result
    ctx = MagicMock()
    ctx.__enter__.return_value = db
    ctx.__exit__.return_value = False
    return ex, ctx, db


def test_had_recent_broker_fill_true_when_row_present():
    ex, ctx, _db = _executor_for_db((1,))
    with patch("src.live.executor.get_db", return_value=ctx):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM", db_pos=1) is True


def test_had_recent_broker_fill_false_when_no_row():
    ex, ctx, _db = _executor_for_db(None)
    with patch("src.live.executor.get_db", return_value=ctx):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM", db_pos=1) is False


def test_had_recent_broker_fill_empty_account_false():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._exit_attribution_collisions = set()
    assert ex._had_recent_broker_fill("", "YM", db_pos=1) is False


def test_had_recent_broker_fill_fails_open_on_error():
    """Any DB error → False → reconcile still PAGES (never silently swallow)."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._exit_attribution_collisions = set()
    with patch("src.live.executor.get_db", side_effect=RuntimeError("pg down")):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM", db_pos=1) is False


def test_had_recent_broker_fill_collision_refuses_to_suppress():
    """#786 HIGH-2: an exit-attribution collision (≥2 seats share account+base)
    makes the recent-fill attribution ambiguous → return False → PAGE."""
    ex, ctx, db = _executor_for_db((1,))  # a row WOULD match...
    ex._exit_attribution_collisions = {("simct-apex-1", "ym")}  # ...but it's a collision
    with patch("src.live.executor.get_db", return_value=ctx):
        assert ex._had_recent_broker_fill("SimCT-Apex-1", "YM.v.0", db_pos=1) is False
    db.execute.assert_not_called()  # short-circuits before the query


def test_had_recent_broker_fill_long_queries_short_closing_side():
    """#786 HIGH-2: a long (db_pos>0) is closed by a Sell → side='Short'."""
    ex, ctx, db = _executor_for_db((1,))
    with patch("src.live.executor.get_db", return_value=ctx):
        ex._had_recent_broker_fill("SimCT-Apex-1", "YM", db_pos=1)
    params = db.execute.call_args.args[1]
    assert params["closing_side"] == "Short"


def test_had_recent_broker_fill_short_queries_long_closing_side():
    ex, ctx, db = _executor_for_db((1,))
    with patch("src.live.executor.get_db", return_value=ctx):
        ex._had_recent_broker_fill("SimCT-Apex-1", "YM", db_pos=-1)
    params = db.execute.call_args.args[1]
    assert params["closing_side"] == "Long"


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
    ex._market_safety_now = MagicMock(return_value=datetime(2026, 9, 28, 12, 20))
    ex._is_cme_market_open = MagicMock(return_value=True)
    ex._lookup_native_exit_fill_for_open_position = MagicMock(return_value=0.0)
    ex._closed_market_exit_lookup_at = {}
    ex._closed_market_flat_alerted_dates = {}
    ex._notify_flatten_deadline_missed = AsyncMock(return_value=None)
    ex._close_position = MagicMock(return_value=None)
    ex._save_strategy_state = MagicMock(return_value=None)
    ex.md_feed = SimpleNamespace(get_bars=MagicMock(return_value=SimpleNamespace(empty=True)))
    return ex


@pytest.mark.asyncio
async def test_reconcile_benign_db_lag_suppresses_page():
    """Recent fill suppression stays auditable; missing native proof still pages once."""
    strat = _strategy(db_pos=1, followers=())  # no followers → skip follower sweep
    ex = _reconcile_executor([], recent_fill=True, strat=strat)  # broker flat
    real_sleep = asyncio.sleep

    async def _yielding_sleep(seconds):
        await real_sleep(0)

    with patch("src.live.executor.asyncio.sleep", _yielding_sleep):
        await ex._reconcile_positions()
    assert ex._notify_reconcile_mismatch.await_count == 2
    calls = ex._notify_reconcile_mismatch.await_args_list
    assert calls[0].kwargs.get("suppress_telegram") is True
    assert calls[1].kwargs.get("suppress_telegram") in (None, False)
    # Only the unsuppressed alert bumps the page dedupe timer.
    assert strat.id in ex._last_mismatch_alert_sent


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
    """db-flat/broker-open pages and quarantines; no unproven account-wide close."""
    strat = _strategy(db_pos=0, followers=())
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 1)]
    ex = _reconcile_executor(positions, recent_fill=True, strat=strat)
    ex._active_canary_lease = MagicMock(return_value=None)
    ex._quarantine_orphan = MagicMock()
    ex._flatten_with_verify = AsyncMock(return_value=True)
    db = MagicMock()
    db.__enter__.return_value = db
    db.__exit__.return_value = None
    db.execute.return_value.fetchall.return_value = []
    with patch("src.live.executor.get_db", return_value=db):
        await ex._reconcile_positions()
    ex._notify_reconcile_mismatch.assert_called_once()
    assert ex._notify_reconcile_mismatch.call_args.kwargs.get("suppress_telegram") in (None, False)
    ex._quarantine_orphan.assert_called_once_with(
        strat, "YM.v.0", suppress_recovery=True,
    )
    ex._flatten_with_verify.assert_not_awaited()
    ex.ct_trader.get_positions.assert_awaited_once_with(
        account_name=None, raise_on_degraded=True,
    )


@pytest.mark.asyncio
async def test_reconcile_two_position_disagreement_pages():
    """#786/Engineer boundary: db=+1, nt=+2 (both open, disagree) is NOT a benign
    db-lag (nt!=0) — it always pages and never even consults the recent-fill
    discriminant (short-circuit on nt_pos==0)."""
    strat = _strategy(db_pos=1, followers=())
    positions = [_pos("SimCT-Apex-1", "YM SEP25", 2)]  # broker +2 vs DB +1
    ex = _reconcile_executor(positions, recent_fill=True, strat=strat)
    with patch("src.live.executor.asyncio.sleep", AsyncMock()):
        await ex._reconcile_positions()
    ex._notify_reconcile_mismatch.assert_called_once()
    assert ex._notify_reconcile_mismatch.call_args.kwargs.get("suppress_telegram") in (None, False)
    ex._had_recent_broker_fill.assert_not_called()  # short-circuited (nt_pos != 0)
