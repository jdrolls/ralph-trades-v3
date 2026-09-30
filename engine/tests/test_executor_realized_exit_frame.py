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

import pytest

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


def _patched_closure_proof_db(
    fill_rows, order_events, lifetime_rows=None, live_order_rows=None,
    bypass_event_order_time=False, linked_entry_rows=None,
    native_entry_cluster_rows=None, position_rows=None,
):
    """Return proof rows while honoring the SQL identity/time predicates."""
    db = MagicMock()

    def execute(statement, _params):
        result = MagicMock()
        sql = str(statement)
        params = _params or {}

        def scoped(rows):
            kept = []
            for row in rows:
                row_account = getattr(row, "account", None) or getattr(
                    row, "effective_account", None
                ) or getattr(row, "sim_broker_account_name", None) or getattr(
                    row, "sim_account_name", None
                ) or getattr(row, "proven_account", None)
                if row_account is not None and str(row_account).strip().casefold() != str(
                    params.get("account", "")
                ).strip().casefold():
                    continue
                row_order_id = getattr(row, "order_id", None)
                if row_order_id is None:
                    row_order_id = getattr(row, "id", None)
                if (
                    not (bypass_event_order_time and "FROM nt_order_events" in sql)
                    and "FROM live_positions" not in sql
                    and (params.get("native_order_id") is not None or params.get("order_id") is not None)
                    and str(row_order_id or "").strip() != str(
                    params.get("native_order_id", params.get("order_id"))
                    ).strip()
                ):
                    continue
                row_time = getattr(row, "nt_time", None)
                if row_time is None:
                    row_time = getattr(row, "filled_at", None)
                if row_time is not None:
                    if (
                        not (bypass_event_order_time and "FROM nt_order_events" in sql)
                        and params.get("start_t") is not None
                        and row_time < params["start_t"]
                    ):
                        continue
                    if (
                        not (bypass_event_order_time and "FROM nt_order_events" in sql)
                        and params.get("end_t") is not None
                        and row_time > params["end_t"]
                    ):
                        continue
                strategy_id = getattr(row, "live_strategy_id", None)
                if params.get("strategy_id") is not None and strategy_id is not None and int(
                    strategy_id
                ) != int(params["strategy_id"]):
                    continue
                kept.append(row)
            return kept

        if "FROM nt_executions ne" in sql:
            result.fetchall.return_value = list(linked_entry_rows or [])
        elif "SELECT matched_order_id, quantity, nt_time, instrument, side, account" in sql:
            result.fetchall.return_value = list(native_entry_cluster_rows or [])
        elif "FROM nt_order_events" in sql:
            result.fetchall.return_value = scoped(order_events)
        elif "FROM live_orders" in sql:
            result.fetchall.return_value = scoped(live_order_rows or [])
        elif "FROM live_positions" in sql:
            result.fetchall.return_value = scoped(position_rows or [])
        elif "SELECT nt_time, instrument, side, price, quantity, order_id" in sql:
            result.fetchall.return_value = scoped(
                fill_rows if lifetime_rows is None else lifetime_rows
            )
        else:
            result.fetchall.return_value = scoped(fill_rows)
        return result

    db.execute.side_effect = execute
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


def test_market_closure_lookup_is_open_anchored_and_keeps_fill_classification():
    """Weekend proof can use an exact native fill regardless of its classification."""
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(days=2)
    now = datetime.now(timezone.utc)
    fill = SimpleNamespace(
        price=4323.3, quantity=1, nt_time=now,
        classification="pre_session_test", instrument="GC DEC26", order_id="nt-47983",
    )
    event = SimpleNamespace(
        order_id="nt-47983", order_action="Buy to Cover", quantity=1,
        nt_time=now, instrument="GC DEC26",
    )
    cm, db = _patched_closure_proof_db([fill], [event])
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1, not_before=opened_at,
            max_lookback_seconds=None,
        )
    assert out == 4323.3
    sql = str(db.execute.call_args_list[0].args[0])
    params = db.execute.call_args_list[0].args[1]
    assert params["start_t"] == opened_at
    assert params["account"] == "simct-apex3"
    assert params["instr_like"] == "GC%"
    assert params["side"] == "Long"
    assert "LIMIT 50" not in sql
    assert "order_id" in sql
    assert "classification" in sql
    assert "NOT IN" not in sql


