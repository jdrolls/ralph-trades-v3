"""Issue #473 — realized/exit price booked in the real broker frame, not .v.0.

PR #471 (#461) fixed the gold ENTRY booking + the UNREALIZED-P&L mark to share a
single (.v.0) reference frame. The REALIZED exit leg was left mixed: almost every
close path passed the IBKR ``.v.0`` bar-close / bracket mark into ``_close_position``
(only the CT-TP/SL path pre-resolved the real fill), and that ``.v.0`` mark was
booked against the real-frame ``avg_entry_price`` — a ~25pt gold basis = a phantom
realized P&L. Materialized 2026-06-08: seat 243 (GC donchian, short) booked
-$2340 on a real +$470 round-trip after a ``session_close_flattening`` close.

These tests pin the two coordinated fixes (pollution-immune — no real pandas/numpy,
private methods exercised directly):

  * ``_resolve_exit_fill_price`` — exit sibling of #461's ``_resolve_entry_fill_price``:
      - real broker exit fill matched           -> (broker_price, "broker")
      - matched + diverges beyond band (gold)    -> divergence logged + audit row
      - no matched fill (non-gold / no fill yet) -> (passed_price, "passed")  [fail-safe]
      - lookup raises                            -> (passed_price, "passed")  [fail-safe]
  * ``_compute_bracket_exit_price`` — frame-consistent fallback:
      - bracketless gold (tp/sl=0) returns the REAL-frame close, not the .v.0 close
      - NULL entry_v0_mark (non-gold / pre-#461) -> basis 0 -> unchanged behaviour
  * ``_close_position`` end-to-end: a gold round-trip books real-frame realized P&L
      (seat 243's real numbers: entry 4328.2, real exit 4323.3, qty -1 -> +$490,
       NOT the -$2340 the .v.0 mark 4351.60 produced).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import StrategyExecutor


def _executor():
    # Private methods used here rely only on module-level get_db()/log + the passed
    # strategy object; no __init__ state is required.
    return StrategyExecutor.__new__(StrategyExecutor)


def _patched_db(fetchone_return):
    """get_db() replacement for both DB read shapes used in this file.

    ``db.execute().fetchone()`` returns the given value — the SELECT shape used by
    ``_compute_bracket_exit_price`` / ``_close_position`` (position row or ``None``).
    ``db.execute().fetchall()`` returns it as a single-row list — the shape the
    exit-fill lookup uses post-#584 (``_lookup_broker_exit_fill_price`` reads rows
    via ``.fetchall()`` and delegates to ``_assemble_exit_fill_price``, NOT
    ``.fetchone()``). Wiring only ``fetchone`` left ``fetchall`` an auto-MagicMock,
    so the lookup swallowed a TypeError and returned 0.0 instead of the row's
    price — a silent coverage hole on the tz-normalization regression guard (#714).
    A single ``SimpleNamespace(price=p)`` row with a 1-lot leg books that price
    (assembly case 1: no usable quantity + leg_size == 1)."""
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_return
    db.execute.return_value.fetchall.return_value = (
        [fetchone_return] if fetchone_return is not None else []
    )
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _gold_strategy(sl_ticks=63, tp_ticks=0):
    return SimpleNamespace(
        id=243,
        broker_account_name="SimCT-Apex3",
        live_instrument_id="GC.v.0",
        instrument_id="GC.v.0",
        parameters={"sl_ticks": sl_ticks, "tp_ticks": tp_ticks},
        tick_size=0.1,
        point_value=100.0,
        daily_pnl=0.0,
        total_pnl=0.0,
    )


# ---------------------------------------------------------------------------
# _resolve_exit_fill_price
# ---------------------------------------------------------------------------

def test_resolve_prefers_real_broker_exit_fill():
    ex = _executor()
    strat = _gold_strategy()
    # Real cover fill 4323.3 vs passed .v.0 mark 4351.6 — short (qty=-1).
    with patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4323.3), \
         patch.object(ex, "_record_rejection_event") as rec:
        price, source = ex._resolve_exit_fill_price(strat, 4351.6, -1)
    assert (price, source) == (4323.3, "broker")
    # |4323.3 - 4351.6| = 28.3 > band (2*63*0.1 = 12.6) -> divergence audited.
    rec.assert_called_once()
    assert rec.call_args.kwargs["event_type"] == "exit_fill_passed_broker_divergence"
    assert rec.call_args.kwargs["action_taken"] == "booked_broker_exit_price"


def test_resolve_within_band_books_broker_without_divergence_audit():
    ex = _executor()
    strat = _gold_strategy(sl_ticks=63)
    # Broker 4351.0 vs passed 4351.6 -> |delta| 0.6 < band 12.6: still book broker
    # (ground truth), but NO divergence audit row.
    with patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4351.0), \
         patch.object(ex, "_record_rejection_event") as rec:
        price, source = ex._resolve_exit_fill_price(strat, 4351.6, -1)
    assert (price, source) == (4351.0, "broker")
    rec.assert_not_called()


def test_resolve_falls_back_to_passed_when_no_broker_fill():
    ex = _executor()
    strat = _gold_strategy()
    with patch.object(ex, "_lookup_broker_exit_fill_price", return_value=0.0):
        price, source = ex._resolve_exit_fill_price(strat, 4351.6, -1)
    assert (price, source) == (4351.6, "passed")


def test_resolve_fail_safe_on_lookup_error():
    ex = _executor()
    strat = _gold_strategy()
    with patch.object(ex, "_lookup_broker_exit_fill_price", side_effect=RuntimeError("db down")):
        price, source = ex._resolve_exit_fill_price(strat, 4351.6, -1)
    # Must never raise into the close path; keeps the passed price.
    assert (price, source) == (4351.6, "passed")


# ---------------------------------------------------------------------------
# _compute_bracket_exit_price — frame-consistency
# ---------------------------------------------------------------------------

def test_bracketless_gold_returns_real_frame_close_not_v0():
    """Seat 243 is bracketless donchian (tp/sl ticks = 0). The fallback used to
    return the .v.0 bar close (4351.6) directly; now it converts to the real
    frame via the entry basis (entry_v0 4353.2 - entry 4328.2 = 25.0) -> 4326.6."""
    ex = _executor()
    strat = _gold_strategy(sl_ticks=0, tp_ticks=0)
    pos = SimpleNamespace(avg_entry_price=4328.2, quantity=-1, entry_v0_mark=4353.2)
    cm, _db = _patched_db(pos)
    with patch("src.live.executor.get_db", return_value=cm):
        price, source = ex._compute_bracket_exit_price(strat, 4351.6)
    assert source == "ibkr"
    assert abs(price - 4326.6) < 1e-6  # 4351.6 - 25.0 basis, NOT the .v.0 4351.6


def test_bracket_gold_direction_and_sanity_in_real_frame():
    """With brackets, the TP/SL direction + 50-tick sanity gate are evaluated in
    the real frame. Short gold, real-frame close just below entry -> SL side, and
    the computed SL price is returned (sanity passes in-frame)."""
    ex = _executor()
    strat = _gold_strategy(sl_ticks=20, tp_ticks=20)  # 20 ticks * 0.1 = 2.0
    # entry 4328.2 real; entry_v0 4353.2 (basis 25). .v.0 close 4355.2 -> real 4330.2.
    pos = SimpleNamespace(avg_entry_price=4328.2, quantity=-1, entry_v0_mark=4353.2)
    cm, _db = _patched_db(pos)
    with patch("src.live.executor.get_db", return_value=cm):
        price, source = ex._compute_bracket_exit_price(strat, 4355.2)
    # real close 4330.2 > entry 4328.2 -> for a short, NOT likely_tp -> SL side.
    # short SL price = entry + sl_ticks*tick = 4328.2 + 2.0 = 4330.2 (real frame).
    assert source == "computed"
    assert abs(price - 4330.2) < 1e-6


def test_bracket_null_v0_mark_unchanged_behaviour():
    """Non-gold / pre-#461 position: entry_v0_mark NULL -> basis 0 -> the function
    behaves exactly as before (close compared/returned in its own frame)."""
    ex = _executor()
    strat = SimpleNamespace(
        id=10, broker_account_name="SimCT-1", live_instrument_id="ES.v.0",
        instrument_id="ES.v.0", parameters={"sl_ticks": 0, "tp_ticks": 0},
        tick_size=0.25, point_value=50.0,
    )
    pos = SimpleNamespace(avg_entry_price=5000.0, quantity=1, entry_v0_mark=None)
    cm, _db = _patched_db(pos)
    with patch("src.live.executor.get_db", return_value=cm):
        price, source = ex._compute_bracket_exit_price(strat, 5002.5)
    assert source == "ibkr"
    assert abs(price - 5002.5) < 1e-6  # basis 0 -> unchanged


# ---------------------------------------------------------------------------
# _close_position — end-to-end realized P&L in the real frame
# ---------------------------------------------------------------------------

def test_close_position_books_real_frame_realized_pnl_for_gold():
    """The materialized #473 case: short GC entry real 4328.2, real exit 4323.3,
    qty -1, point_value 100 -> realized +$490. The .v.0 mark 4351.6 would have
    booked -$2340. _close_position must resolve the real exit fill and book +490."""
    ex = _executor()
    strat = _gold_strategy()
    pos = SimpleNamespace(id=777, quantity=-1, avg_entry_price=4328.2)

    db = MagicMock()
    # The first execute() in _close_position is the SELECT (fetchone -> pos);
    # the second is the UPDATE (params captured from call_args_list). rowcount=1
    # = the UPDATE closed the row, so P&L folds into the accumulators (#473 HIGH-1).
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 1
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False

    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4323.3, "broker")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 4351.6)  # passed .v.0 phantom mark

    # Find the UPDATE call (the one carrying rpnl/eprice params).
    update_calls = [c for c in db.execute.call_args_list if "rpnl" in (c.args[1] if len(c.args) > 1 else {})]
    assert update_calls, "expected an UPDATE live_positions call with rpnl params"
    params = update_calls[-1].args[1]
    assert abs(params["rpnl"] - 490.0) < 1e-6   # (4323.3 - 4328.2) * -1 * 100
    assert abs(params["eprice"] - 4323.3) < 1e-6
    assert abs(strat.total_pnl - 490.0) < 1e-6
    # Sanity: the phantom number is NOT what gets booked.
    assert abs(params["rpnl"] - (-2340.0)) > 1.0


# ---------------------------------------------------------------------------
# #814 — entry-leg realized-frame fix: re-resolve the ENTRY against the real
# broker fill at close when the EXIT is a real broker fill (sibling of #473).
# ---------------------------------------------------------------------------

def _si_strategy(sl_ticks=63):
    """SI (silver) seat 348 on SimCT-Bulenox-3 — the materialized #814 case."""
    return SimpleNamespace(
        id=348,
        broker_account_name="SimCT-Bulenox-3",
        live_instrument_id="SI.v.0",
        instrument_id="SI.v.0",
        parameters={"sl_ticks": sl_ticks, "tp_ticks": 0},
        tick_size=0.005,
        point_value=5000.0,
        daily_pnl=0.0,
        total_pnl=0.0,
    )


def _close_db_for(pos):
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 1
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


def _update_params(db):
    update_calls = [
        c for c in db.execute.call_args_list
        if "rpnl" in (c.args[1] if len(c.args) > 1 else {})
    ]
    assert update_calls, "expected an UPDATE live_positions call with rpnl params"
    return update_calls[-1].args[1]


def test_close_reresolves_entry_to_broker_fill_when_exit_broker():
    """The materialized #814 case: SI seat 348, booked CT entry 59.75, real broker
    entry fill 59.715, real broker exit 59.67, qty=2, point_value=5000.
    realized = (59.67 - 59.715) * 2 * 5000 = -$450 (NOT the -$800 the CT entry gave).
    0.035 gap < band (2*63*0.005 = 0.63) -> entry still re-resolved, NO audit row."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=63)
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.67, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", return_value=59.715) as lk, \
         patch.object(ex, "_record_rejection_event") as rec, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)  # passed mark irrelevant — exit is patched
    params = _update_params(db)
    assert abs(params["rpnl"] - (-450.0)) < 1e-6   # both legs in the real frame
    assert abs(params["rpnl"] - (-800.0)) > 1.0    # NOT the CT-frame phantom
    assert abs(strat.total_pnl - (-450.0)) < 1e-6
    lk.assert_called_once()
    # resolved by (position_id, quantity) — matched_position_id anchor, not a window.
    assert lk.call_args.args == (6819, 2)
    rec.assert_not_called()                         # within band -> no audit noise


def test_close_reresolves_entry_to_broker_fill_for_short_position():
    """SHORT seat (qty=-2 -> entry action 'Sell'): the broker-entry override fires
    and the signed realized P&L is computed in the real frame. booked entry 59.75,
    broker entry 59.715, broker exit 59.79 ->
    (59.79 - 59.715) * -2 * 5000 = -$750 (NOT the -$400 the CT entry 59.75 gave)."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=63)
    pos = SimpleNamespace(id=6820, quantity=-2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.79, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", return_value=59.715) as lk, \
         patch.object(ex, "_record_rejection_event"), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    params = _update_params(db)
    assert abs(params["rpnl"] - (-750.0)) < 1e-6   # real-frame, signed for short
    assert abs(params["rpnl"] - (-400.0)) > 1.0    # NOT the CT-frame number
    assert abs(strat.total_pnl - (-750.0)) < 1e-6
    assert lk.call_args.args == (6820, -2)         # (position_id, signed qty)


def test_close_entry_divergence_beyond_band_is_audited():
    """A booked-vs-broker entry gap beyond the band (tight sl_ticks) writes the
    observe-only divergence audit row, but STILL books the real broker entry."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=2)  # band = 2*2*0.005 = 0.02 < the 0.035 gap
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.67, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", return_value=59.715), \
         patch.object(ex, "_record_rejection_event") as rec, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    params = _update_params(db)
    assert abs(params["rpnl"] - (-450.0)) < 1e-6
    rec.assert_called_once()
    assert rec.call_args.kwargs["event_type"] == "entry_fill_booked_broker_divergence"
    assert rec.call_args.kwargs["action_taken"] == "booked_broker_entry_price_realized"


def test_close_keeps_booked_entry_when_no_broker_entry_fill():
    """Fail-safe: no matching broker entry fill (0.0) -> keep avg_entry_price.
    realized = (59.67 - 59.75) * 2 * 5000 = -$800 — unchanged legacy behaviour for a
    seat with no nt_executions entry row (never blocks/alters a non-CT close)."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=63)
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.67, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", return_value=0.0), \
         patch.object(ex, "_record_rejection_event") as rec, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    params = _update_params(db)
    assert abs(params["rpnl"] - (-800.0)) < 1e-6
    rec.assert_not_called()


def test_close_does_not_reresolve_entry_when_exit_not_broker():
    """Gating: when the exit is NOT a real broker fill (.v.0+basis 'passed' path),
    the entry is NOT re-resolved (avoids a frame mix) — _lookup_matched_entry_fill_price
    is never called and the booked avg_entry_price stands."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=63)
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.71, "passed")), \
         patch.object(ex, "_lookup_matched_entry_fill_price") as lk, \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    lk.assert_not_called()
    params = _update_params(db)
    # entry stays 59.75: (59.71 - 59.75) * 2 * 5000 = -$400.
    assert abs(params["rpnl"] - (-400.0)) < 1e-6


def test_close_entry_reresolve_fail_safe_on_lookup_error():
    """The entry re-resolution must NEVER raise into the close path: a lookup error
    keeps the booked avg_entry_price and the close still completes."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=63)
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.67, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", side_effect=RuntimeError("db down")), \
         patch.object(ex, "_record_rejection_event"), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    params = _update_params(db)
    # Fail-safe keeps avg_entry_price 59.75 -> -$800, close still booked.
    assert abs(params["rpnl"] - (-800.0)) < 1e-6


def test_close_books_broker_entry_even_if_audit_raises():
    """PR #815 Forge HIGH: once the broker entry fill is found (>0) it MUST be booked;
    a raise in the divergence audit can only drop the log, never skip the override back
    to the stale CT entry (the exact phantom #814 fixes, worst when divergence is
    largest). sl_ticks=2 -> band 0.02 < the 0.035 gap -> audit path is taken."""
    ex = _executor()
    strat = _si_strategy(sl_ticks=2)
    pos = SimpleNamespace(id=6819, quantity=2, avg_entry_price=59.75, opened_at=None)
    cm, db = _close_db_for(pos)
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(59.67, "broker")), \
         patch.object(ex, "_lookup_matched_entry_fill_price", return_value=59.715), \
         patch.object(ex, "_record_rejection_event", side_effect=RuntimeError("audit down")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strat, 99.99)
    params = _update_params(db)
    assert abs(params["rpnl"] - (-450.0)) < 1e-6   # override applied despite audit raise


# ---------------------------------------------------------------------------
# #814 — _lookup_matched_entry_fill_price: EXACT per-position attribution by
# matched_position_id, not a ±120s window (PR #815 Forge CRITICAL fix).
# ---------------------------------------------------------------------------

def test_matched_entry_fill_quantity_weighted_by_position_id():
    """Resolves by matched_position_id + entry side, quantity-weighted. Long pos 6819:
    SUM(price*qty)=119.43, SUM(qty)=2 -> 59.715. The query is keyed on the position id
    (exact attribution) — never a time window, so no prior-trip / neighbor-seat leak."""
    ex = _executor()
    agg = SimpleNamespace(pq=119.43, q=2, avg_price=59.715, n=1)
    cm, db = _patched_db(agg)
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_matched_entry_fill_price(6819, 2)
    assert abs(price - 59.715) < 1e-9
    # The bound params prove the query is keyed on THIS position id (matched
    # attribution), not a time window. (Asserting the SQL text() body is avoided —
    # a sibling test mocks sqlalchemy, so the in-method `text` is a MagicMock under
    # suite-collection pollution; the source SQL is covered by the isolated run.)
    params = db.execute.call_args.args[1]
    assert params["pid"] == 6819           # anchored to THIS position, not a window
    assert params["side"] == "Long"        # qty>0 -> entry side Long


def test_matched_entry_fill_short_side_and_avg_fallback():
    """qty<0 -> entry side 'Short'; when SUM(qty) is 0/None, fall back to AVG(price)."""
    ex = _executor()
    agg = SimpleNamespace(pq=None, q=0, avg_price=59.715, n=2)
    cm, db = _patched_db(agg)
    with patch("src.live.executor.get_db", return_value=cm):
        price = ex._lookup_matched_entry_fill_price(6820, -2)
    assert abs(price - 59.715) < 1e-9
    assert db.execute.call_args.args[1]["side"] == "Short"


def test_matched_entry_fill_no_match_returns_zero():
    """No entry-side fill matched to this position (fast round-trip not yet linked)
    -> 0.0, so the caller keeps the booked avg_entry_price."""
    ex = _executor()
    agg = SimpleNamespace(pq=None, q=None, avg_price=None, n=0)
    cm, _db = _patched_db(agg)
    with patch("src.live.executor.get_db", return_value=cm):
        assert ex._lookup_matched_entry_fill_price(6819, 2) == 0.0


def test_matched_entry_fill_fail_safe_on_db_error():
    """Any DB error -> 0.0, never raises into the close path."""
    ex = _executor()
    cm = MagicMock()
    cm.__enter__.side_effect = RuntimeError("db down")
    with patch("src.live.executor.get_db", return_value=cm):
        assert ex._lookup_matched_entry_fill_price(6819, 2) == 0.0


def test_matched_entry_fill_zero_position_id_returns_zero():
    """A falsy position id short-circuits to 0.0 (defensive)."""
    ex = _executor()
    assert ex._lookup_matched_entry_fill_price(0, 2) == 0.0


def test_close_position_no_open_position_is_noop():
    ex = _executor()
    strat = _gold_strategy()
    cm, db = _patched_db(None)  # SELECT returns no row
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price") as resolve, \
         patch.object(ex, "_save_strategy_state") as save:
        ex._close_position(strat, 4351.6)
    # No position -> early return, no resolve / no write / no state save.
    resolve.assert_not_called()
    save.assert_not_called()


def test_close_position_zero_row_update_skips_pnl_accumulation():
    """#473 HIGH-1: a 0-row UPDATE (row already closed between the split read and
    write) must NOT fold P&L into the in-memory accumulators — otherwise a
    double-close double-counts real-money P&L into total_pnl (the phantom-breaker
    class, #476)."""
    ex = _executor()
    strat = _gold_strategy()
    pos = SimpleNamespace(id=777, quantity=-1, avg_entry_price=4328.2, opened_at=None)
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = pos
    db.execute.return_value.rowcount = 0  # UPDATE matched nothing — already closed
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    with patch("src.live.executor.get_db", return_value=cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(4323.3, "broker")), \
         patch.object(ex, "_save_strategy_state") as save:
        ex._close_position(strat, 4351.6)
    assert strat.total_pnl == 0.0   # NOT double-counted
    assert strat.daily_pnl == 0.0
    save.assert_not_called()        # state not saved on a no-op close


def test_resolve_long_position_books_broker_and_anchors_opened_at():
    """LONG close (qty=+1) resolves via the broker fill, and the lookup is anchored
    to THIS position's real entry-fill time (#577 + #473 HIGH-2 anchor)."""
    from datetime import datetime, timezone
    ex = _executor()
    strat = _gold_strategy(sl_ticks=63)
    opened = datetime(2026, 6, 11, 19, 1, 8, 489160)
    anchor = datetime(2026, 6, 11, 19, 1, 7, 480203, tzinfo=timezone.utc)
    entry_row = SimpleNamespace(price=4328.2, nt_time=anchor)
    with patch.object(ex, "_lookup_broker_entry_fill_time", return_value=entry_row), \
         patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4330.0) as lookup, \
         patch.object(ex, "_record_rejection_event"):
        price, source = ex._resolve_exit_fill_price(
            strat, 4355.0, 1, opened_at=opened, entry_price=4328.2,
        )
    assert (price, source) == (4330.0, "broker")
    # qty=+1 passed through; entry nt_time is forwarded as the not_before anchor.
    assert lookup.call_args.args[2] == 1
    assert lookup.call_args.kwargs["not_before"] == anchor
    assert lookup.call_args.kwargs["not_before"] <= opened.replace(tzinfo=timezone.utc)


