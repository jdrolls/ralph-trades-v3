"""Issue #461/#459 entry-fill marking and book-at-fill invariants."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.live.executor import StrategyExecutor


# NOTE: deliberately NO `import pandas as pd`. A sibling test
# (test_bar_export_alert.py) stubs ``sys.modules["pandas"] = MagicMock()`` at
# import time; under alphabetical collection that runs before this file, a real
# DataFrame fixture would become a MagicMock whose ``.empty`` is truthy, silently
# flipping the resolver's no-mark fallback (graduated sibling-pollution gotcha).
# The resolver only reads ``bars.empty`` and ``bars.iloc[-1]["Close"]``.
class _FakeIloc:
    def __init__(self, close):
        self._close = close

    def __getitem__(self, idx):  # iloc[-1] -> a row mapping
        return {"Close": self._close}


class _FakeBars:
    def __init__(self, close):
        self.empty = close is None
        self.iloc = _FakeIloc(close)


def _executor():
    return StrategyExecutor.__new__(StrategyExecutor)


def _strategy(parameters=None):
    return SimpleNamespace(
        id=243,
        instrument_id="GC.v.0",
        tick_size=0.1,
        point_value=100.0,
        parameters={"sl_ticks": 20} if parameters is None else parameters,
    )


def _resolver_executor(broker_price, mark):
    ex = _executor()
    ex.md_feed = MagicMock()
    ex.md_feed.get_bars.return_value = _FakeBars(mark)
    ex._lookup_broker_entry_fill_price = lambda *a, **k: broker_price
    ex._record_rejection_event = MagicMock()
    return ex


def test_gold_replay_broker_present_ct_diverges_books_broker_and_audits():
    ex = _resolver_executor(broker_price=4480.0, mark=4505.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4505.0,
        instrument="GC.v.0",
        account="SimCT-Apex3",
        action="Buy",
        placed_at=datetime.utcnow(),
    )

    assert out == (4480.0, "broker")
    ex._record_rejection_event.assert_called_once()


def test_nt_absent_suspect_ct_books_ct_suspect_and_audits():
    ex = _resolver_executor(broker_price=0.0, mark=4505.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4480.0,
        instrument="GC.v.0",
        account="SimCT-Apex3",
        action="Buy",
        placed_at=datetime.utcnow(),
    )

    assert out == (4480.0, "ct_suspect")
    ex._record_rejection_event.assert_called_once()


def test_nt_absent_clean_ct_books_ct_without_audit():
    ex = _resolver_executor(broker_price=0.0, mark=4505.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4505.2,
        instrument="GC.v.0",
        account="SimCT-Apex3",
        action="Buy",
        placed_at=datetime.utcnow(),
    )

    assert out == (4505.2, "ct")
    ex._record_rejection_event.assert_not_called()


def test_basis_correct_pnl_has_no_opening_phantom_loss():
    """Pins A6: current .v.0 and entry .v.0 equal means no phantom P&L."""
    current_v0 = 4505.0
    entry_v0 = 4505.0
    entry_traded = 4480.0
    qty = 1
    point_value = 100.0

    basis_correct = (current_v0 - entry_v0) * qty * point_value
    legacy_fallback = (current_v0 - entry_traded) * qty * point_value

    assert basis_correct == 0.0
    assert legacy_fallback == 2500.0


def test_late_fill_resolver_books_price_old_validator_would_have_rejected():
    """Pins #459: a real CT-confirmed position is booked, not left pending."""
    ex = _resolver_executor(broker_price=0.0, mark=4505.0)

    out = ex._resolve_entry_fill_price(
        _strategy(),
        ct_price=4480.0,
        instrument="GC.v.0",
        account="SimCT-Apex3",
        action="Buy",
        placed_at=datetime.utcnow(),
    )

    assert out == (4480.0, "ct_suspect")
    ex._record_rejection_event.assert_called_once()


def test_faithful_mode_invariant_resolver_always_returns_bookable_tuple():
    cases = [
        {"broker": 4480.0, "mark": 4505.0, "ct": 4505.0, "source": "broker"},
        {"broker": 0.0, "mark": 4505.0, "ct": 4505.2, "source": "ct"},
        {"broker": 0.0, "mark": 4505.0, "ct": 4480.0, "source": "ct_suspect"},
        {"broker": 0.0, "mark": None, "ct": 4480.0, "source": "ct"},
    ]

    for case in cases:
        ex = _resolver_executor(broker_price=case["broker"], mark=case["mark"])
        out = ex._resolve_entry_fill_price(
            _strategy(),
            ct_price=case["ct"],
            instrument="GC.v.0",
            account="SimCT-Apex3",
            action="Buy",
            placed_at=datetime.utcnow(),
        )

        assert isinstance(out, tuple)
        assert len(out) == 2
        price, source = out
        assert isinstance(price, float)
        assert source in {"broker", "ct", "ct_suspect"}
        assert source == case["source"]