def test_market_closure_lookup_rejects_multiple_execution_clusters():
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    now = datetime.now(timezone.utc)
    rows = [
        SimpleNamespace(price=4323.3, quantity=1, nt_time=now,
                        instrument="GC DEC26", classification="pre_session_test", order_id="nt-1"),
        SimpleNamespace(price=4320.0, quantity=1, nt_time=now - timedelta(minutes=10),
                        instrument="GC DEC26", classification=None, order_id="nt-2"),
    ]
    cm, _db = _patched_closure_proof_db(rows, [])
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1,
            not_before=now - timedelta(days=2), max_lookback_seconds=None,
        )
    assert out == 0.0


def test_market_closure_proof_rejects_execution_without_native_order_anchor():
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    now = datetime.now(timezone.utc)
    fill = SimpleNamespace(
        price=4323.3, quantity=1, nt_time=now,
        instrument="GC DEC26", classification="pre_session_test", order_id="",
    )
    cm, _db = _patched_closure_proof_db([fill], [])
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1,
            not_before=now - timedelta(days=2), max_lookback_seconds=None,
        )
    assert out == 0.0


def test_market_closure_proof_requires_matching_filled_closing_event():
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    now = datetime.now(timezone.utc)
    fill = SimpleNamespace(
        price=4323.3, quantity=1, nt_time=now,
        instrument="GC DEC26", classification="pre_session_test", order_id="nt-47983",
    )
    # Same order id is insufficient when the lifecycle event is an entry action.
    entry_event = SimpleNamespace(
        order_id="nt-47983", order_action="Buy", quantity=1,
        nt_time=now, instrument="GC DEC26",
    )
    cm, _db = _patched_closure_proof_db([fill], [entry_event])
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1,
            not_before=now - timedelta(days=2), max_lookback_seconds=None,
        )
    assert out == 0.0


def test_market_closure_proof_accepts_unique_durable_position_lifetime_fill():
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    now = datetime.now(timezone.utc)
    old_fill = now - timedelta(days=1)
    fill = SimpleNamespace(
        price=4323.3, quantity=1, nt_time=old_fill,
        instrument="GC DEC26", classification="pre_session_test", order_id="nt-old",
    )
    event = SimpleNamespace(
        order_id="nt-old", order_action="BuyToCover", quantity=1,
        nt_time=old_fill, instrument="GC DEC26",
    )
    cm, db = _patched_closure_proof_db([fill], [event])
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1,
            not_before=now - timedelta(days=2), max_lookback_seconds=None,
        )
    assert out == 4323.3
    assert db.execute.call_args_list[0].args[1]["start_t"] < old_fill


