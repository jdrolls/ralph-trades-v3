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


def _patched_db_rows(fetchall_return):
    """get_db() replacement whose db.execute().fetchall() returns the given list."""
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = fetchall_return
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

    # Pass the FABRICATED exit==entry bar price (the actual 4222 incident shape),
    # NOT the broker fill — under a revert the close books 4134.3 / rpnl 0.0 and
    # this test fails (pr-test Gap 1: passed-price must not alias the broker fill).
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row), \
         patch.object(ex, "_lookup_broker_exit_fill_price", side_effect=exit_lookup), \
         patch.object(ex, "_record_rejection_event"), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4134.3)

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

    # Error fallback = the pre-#577 opened_at anchor, normalized to aware UTC
    # (SFH LOW-1: a naive fallback was safe only by consumer courtesy).
    assert anchor == opened_at.replace(tzinfo=timezone.utc)
    assert anchor.tzinfo is not None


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


def test_anchor_clamped_to_grace_floor_never_widens():
    """#577 Forge re-review HIGH-1 residual: a price-gate-passing entry row OLDER
    than the grace floor (same-price prior-trip entry inside the lookback) must
    NOT widen the window — the anchor clamps to the grace floor. The entry-fill
    anchor only ever narrows."""
    ex = _executor()
    strat = _gold_strategy()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160)
    opened_at_utc = opened_at.replace(tzinfo=timezone.utc)
    grace_floor = opened_at_utc - timedelta(seconds=5.0)
    # Same price as avg_entry (passes the gate) but 12s old — beyond the grace.
    old_same_price_row = SimpleNamespace(
        price=4134.3,
        nt_time=opened_at_utc - timedelta(seconds=12),
    )

    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=old_same_price_row):
        anchor = ex._compute_exit_fill_anchor(
            strat, strat.broker_account_name, "GC", 1,
            opened_at=opened_at, entry_price=4134.3,
        )

    assert anchor == grace_floor          # clamped, NOT the 12s-old fill time
    assert anchor > old_same_price_row.nt_time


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


def test_entry_fill_time_lookup_body_long_side_and_window():
    """pr-test Gap 2: execute the lookup BODY — SQL params (side mapping, 15s/+5s
    window bounds), DESC pick, and the returned row passthrough."""
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)
    fill_time = datetime(2026, 6, 11, 19, 1, 7, 480203, tzinfo=timezone.utc)
    row = SimpleNamespace(price=4134.3, nt_time=fill_time)
    cm, db = _patched_db_rows([row])

    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_entry_fill_time("SimRalph-5", "GC", 1, opened_at)

    assert out is row  # aware nt_time passes through unwrapped
    params = db.execute.call_args.args[1]
    assert params["side"] == "Long"          # qty=+1 entry side
    assert params["account"] == "SimRalph-5"
    assert params["instr_like"] == "GC%"
    assert params["start_t"] == opened_at - timedelta(seconds=15.0)
    assert params["end_t"] == opened_at + timedelta(seconds=5)


def test_entry_fill_time_lookup_short_side_mapping():
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)
    cm, db = _patched_db_rows([])

    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_entry_fill_time("SimRalph-5", "GC", -1, opened_at)

    assert out is None  # no rows -> None
    assert db.execute.call_args.args[1]["side"] == "Short"  # qty=-1 entry side


def test_entry_fill_time_lookup_normalizes_naive_nt_time():
    """A naive nt_time row (driver/schema drift shape) is normalized to aware UTC
    before being returned — the #473 swallowed-TypeError class."""
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)
    naive_fill = datetime(2026, 6, 11, 19, 1, 7, 480203)  # NO tzinfo
    cm, _db = _patched_db_rows([SimpleNamespace(price=4134.3, nt_time=naive_fill)])

    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_entry_fill_time("SimRalph-5", "GC", 1, opened_at)

    assert out is not None
    assert out.nt_time.tzinfo is not None
    assert out.nt_time == naive_fill.replace(tzinfo=timezone.utc)
    assert out.price == 4134.3


def test_entry_fill_time_lookup_ambiguous_candidates_returns_none():
    """#577 review (Forge HIGH-1/MED): two entry-side fills in the window (fast
    same-side re-entry, or a multi-row partial entry) -> ambiguous -> None, so the
    anchor falls back to the safe grace floor instead of guessing between fills."""
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)
    r1 = SimpleNamespace(price=4134.3, nt_time=opened_at - timedelta(seconds=1))
    r2 = SimpleNamespace(price=4134.3, nt_time=opened_at - timedelta(seconds=9))
    cm, _db = _patched_db_rows([r1, r2])

    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_entry_fill_time("SimRalph-5", "GC", 1, opened_at)

    assert out is None


def test_entry_fill_time_lookup_error_warns_not_debug(caplog):
    """#577 review (SFH HIGH-1): the lookup's broad-except swallow must surface at
    WARNING — the live executor runs at INFO, so a debug-only swallow silently
    degrades every close's anchor fleet-wide."""
    ex = _executor()
    opened_at = datetime(2026, 6, 11, 19, 1, 8, 489160, tzinfo=timezone.utc)

    caplog.set_level(logging.WARNING)
    with patch("src.live.executor.get_db", side_effect=RuntimeError("pool exhausted")):
        out = ex._lookup_broker_entry_fill_time("SimRalph-5", "GC", 1, opened_at)

    assert out is None
    assert "broker_entry_fill_time_lookup_error" in caplog.text


def test_exit_equals_entry_broker_source_does_not_warn(caplog):
    """pr-test Gap 3: a broker-sourced genuine flat scratch (exit fill == entry
    fill — legal) must NOT fire the suspect alarm; the gate is exit_source ==
    'passed', not the price delta alone."""
    ex = _executor()
    strat = _gold_strategy()
    pos = SimpleNamespace(
        id=4222, quantity=1, avg_entry_price=4134.3,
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
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4134.3, "broker")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4134.3)

    assert "exit_equals_entry_suspect" not in caplog.text


def test_suspect_check_failure_is_loud(caplog):
    """#577 review (SFH HIGH-2): if the suspect-check itself raises, the failure
    must be logged at WARNING — a dark alarm regresses to the pre-#577 state."""
    ex = _executor()

    # tick_size raises ONLY on its first access, which is the diagnostic's
    # getattr (resolve is patched out, and nothing earlier in _close_position
    # touches tick_size); later #564 accesses get a normal value.
    class _BoomStrategy:
        id = 577
        broker_account_name = "SimRalph-1"
        live_instrument_id = "GC.v.0"
        instrument_id = "GC.v.0"
        parameters = {"sl_ticks": 400, "tp_ticks": 400}
        point_value = 100.0
        daily_pnl = 0.0
        total_pnl = 0.0
        _tick_calls = 0

        @property
        def tick_size(self):
            type(self)._tick_calls += 1
            if type(self)._tick_calls == 1:
                raise RuntimeError("tick_size exploded")
            return 0.1

    boom = _BoomStrategy()
    pos = SimpleNamespace(
        id=4222, quantity=1, avg_entry_price=4134.3,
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
        ex._close_position(boom, 4134.3)  # must not raise

    assert "exit_equals_entry_suspect_check_failed" in caplog.text
