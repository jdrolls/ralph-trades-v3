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

from src.live.executor import (
    StrategyExecutor,
    _assemble_exit_fill_price,
    _exit_fill_qty,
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


def _row(price, quantity=None):
    return SimpleNamespace(price=price, quantity=quantity)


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


def test_exit_fill_qty_parsing():
    assert _exit_fill_qty(_row(100.0, 2)) == 2
    assert _exit_fill_qty(_row(100.0, -2)) == 2  # abs
    assert _exit_fill_qty(_row(100.0, None)) is None
    assert _exit_fill_qty(_row(100.0, 0)) is None
    assert _exit_fill_qty(_row(100.0, "bad")) is None