def test_market_closure_proof_accepts_sell_via_unique_filled_live_order_link():
    """Production-shaped short entry links through matched_order_id to this seat."""
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    exit_time = datetime.now(timezone.utc)
    exit_fill = SimpleNamespace(
        price=99.0, quantity=1, nt_time=exit_time, side="Long",
        instrument="GC DEC26", order_id="short-close-1", account="SimRalph-10",
    )
    entry_fill = SimpleNamespace(
        price=104.9375, quantity=1, nt_time=opened_at, side="Short",
        instrument="GC DEC26", order_id="nt-entry-365", account="SimRalph-10",
        matched_position_id=None, matched_order_id=24458,
    )
    close_event = SimpleNamespace(
        order_id="short-close-1", order_action="BuyToCover", quantity=1,
        nt_time=exit_time, instrument="GC DEC26", account="SimRalph-10",
    )
    entry_event = SimpleNamespace(
        order_id="nt-entry-365", order_action="Sell", quantity=1,
        nt_time=opened_at, instrument="GC DEC26", account="SimRalph-10",
    )
    live_entry = SimpleNamespace(
        id=24458, live_strategy_id=365, effective_account="SimRalph-10",
        contract_symbol="GC DEC26", action="Sell", order_type="Bracket",
        status="Filled", quantity=1, filled_quantity=1, avg_fill_price=104.9375,
        created_at=opened_at.replace(tzinfo=None), filled_at=opened_at.replace(tzinfo=None),
    )
    prefix_neighbor_order = SimpleNamespace(
        id=24459, live_strategy_id=999, effective_account="SimRalph-10",
        contract_symbol="GCL DEC26", action="Sell", order_type="Market",
        status="Filled", quantity=1, filled_quantity=1, avg_fill_price=104.9375,
        created_at=opened_at.replace(tzinfo=None), filled_at=opened_at.replace(tzinfo=None),
    )
    cm, db = _patched_closure_proof_db(
        [exit_fill], [close_event, entry_event], lifetime_rows=[entry_fill, exit_fill],
        live_order_rows=[live_entry, prefix_neighbor_order],
    )
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimRalph-10", "GC", -1, not_before=opened_at,
            max_lookback_seconds=None, expected_entry_price=104.9375,
            expected_strategy_id=365,
        )
    assert out == 99.0
    # PostgreSQL timestamp-without-time-zone values are interpreted as UTC by
    # the entry-link proof; both naive created_at and filled_at must pass.
    assert live_entry.created_at.tzinfo is None
    assert live_entry.filled_at.tzinfo is None
    entry_event_query = next(
        call for call in db.execute.call_args_list
        if "FROM nt_order_events" in str(call.args[0])
        and call.args[1].get("order_id") == "nt-entry-365"
    )
    entry_event_sql, entry_event_params = str(entry_event_query.args[0]), entry_event_query.args[1]
    assert "LOWER(BTRIM(account)) = LOWER(:account)" in entry_event_sql
    assert "order_id = :order_id" in entry_event_sql
    assert "nt_time >= :start_t AND nt_time <= :end_t" in entry_event_sql
    assert entry_event_params == {
        "account": "simralph-10", "order_id": "nt-entry-365",
        "start_t": opened_at - timedelta(seconds=60),
        "end_t": opened_at + timedelta(seconds=60),
    }
    order_query = next(
        call for call in db.execute.call_args_list if "FROM live_orders lo" in str(call.args[0])
    )
    order_sql, order_params = str(order_query.args[0]), order_query.args[1]
    assert "JOIN live_strategies ls ON ls.id = lo.live_strategy_id" in order_sql
    assert "JOIN sim_accounts sa ON sa.id = ls.sim_account_id" in order_sql
    assert "lo.contract_symbol LIKE :instr_like" in order_sql
    assert "lo.created_at >= :start_t AND lo.created_at <= :end_t" in order_sql
    assert order_params == {
        "account": "simralph-10", "instr_like": "GC%", "quantity": 1,
        "start_t": opened_at.replace(tzinfo=None) - timedelta(seconds=60),
        "end_t": opened_at.replace(tzinfo=None) + timedelta(seconds=60),
    }
    assert "LOWER(COALESCE(NULLIF(BTRIM(lo.effective_account), '')" in order_sql
    assert "COALESCE(sa.broker_account_name, sa.name)" in order_sql
    assert "lo.created_at >= :start_t AND lo.created_at <= :end_t" in order_sql