def test_resolve_books_broker_even_if_audit_raises():
    """#473 LOW-1: once broker > 0 the real fill MUST be booked; a raise in the
    band/audit diagnostics can only drop the log, never downgrade back to the
    .v.0 passed price (the exact bug #473 fixes)."""
    ex = _executor()
    strat = _gold_strategy(sl_ticks=63)
    with patch.object(ex, "_lookup_broker_exit_fill_price", return_value=4323.3), \
         patch.object(ex, "_record_rejection_event", side_effect=RuntimeError("audit down")):
        price, source = ex._resolve_exit_fill_price(strat, 4351.6, -1)
    assert (price, source) == (4323.3, "broker")  # NOT (4351.6, "passed")


# ---------------------------------------------------------------------------
# _lookup_broker_exit_fill_price — per-close anchor (not_before)
# ---------------------------------------------------------------------------

def test_lookup_not_before_floors_window_when_recent():
    """A recent not_before (after now-180s) floors the query lower bound to it,
    so a prior round-trip's older exit fill is excluded."""
    from datetime import datetime, timezone
    ex = _executor()
    recent = datetime.now(timezone.utc)  # ~now, definitely > now-180s
    cm, db = _patched_db(SimpleNamespace(price=4323.3))
    with patch("src.live.executor.get_db", return_value=cm):
        ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1, not_before=recent)
    params = db.execute.call_args.args[1]
    assert params["start_t"] is recent  # window floored to opened_at


