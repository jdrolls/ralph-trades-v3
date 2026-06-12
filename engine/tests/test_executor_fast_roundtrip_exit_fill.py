"""Issue #577 — fast NT-side TP/SL exits can land before live_positions INSERT.

Pollution-immune tests: no pandas/numpy, StrategyExecutor private methods only,
and get_db patched at the executor module boundary.
"""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import StrategyExecutor


def _executor():
    return StrategyExecutor.__new__(StrategyExecutor)


def _patched_db(fetchone_return):
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_return
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _gold_strategy(sl_ticks=400, tp_ticks=400):
    return SimpleNamespace(
        id=577,
        broker_account_name="SimRalph-1",
        live_instrument_id="GC.v.0",
        instrument_id="GC.v.0",
        parameters={"sl_ticks": sl_ticks, "tp_ticks": tp_ticks},
        tick_size=0.1,
        point_value=100.0,
        daily_pnl=0.0,
        total_pnl=0.0,
    )


def test_4222_regression_exit_fill_before_opened_at_booked():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    entry_time = datetime(2026, 6, 11, 19, 1, 7, 480203, tzinfo=timezone.utc)
    exit_time = datetime(2026, 6, 11, 19, 1, 8, 419800, tzinfo=timezone.utc)
    entry_row = SimpleNamespace(price=4134.3, nt_time=entry_time)

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )

    assert anchor == entry_time
    assert anchor < opened_at.replace(tzinfo=timezone.utc)
    assert anchor <= exit_time

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row), \
         patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4167.3) as lookup, \
         patch.object(ex, "_record_rejection_event"):
        price, source = ex._resolve_exit_fill_price(
            strat, 4134.3, 1, opened_at=opened_at, entry_price=4134.3,
        )

    assert (price, source) == (4167.3, "broker")
    assert lookup.call_args.kwargs["not_before"] == entry_time
    assert lookup.call_args.kwargs["not_before"] <= exit_time


def test_close_position_4222_end_to_end_books_real_fill():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    entry_time = datetime(2026, 6, 11, 19, 1, 7, 480203, tzinfo=timezone.utc)
    entry_row = SimpleNamespace(price=4134.3, nt_time=entry_time)
    pos = SimpleNamespace(
        id=4222, quantity=1, avg_entry_price=4134.3, opened_at=opened_at,
    )

    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 1
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False

    def exit_lookup(_account, _base_symbol, _qty, not_before=None):
        assert not_before == entry_time
        return 4167.3

    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row), \
         patch.object(ex, "_lookup_broker_exit_fill_price", side_effect=exit_lookup), \
         patch.object(ex, "_record_rejection_event"), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4167.3)

    update_calls = [c for c in db.execute.call_args_list if "rpnl" in (c.args[1] if len(c.args) > 1 else {})]
    assert update_calls, "expected an UPDATE live_positions call with rpnl params"
    params = update_calls[-1].args[1]
    assert params["rpnl"] == 3300.0
    assert params["eprice"] == 4167.3
    assert strat.total_pnl == 3300.0
    assert strat.daily_pnl == 3300.0


def test_anchor_tz_naive_opened_at_real_shape():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    entry_time = datetime(2026, 6, 11, 19, 1, 7, 480203, tzinfo=timezone.utc)
    entry_row = SimpleNamespace(price=4134.3, nt_time=entry_time)

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )
    assert anchor == entry_time
    assert anchor.tzinfo is not None

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row), \
         patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4167.3) as lookup, \
         patch.object(ex, "_record_rejection_event"):
        price, source = ex._resolve_exit_fill_price(
            strat, 4134.3, 1, opened_at=opened_at, entry_price=4134.3,
        )

    assert (price, source) == (4167.3, "broker")
    assert lookup.call_args.kwargs["not_before"].tzinfo is not None


def test_anchor_price_gate_rejects_prior_trip_entry():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    opened_at_utc = opened_at.replace(tzinfo=timezone.utc)
    prior_row = SimpleNamespace(
        price=4120.0,
        nt_time=opened_at_utc - timedelta(seconds=3),
    )

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=prior_row):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )

    assert anchor == opened_at_utc - timedelta(seconds=5.0)
    assert anchor != prior_row.nt_time


def test_anchor_no_entry_fill_falls_back_to_grace_floor():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    opened_at_utc = opened_at.replace(tzinfo=timezone.utc)

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=None):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )

    assert anchor == opened_at_utc - timedelta(seconds=5.0)


def test_anchor_failsafe_returns_opened_at_on_error():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)

    with patch.object(ex, "_lookup_broker_entry_fill_time", side_effect=RuntimeError("db down")):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )

    assert anchor is opened_at


def test_exit_equals_entry_from_passed_source_warns(caplog):
    ex = _executor()
    strat = _gold_strategy()
    pos = SimpleNamespace(
        id=4222,
        quantity=1,
        avg_entry_price=4134.3,
        opened_at=datetime(2026, 6, 11, 19, 1, 8, 489160),
    )
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 1
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False

    caplog.set_level(logging.WARNING)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4134.3, "passed")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4134.3)

    assert "exit_equals_entry_suspect" in caplog.text

    caplog.clear()
    strat.daily_pnl = 0.0
    strat.total_pnl = 0.0
    db.execute.reset_mock()
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4167.3, "broker")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4167.3)

    assert "exit_equals_entry_suspect" not in caplog.text


def test_prior_roundtrip_exit_still_excluded_high2():
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    opened_at_utc = opened_at.replace(tzinfo=timezone.utc)
    grace_floor = opened_at_utc - timedelta(seconds=5.0)
    accepted_row = SimpleNamespace(
        price=4134.3,
        nt_time=opened_at_utc - timedelta(seconds=2),
    )
    rejected_row = SimpleNamespace(
        price=4120.0,
        nt_time=opened_at_utc - timedelta(seconds=2),
    )

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=accepted_row):
        accepted_anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )
    assert accepted_anchor == accepted_row.nt_time
    assert accepted_anchor >= opened_at_utc - timedelta(seconds=120)
    assert accepted_anchor >= grace_floor

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=None):
        missing_anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )
    assert missing_anchor == grace_floor

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=rejected_row):
        rejected_anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )
    assert rejected_anchor == grace_floor


def test_entry_fill_time_lookup_guards():
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)

    with patch("src.live.executor.get_db") as get_db:
        assert ex._lookup_broker_entry_fill_time("", "GC", 1, opened_at) is None
        get_db.assert_not_called()

    with patch("src.live.executor.get_db") as get_db:
        assert ex._lookup_broker_entry_fill_time("SimRalph-1", "GC", 0, opened_at) is None
        get_db.assert_not_called()

    with patch("src.live.executor.get_db") as get_db:
        assert ex._lookup_broker_entry_fill_time("SimRalph-1", "GC", 1, None) is None
        get_db.assert_not_called()