def test_split_native_entry_with_exact_live_order_link_can_close_and_book_pnl():
    """A split entry closes only when its complete source order is identity-bound."""
    from datetime import datetime, timezone, timedelta

    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    first_entry_time = opened_at + timedelta(milliseconds=250)
    second_entry_time = opened_at + timedelta(seconds=3, milliseconds=250)
    exit_time = opened_at + timedelta(seconds=4)
    entry_rows = [
        SimpleNamespace(
            price=100.0, quantity=1, nt_time=first_entry_time, side="Long",
            instrument="GC DEC26", order_id="native-entry-split", account="SimCT-Apex3",
            matched_position_id=None, matched_order_id=24458,
        ),
        SimpleNamespace(
            price=101.0, quantity=1, nt_time=second_entry_time, side="Long",
            instrument="GC DEC26", order_id="native-entry-split", account="SimCT-Apex3",
            matched_position_id=None, matched_order_id=24458,
        ),
    ]
    exit_fill = SimpleNamespace(
        price=103.25, quantity=2, nt_time=exit_time, side="Short",
        instrument="GC DEC26", order_id="native-close-split", account="SimCT-Apex3",
    )
    close_event = SimpleNamespace(
        order_id="native-close-split", order_action="Sell", quantity=2,
        nt_time=exit_time, instrument="GC DEC26", account="SimCT-Apex3",
    )
    entry_event = SimpleNamespace(
        order_id="native-entry-split", order_action="Buy", quantity=2,
        nt_time=first_entry_time, instrument="GC DEC26", account="SimCT-Apex3",
    )
    linked_entry_rows = [
        SimpleNamespace(
            native_order_id="native-entry-split", price=row.price, quantity=row.quantity,
            nt_time=row.nt_time, execution_account=row.account,
            execution_instrument=row.instrument, execution_side=row.side,
            live_strategy_id=365, effective_account="SimCT-Apex3",
            broker_account="SimCT-Apex3", contract_symbol="GC DEC26", action="Buy",
            order_quantity=2, order_created_at=opened_at.replace(tzinfo=None),
        )
        for row in entry_rows
    ]
    native_entry_cluster_rows = [
        SimpleNamespace(
            matched_order_id=24458, quantity=row.quantity, nt_time=row.nt_time,
            instrument=row.instrument, side=row.side, account=row.account,
        )
        for row in entry_rows
    ]
    def lookup(lifetime_rows, events=None):
        cm, _ = _patched_closure_proof_db(
            [exit_fill], [close_event, entry_event] if events is None else events,
            lifetime_rows=lifetime_rows,
            linked_entry_rows=linked_entry_rows,
            native_entry_cluster_rows=native_entry_cluster_rows,
        )
        with patch("src.live.executor.get_db", return_value=cm):
            return ex._lookup_broker_exit_fill_price(
                "SimCT-Apex3", "GC", 2, not_before=opened_at,
                max_lookback_seconds=None, expected_entry_price=100.5,
                expected_strategy_id=365,
            )

    bound_evidence = []
    original_binder = ex._lookup_bound_entry_fills

    def capture_bound_evidence(*args):
        evidence = original_binder(*args)
        bound_evidence.append(evidence)
        return evidence

    with patch.object(ex, "_lookup_bound_entry_fills", side_effect=capture_bound_evidence) as bind:
        exit_price = lookup([*entry_rows, exit_fill])
    bind.assert_called_once_with(24458, "SimCT-Apex3", "GC", "Buy", 2, 365)
    assert bound_evidence[0]["status"] == "matched", bound_evidence

    assert exit_price == 103.25
    # Identical duplicate Filled deliveries are still non-unique lifecycle
    # evidence and must not authorize a native exit or P&L booking.
    assert lookup(
        [*entry_rows, exit_fill],
        events=[close_event, entry_event, entry_event],
    ) == 0.0
    # A same-contract extra entry from a different native/source order makes
    # the durable position ambiguous, even when the exact split order itself
    # has enough quantity to compose the exit.
    contaminated = SimpleNamespace(
        price=99.5, quantity=1, nt_time=opened_at + timedelta(seconds=2),
        side="Long", instrument="GC DEC26", order_id="native-manual-entry",
        account="SimCT-Apex3", matched_order_id=24459,
    )
    with patch.object(ex, "_lookup_bound_entry_fills", wraps=ex._lookup_bound_entry_fills) as bind:
        assert lookup([*entry_rows, contaminated, exit_fill]) == 0.0
    bind.assert_not_called()
    # The normal durable-close path consumes that proven native exit price.
    strategy = _gold_strategy()
    strategy.current_position = 2
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        id=777, quantity=2, avg_entry_price=100.5, opened_at=opened_at,
    )
    db.execute.return_value.rowcount = 1
    close_cm = MagicMock()
    close_cm.__enter__.return_value = db
    close_cm.__exit__.return_value = False
    with patch("src.live.executor.get_db", return_value=close_cm), \
         patch.object(ex, "_resolve_exit_fill_price", return_value=(exit_price, "broker")), \
         patch.object(ex, "_save_strategy_state"):
        ex._close_position(strategy, 99.0)

    update = next(
        call for call in db.execute.call_args_list
        if "rpnl" in (call.args[1] if len(call.args) > 1 else {})
    )
    assert update.args[1]["rpnl"] == pytest.approx(550.0)
    assert strategy.total_pnl == pytest.approx(550.0)