def test_lookup_old_not_before_does_not_widen_window():
    """A not_before older than now-180s must NOT widen the window past the 180s
    bound (only ever tightens, never loosens)."""
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    old = datetime.now(timezone.utc) - timedelta(seconds=10_000)
    cm, db = _patched_db(SimpleNamespace(price=4323.3))
    with patch("src.live.executor.get_db", return_value=cm):
        ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1, not_before=old)
    params = db.execute.call_args.args[1]
    assert params["start_t"] is not old           # not floored to the stale value
    assert params["start_t"] > old                # stayed at ~now-180s


def test_lookup_naive_not_before_normalized_not_swallowed():
    """live_positions.opened_at is a tz-NAIVE column. The lookup MUST normalize it
    to aware UTC before comparing to the tz-aware window — a naive-vs-aware `>`
    raises TypeError, which the broad except swallows -> 0.0 -> _resolve re-books
    the .v.0 phantom on session_close_flattening (the exact -$2340 path). This
    test passes the real (naive) shape and asserts no swallow + a tz-aware floor.
    Regression for #534 Forge re-review NEW-1."""
    from datetime import datetime, timezone
    ex = _executor()
    naive_recent = datetime.now(timezone.utc).replace(tzinfo=None)  # ~now, no tzinfo
    cm, db = _patched_db(SimpleNamespace(price=4323.3))
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1, not_before=naive_recent)
    assert out == 4323.3                          # did NOT raise/swallow -> real fill returned
    params = db.execute.call_args.args[1]
    assert params["start_t"].tzinfo is not None   # naive opened_at normalized to aware UTC
