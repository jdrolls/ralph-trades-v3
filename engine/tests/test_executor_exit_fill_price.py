"""Issue #453 — real exit fill price for bracketless closes.
Issue #584 — multi-lot exits booked from the quantity-weighted average, not one partial.

`StrategyExecutor._lookup_broker_exit_fill_price` returns the broker's REAL exit
fill price (`nt_executions.price`) for a just-closed position, so the poll-based
close path uses the actual fill instead of the IBKR 1-min bar close. The bar
close can sit many points from the fill on volatile/high-point instruments
(GC: a 27pt intrabar gap x $100/pt = a $2,680 phantom loss that tripped the
global daily-loss limit and halted the 2026-06-02 session).

#584: a multi-contract exit can land as MULTIPLE nt_executions rows at different
prices. The old `ORDER BY nt_time DESC LIMIT 1` booked ONE partial's price against
the whole signed quantity. The lookup now fetches every closing-side row and
delegates to `_assemble_exit_fill_price`, which books the quantity-weighted average
ONLY when the rows compose the exit unambiguously (quantities sum EXACTLY to the
leg size, mirroring the #508 `_assemble_leg_fills` rule), else DEFERs to 0.0.

These tests pin the branches of the helper's logic:
  - matching execution        -> returns float(price)
  - multi-lot split fills      -> returns the quantity-weighted average
  - incomplete / ambiguous set -> returns 0.0 (caller keeps the passed price)
  - no matching execution      -> returns 0.0 (caller falls back to bracket/bar-close)
  - missing account / flat      -> returns 0.0 without querying (safe fallback)

The 0.0 fallback preserves prior behavior when no broker execution is matched,
so the change can only improve fidelity, never block a close.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from datetime import datetime, timedelta, timezone

from src.live.executor import (
    StrategyExecutor,
    _assemble_exit_fill_price,
    _cluster_exit_fills,
    _exit_fill_qty,
    _fill_nt_epoch,
)


def _executor():
    # The helper uses only module-level get_db() + log; no instance state.
    return StrategyExecutor.__new__(StrategyExecutor)


def _patched_db(fetchall_return):
    """get_db() replacement whose db.execute().fetchall() returns the given value."""
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = fetchall_return
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm


def _row(price, quantity=None, nt_time=None):
    return SimpleNamespace(price=price, quantity=quantity, nt_time=nt_time)


# ── _lookup_broker_exit_fill_price (DB method) ───────────────────────────────

def test_returns_real_exit_fill_price_when_matched():
    ex = _executor()
    # Short position (qty=-1) closes with a Long-side fill at 4512.2 — the real
    # cover, NOT the 4538.0 bar close that produced the phantom. NULL quantity +
    # 1-lot leg -> single most-recent fill (pre-#584 behaviour preserved).
    with patch("src.live.executor.get_db", return_value=_patched_db([_row(4512.2)])):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1)
    assert out == 4512.2


def test_multi_lot_split_fill_books_weighted_average():
    ex = _executor()
    # 2-lot long (qty=2) closes as TWO Short-side rows at 100.0 and 102.0.
    # Old behaviour booked one partial; #584 books (100*1 + 102*1) / 2 = 101.0.
    rows = [_row(102.0, 1), _row(100.0, 1)]  # most-recent first
    with patch("src.live.executor.get_db", return_value=_patched_db(rows)):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2)
    assert out == 101.0


def test_multi_lot_single_row_exact_quantity_unaffected():
    ex = _executor()
    # 2-lot exit landing as ONE row (quantity=2) — the issue notes this is unaffected.
    with patch("src.live.executor.get_db", return_value=_patched_db([_row(99.5, 2)])):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2)
    assert out == 99.5


def test_multi_lot_incomplete_set_defers():
    ex = _executor()
    # Only one of two lots present in nt_executions yet -> DEFER (0.0 -> passed price).
    with patch("src.live.executor.get_db", return_value=_patched_db([_row(100.0, 1)])):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2)
    assert out == 0.0


def test_neighbor_fill_excluded_by_proximity_gate():
    ex = _executor()
    # 2-lot exit fills as a burst (100.0, 102.0) just now; a same-account neighbor's
    # closing-side fill (200.0) landed 1h earlier but inside the anchored window.
    # The #508 proximity gate clusters to the burst -> sum 2 == leg -> weighted 101.0
    # (without the gate, the 3-row sum 3 != 2 would DEFER, or a coincidental sum would
    # corrupt). Rows are most-recent-first as the SQL returns them.
    now = datetime.now(timezone.utc)
    rows = [
        _row(102.0, 1, now),
        _row(100.0, 1, now - timedelta(seconds=2)),
        _row(200.0, 1, now - timedelta(hours=1)),  # neighbor, far -> excluded
    ]
    with patch("src.live.executor.get_db", return_value=_patched_db(rows)):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2)
    assert out == 101.0


def test_staggered_exit_beyond_cluster_defers():
    ex = _executor()
    # A 2-lot exit whose two legs are >120s apart fails CLOSED (DEFER -> passed price):
    # the older leg is dropped, sum 1 != 2 -> 0.0. Safe fidelity fallback, never a
    # wrong-set average.
    now = datetime.now(timezone.utc)
    rows = [
        _row(102.0, 1, now),
        _row(100.0, 1, now - timedelta(seconds=200)),  # >120s -> excluded
    ]
    with patch("src.live.executor.get_db", return_value=_patched_db(rows)):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2)
    assert out == 0.0


def test_returns_zero_when_no_matching_execution():
    ex = _executor()
    with patch("src.live.executor.get_db", return_value=_patched_db([])):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 1)
    assert out == 0.0


def test_returns_zero_without_querying_when_account_missing_or_flat():
    ex = _executor()
    # Must short-circuit before touching get_db() — no patch needed.
    assert ex._lookup_broker_exit_fill_price("", "GC", -1) == 0.0
    assert ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 0) == 0.0


# ── _assemble_exit_fill_price (pure helper) ──────────────────────────────────

def test_assemble_single_row_null_qty_one_lot():
    # No reliable quantity + 1-lot leg -> single most-recent fill (pre-#584 path).
    assert _assemble_exit_fill_price([_row(4512.2)], 1) == 4512.2


def test_assemble_single_row_null_qty_multi_lot_defers():
    # No reliable quantity + multi-lot leg cannot be assembled -> DEFER.
    assert _assemble_exit_fill_price([_row(4512.2), _row(4513.0)], 2) == 0.0


def test_assemble_weighted_average_unequal_quantities():
    # qty=3 split as 1@100 + 2@106 -> (100*1 + 106*2)/3 = 104.0.
    rows = [_row(106.0, 2), _row(100.0, 1)]
    assert _assemble_exit_fill_price(rows, 3) == 104.0


def test_assemble_extra_neighbor_fill_defers():
    # Three 1-lot fills in window for a 2-lot leg (sum 3 > 2) -> ambiguous -> DEFER.
    rows = [_row(100.0, 1), _row(101.0, 1), _row(102.0, 1)]
    assert _assemble_exit_fill_price(rows, 2) == 0.0


def test_assemble_incomplete_fill_defers():
    # sum 1 < leg_size 2 -> incomplete -> DEFER.
    assert _assemble_exit_fill_price([_row(100.0, 1)], 2) == 0.0


def test_assemble_mixed_known_and_null_qty_defers():
    # Mixed known/NULL quantities -> cannot reconcile safely -> DEFER.
    rows = [_row(100.0, 1), _row(101.0, None)]
    assert _assemble_exit_fill_price(rows, 2) == 0.0


def test_assemble_composing_fill_null_price_defers():
    # Quantities sum exactly to leg_size but a composing fill has NULL price ->
    # cannot weight the average -> DEFER (never book a partial).
    rows = [_row(100.0, 1), _row(None, 1)]
    assert _assemble_exit_fill_price(rows, 2) == 0.0


def test_assemble_empty_and_nonpositive_leg():
    assert _assemble_exit_fill_price([], 2) == 0.0
    assert _assemble_exit_fill_price([_row(100.0, 1)], 0) == 0.0


# ── _cluster_exit_fills / _fill_nt_epoch (pure proximity gate) ───────────────

def test_cluster_keeps_burst_drops_far_neighbor():
    now = datetime.now(timezone.utc)
    burst1 = _row(102.0, 1, now)
    burst2 = _row(100.0, 1, now - timedelta(seconds=5))
    neighbor = _row(200.0, 1, now - timedelta(seconds=600))
    kept = _cluster_exit_fills([burst1, burst2, neighbor], 120.0)
    assert kept == [burst1, burst2]


def test_cluster_no_timestamps_returns_unchanged():
    # Back-compat: rows without nt_time -> no proximity filtering.
    rows = [_row(100.0, 1), _row(101.0, 1)]
    assert _cluster_exit_fills(rows, 120.0) == rows


def test_cluster_empty_returns_empty():
    assert _cluster_exit_fills([], 120.0) == []


def test_fill_nt_epoch():
    now = datetime.now(timezone.utc)
    assert _fill_nt_epoch(_row(1.0, 1, now)) == now.timestamp()
    assert _fill_nt_epoch(_row(1.0, 1, None)) is None
    assert _fill_nt_epoch(SimpleNamespace(price=1.0)) is None  # no nt_time attr


def test_exit_fill_qty_parsing():
    assert _exit_fill_qty(_row(100.0, 2)) == 2
    assert _exit_fill_qty(_row(100.0, -2)) == 2  # abs
    assert _exit_fill_qty(_row(100.0, None)) is None
    assert _exit_fill_qty(_row(100.0, 0)) is None
    assert _exit_fill_qty(_row(100.0, "bad")) is None


# ── #708 exit-fill attribution collision guard ───────────────────────────────

def _seat(strategy_id, account, instrument, live_instrument=None):
    return SimpleNamespace(
        id=strategy_id,
        broker_account_name=account,
        instrument_id=instrument,
        live_instrument_id=live_instrument,
    )


def test_lookup_defers_on_attribution_collision_without_querying():
    # A seat whose (account, base instrument) is shared by ≥2 enabled seats DEFERS
    # to the passed price (0.0) BEFORE touching get_db() — never books a possibly
    # misattributed neighbour fill. No get_db patch: a query would be a regression.
    ex = _executor()
    ex._exit_attribution_collisions = {("simct-apex3", "gc")}
    assert ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2) == 0.0
    # Case/whitespace-insensitive (mirrors the SQL LOWER(account) + base lowercase).
    assert ex._lookup_broker_exit_fill_price("  simct-APEX3 ", "gc", -1) == 0.0


def test_lookup_no_defer_when_seat_not_in_collision_set():
    # A non-colliding seat is unaffected — the normal weighted-average path runs.
    ex = _executor()
    ex._exit_attribution_collisions = {("other-acct", "es")}
    with patch("src.live.executor.get_db", return_value=_patched_db([_row(4512.2)])):
        assert ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1) == 4512.2


def test_lookup_no_collision_attribute_is_back_compat():
    # Executor built via __new__ (no __init__) has no _exit_attribution_collisions;
    # getattr default None -> no defer, normal path (defensive contract).
    ex = _executor()
    assert not hasattr(ex, "_exit_attribution_collisions")
    with patch("src.live.executor.get_db", return_value=_patched_db([_row(99.5, 2)])):
        assert ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 2) == 99.5


def test_compute_collisions_detects_shared_account_instrument():
    ex = _executor()
    ex.strategies = [
        _seat(1, "SimCT-Apex3", "GC.v.0"),
        _seat(2, "SimCT-Apex3", "GC.v.0"),
        _seat(3, "SimCT-Apex3", "ES.v.0"),   # same acct, different instrument
        _seat(4, "SimCT-Bulenox-2", "GC.v.0"),  # same instrument, different acct
    ]
    out = ex._compute_exit_attribution_collisions()
    assert out == {("simct-apex3", "gc"): [1, 2]}


def test_compute_collisions_normalizes_v0_case_and_live_instrument():
    # .v.0 stripped, account lowercased, and live_instrument_id preferred over
    # instrument_id (mirrors _resolve_exit_fill_price) so the two seats still collide.
    ex = _executor()
    ex.strategies = [
        _seat(10, "SimCT-Apex3", "GC.v.0"),
        _seat(11, "simct-apex3", "MGC.v.0", live_instrument="GC.v.0"),
    ]
    out = ex._compute_exit_attribution_collisions()
    assert out == {("simct-apex3", "gc"): [10, 11]}


def test_compute_collisions_empty_when_no_share():
    ex = _executor()
    ex.strategies = [
        _seat(1, "SimCT-Apex3", "GC.v.0"),
        _seat(2, "SimCT-Bulenox-2", "ES.v.0"),
    ]
    assert ex._compute_exit_attribution_collisions() == {}


def test_compute_collisions_skips_blank_account_or_instrument():
    ex = _executor()
    ex.strategies = [
        _seat(1, "", "GC.v.0"),
        _seat(2, "", "GC.v.0"),          # blank account -> ignored
        _seat(3, "SimCT-Apex3", ""),
        _seat(4, "SimCT-Apex3", ".v.0"),  # normalizes to empty base -> ignored
    ]
    assert ex._compute_exit_attribution_collisions() == {}