def test_bound_short_entry_rejects_opposite_long_position_and_saved_bracket_id():
    """A Sell native fill overlapping a long is not safe short-entry evidence."""
    from datetime import datetime, timezone, timedelta

    ex = _executor()
    native_time = datetime.now(timezone.utc)
    native_id = "native-sell-reverse"
    linked_entry = SimpleNamespace(
        native_order_id=native_id, price=100.0, quantity=1,
        nt_time=native_time, execution_account="SimCT-Apex3",
        execution_instrument="GC DEC26", execution_side="Short",
        matched_position_id=None, live_strategy_id=365,
        effective_account="SimCT-Apex3", broker_account="SimCT-Apex3",
        contract_symbol="GC DEC26", action="Sell", order_quantity=1,
        order_created_at=native_time.replace(tzinfo=None),
    )
    native_cluster = SimpleNamespace(
        matched_order_id=24459, quantity=1, nt_time=native_time,
        instrument="GC DEC26", side="Short", account="SimCT-Apex3",
    )
    event = SimpleNamespace(
        order_id=native_id, order_action="Sell", quantity=1,
        nt_time=native_time, instrument="GC DEC26", account="SimCT-Apex3",
    )

    def bind(position):
        cm, _ = _patched_closure_proof_db(
            [], [event], linked_entry_rows=[linked_entry],
            native_entry_cluster_rows=[native_cluster],
            position_rows=[position],
        )
        with patch("src.live.executor.get_db", return_value=cm):
            return ex._lookup_bound_entry_fills(
                24459, "SimCT-Apex3", "GC", "Sell", 1, 365,
            )

    overlapping_long = SimpleNamespace(
        quantity=1, opened_at=native_time.replace(tzinfo=None) - timedelta(seconds=30),
        closed_at=None, contract_symbol="GC.v.0", effective_account="SimCT-Apex3",
        stop_order_id="old-stop", take_profit_order_id="old-target",
    )
    assert bind(overlapping_long)["status"] == "opposite_position_entry_conflict"

    # A saved stop/take-profit ID is direct liquidation identity even if its
    # position has since closed; a polluted matched_order_id cannot override it.
    old_bracketed_long = SimpleNamespace(
        quantity=1, opened_at=native_time.replace(tzinfo=None) - timedelta(minutes=5),
        closed_at=native_time.replace(tzinfo=None) - timedelta(minutes=1),
        contract_symbol="GC.v.0", effective_account="SimCT-Apex3",
        stop_order_id=native_id, take_profit_order_id="old-target",
    )
    assert bind(old_bracketed_long)["status"] == "opposite_position_entry_conflict"

    linked_entry.matched_position_id = 801
    cm, _ = _patched_closure_proof_db(
        [], [event], linked_entry_rows=[linked_entry],
        native_entry_cluster_rows=[native_cluster],
    )
    with patch("src.live.executor.get_db", return_value=cm):
        assert ex._lookup_bound_entry_fills(
            24459, "SimCT-Apex3", "GC", "Sell", 1, 365,
        )["status"] == "live_order_identity_mismatch"


