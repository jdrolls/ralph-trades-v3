"""Issue #453 — real exit fill price for bracketless closes.

`StrategyExecutor._lookup_broker_exit_fill_price` returns the broker's REAL exit
fill price (`nt_executions.price`) for a just-closed position, so the poll-based
close path uses the actual fill instead of the IBKR 1-min bar close. The bar
close can sit many points from the fill on volatile/high-point instruments
(GC: a 27pt intrabar gap x $100/pt = a $2,680 phantom loss that tripped the
global daily-loss limit and halted the 2026-06-02 session).

These tests pin the branches of the helper's logic:
  - matching execution        -> returns float(price)
  - no matching execution     -> returns 0.0 (caller falls back to bracket/bar-close)
  - missing account / flat     -> returns 0.0 without querying (safe fallback)

The 0.0 fallback preserves prior behavior when no broker execution is matched,
so the change can only improve fidelity, never block a close.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.live.executor import StrategyExecutor


def _executor():
    # The helper uses only module-level get_db() + log; no instance state.
    return StrategyExecutor.__new__(StrategyExecutor)


def _patched_db(fetchone_return):
    """get_db() replacement whose db.execute().fetchone() returns the given value."""
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = fetchone_return
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm


def test_returns_real_exit_fill_price_when_matched():
    ex = _executor()
    # Short position (qty=-1) closes with a Long-side fill at 4512.2 — the real
    # cover, NOT the 4538.0 bar close that produced the phantom.
    with patch("src.live.executor.get_db", return_value=_patched_db(SimpleNamespace(price=4512.2))):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", -1)
    assert out == 4512.2


def test_returns_zero_when_no_matching_execution():
    ex = _executor()
    with patch("src.live.executor.get_db", return_value=_patched_db(None)):
        out = ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 1)
    assert out == 0.0


def test_returns_zero_without_querying_when_account_missing_or_flat():
    ex = _executor()
    # Must short-circuit before touching get_db() — no patch needed.
    assert ex._lookup_broker_exit_fill_price("", "GC", -1) == 0.0
    assert ex._lookup_broker_exit_fill_price("SimCT-Apex3", "GC", 0) == 0.0