@pytest.mark.parametrize("candidate_rows", [
    [],
    [SimpleNamespace(
        id=24458, live_strategy_id=999, effective_account="SimRalph-10",
        contract_symbol="GC DEC26", action="Sell", order_type="Market",
        status="Filled", quantity=1, filled_quantity=1, avg_fill_price=104.9375,
        created_at=None, filled_at=None,
    )],
])
def test_market_closure_proof_rejects_unmatched_or_other_strategy_sell_order(candidate_rows):
    """A nearest native match is insufficient without a unique seat-owned order."""
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    exit_time = datetime.now(timezone.utc)
    exit_fill = SimpleNamespace(
        price=99.0, quantity=1, nt_time=exit_time, side="Long",
        instrument="GC DEC26", order_id="short-close-1", account="SimRalph-10",
    )
    entry_fill = SimpleNamespace(
        price=104.9375, quantity=1, nt_time=opened_at, side="Short",
        instrument="GC DEC26", order_id="nt-entry-365", account="SimRalph-10",
        matched_position_id=None, matched_order_id=24458,
    )
    events = [
        SimpleNamespace(order_id="short-close-1", order_action="BuyToCover", quantity=1,
                        nt_time=exit_time, instrument="GC DEC26", account="SimRalph-10"),
        SimpleNamespace(order_id="nt-entry-365", order_action="Sell", quantity=1,
                        nt_time=opened_at, instrument="GC DEC26", account="SimRalph-10"),
    ]
    cm, _db = _patched_closure_proof_db(
        [exit_fill], events, lifetime_rows=[entry_fill, exit_fill],
        live_order_rows=candidate_rows,
    )
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimRalph-10", "GC", -1, not_before=opened_at,
            max_lookback_seconds=None, expected_entry_price=104.9375,
            expected_strategy_id=365,
        )
    assert out == 0.0


@pytest.mark.parametrize(
    "scenario",
    ["wrong-position-side", "position-only-link", "duplicate-filled-events",
     "entry-price-mismatch", "ambiguous-live-orders"],
)
def test_market_closure_proof_rejects_ambiguous_sell_alias(scenario):
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    exit_time = datetime.now(timezone.utc)
    entry_side = "Long" if scenario == "wrong-position-side" else "Short"
    entry_position_id = 999 if scenario == "wrong-position-side" else 21682
    entry_price = 100.5 if scenario == "entry-price-mismatch" else 100.0
    matched_order_id = 24458 if scenario in {"ambiguous-live-orders", "entry-price-mismatch"} else None
    entry_fill = SimpleNamespace(
        price=entry_price, quantity=1, nt_time=opened_at, side=entry_side,
        instrument="GC DEC26", order_id="short-entry-1", account="SimCT-Apex3",
        matched_position_id=entry_position_id if matched_order_id is None else None,
        matched_order_id=matched_order_id,
    )
    exit_fill = SimpleNamespace(
        price=99.0, quantity=1, nt_time=exit_time, side="Long",
        instrument="GC DEC26", order_id="short-close-1", account="SimCT-Apex3",
    )
    close_event = SimpleNamespace(
        order_id="short-close-1", order_action="BuyToCover", quantity=1,
        nt_time=exit_time, instrument="GC DEC26", account="SimCT-Apex3",
    )
    entry_event = SimpleNamespace(
        order_id="short-entry-1", order_action="Sell", quantity=1,
        nt_time=opened_at, instrument="GC DEC26", account="SimCT-Apex3",
    )
    entry_events = [entry_event]
    if scenario == "duplicate-filled-events":
        entry_events.append(SimpleNamespace(
            order_id="short-entry-1", order_action="Sell", quantity=1,
            nt_time=opened_at + timedelta(seconds=1), instrument="GC DEC26",
            account="SimCT-Apex3",
        ))
    candidates = []
    if scenario in {"ambiguous-live-orders", "entry-price-mismatch"}:
        order_ids = (24458, 24459) if scenario == "ambiguous-live-orders" else (24458,)
        for order_id in order_ids:
            candidates.append(SimpleNamespace(
                id=order_id, live_strategy_id=365, effective_account="SimCT-Apex3",
                contract_symbol="GC DEC26", action="Sell", order_type="Market",
                status="Filled", quantity=1, filled_quantity=1,
                avg_fill_price=100.0,
                created_at=opened_at.replace(tzinfo=None),
                filled_at=opened_at.replace(tzinfo=None),
            ))
    cm, _db = _patched_closure_proof_db(
        [exit_fill], [close_event, *entry_events],
        lifetime_rows=[entry_fill, exit_fill], live_order_rows=candidates,
    )
    expected_price = entry_price
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1, not_before=opened_at,
            max_lookback_seconds=None, expected_entry_price=expected_price,
            expected_strategy_id=365,
        )
    assert out == 0.0


@pytest.mark.parametrize(
    "entry_event_changes",
    [
        {"order_id": "other-entry-order"},
        {"account": "OtherAccount"},
        {"instrument": "SI DEC26"},
        {"nt_time": "outside_window"},
        {"quantity": 2},
    ],
    ids=["wrong-order-id", "wrong-account", "wrong-instrument", "out-of-window", "wrong-quantity"],
)
def test_market_closure_proof_rejects_sell_entry_event_identity_mismatch(entry_event_changes):
    """Sell acceptance still requires exact native account/order/root/qty/time proof."""
    from datetime import datetime, timezone, timedelta
    ex = _executor()
    opened_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    exit_time = datetime.now(timezone.utc)
    exit_fill = SimpleNamespace(
        price=99.0, quantity=1, nt_time=exit_time,
        side="Long", instrument="GC DEC26", classification="matched_order",
        order_id="short-close-1", account="SimCT-Apex3",
    )
    entry_fill = SimpleNamespace(
        price=100.0, quantity=1, nt_time=opened_at,
        side="Short", instrument="GC DEC26", classification="matched_order",
        order_id="short-entry-1", account="SimCT-Apex3",
        matched_position_id=21682, matched_order_id=None,
    )
    close_event = SimpleNamespace(
        order_id="short-close-1", order_action="BuyToCover", quantity=1,
        nt_time=exit_time, instrument="GC DEC26", account="SimCT-Apex3",
    )
    entry_event_values = {
        "order_id": "short-entry-1", "order_action": "Sell", "quantity": 1,
        "nt_time": opened_at, "instrument": "GC DEC26", "account": "SimCT-Apex3",
    }
    entry_event_values.update(entry_event_changes)
    if entry_event_values["nt_time"] == "outside_window":
        entry_event_values["nt_time"] = opened_at + timedelta(seconds=120)
    mismatched_entry_event = SimpleNamespace(**entry_event_values)
    cm, _db = _patched_closure_proof_db(
        [exit_fill], [close_event, mismatched_entry_event],
        lifetime_rows=[entry_fill, exit_fill], bypass_event_order_time=True,
    )
    with patch("src.live.executor.get_db", return_value=cm):
        out = ex._lookup_broker_exit_fill_price(
            "SimCT-Apex3", "GC", -1, not_before=opened_at,
            max_lookback_seconds=None, expected_entry_price=100.0,
            expected_strategy_id=365,
        )
    assert out == 0.0


def test_open_position_closure_crossing_is_rederived_from_durable_open_time():
    """A Monday restart still recognizes a Friday position crossed the weekend."""
    from datetime import datetime, timezone
    ex = _executor()
    strategy = SimpleNamespace(id=841, current_position=1)
    opened_at = datetime(2026, 9, 25, 18, 30)  # UTC-naive DB timestamp
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=opened_at,
    )
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    with patch("src.live.executor.get_db", return_value=cm):
        spans = ex._open_position_spans_market_closure(
            strategy, "NQ.v.0", datetime(2026, 9, 28, 12, 20, tzinfo=timezone.utc),
        )
    assert spans is True


def test_open_position_entered_after_reopen_does_not_require_old_fill():
    from datetime import datetime, timezone
    ex = _executor()
    strategy = SimpleNamespace(id=841, current_position=1)
    opened_at = datetime(2026, 9, 27, 22, 5)  # Sunday 18:05 ET, after reopen
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        quantity=1, opened_at=opened_at,
    )
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    with patch("src.live.executor.get_db", return_value=cm):
        spans = ex._open_position_spans_market_closure(
            strategy, "NQ.v.0", datetime(2026, 9, 27, 22, 30, tzinfo=timezone.utc),
        )
    assert spans is False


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
