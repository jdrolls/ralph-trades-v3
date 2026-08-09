"""Focused execution-verify regression coverage for the current fill models.

The entry lag model was removed in #1359. These tests retain the boundary contracts that
remain live: raw ENTRY scoring, evidence-backed EXIT anchoring, and the next-bar semantic
tripwire.
"""
import datetime
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "execution_verify.py")
_spec = importlib.util.spec_from_file_location("execution_verify_under_test", _MOD_PATH)
xv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(xv)


def _pair(action, bt_entry, live_entry, bt_exit, live_exit, exit_model):
    return {
        "bt_trade": {
            "action": action,
            "size": 1,
            "entry_price": bt_entry,
            "exit_price": bt_exit,
            "entry_time_s": 1000.0,
        },
        "live_trade": {
            "action": action,
            "size": 1,
            "entry_price": live_entry,
            "exit_price": live_exit,
            "opened_at_s": 1005.0,
            "exit_model": exit_model,
        },
    }


def _accumulate(pairs):
    return xv.accumulate_window(
        sessions=[{
            "session_date": datetime.date(2026, 7, 15),
            "pairs": pairs,
            "unmatched_bt": 0,
            "unmatched_live": 0,
            "session_bars": [100.0, 101.0],
        }],
        band_ticks=8,
        tick_size=0.25,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=len(pairs),
    )


def test_entry_delta_is_raw_even_when_entry_drift_is_nonzero():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
    ]
    acc = _accumulate(pairs)
    assert acc["median_entry_fill_delta_ticks"] == acc["median_entry_fill_delta_ticks_raw"] == 10.0


def test_bracket_exit_is_anchored_without_an_entry_model_flag():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, "bracket"),
    ]
    acc = _accumulate(pairs)
    assert acc["exit_model_selected"] == "bracket"
    assert acc["median_exit_fill_delta_ticks_raw"] == -10.0
    assert acc["median_exit_fill_delta_ticks_adj"] == 0.0
    assert acc["median_exit_fill_delta_ticks"] == 0.0


def test_unresolved_exit_identity_fails_closed_to_absolute_reference():
    pairs = [
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, None),
        _pair("Buy", 100.0, 102.5, 110.0, 112.5, None),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, None),
        _pair("Sell", 100.0, 97.5, 90.0, 87.5, None),
    ]
    acc = _accumulate(pairs)
    assert acc["exit_model_selected"] == "absolute"
    assert acc["median_exit_fill_delta_ticks"] == acc["median_exit_fill_delta_ticks_raw"]


@pytest.mark.parametrize("params", [None, {}, {"base_timeframe": "5m"}])
def test_backtest_semantic_tripwire_seam_is_next_bar_open(params):
    assert xv._backtest_entry_semantic("trend_mtf", params) == xv.BT_ENTRY_NEXT_BAR_OPEN


# ═══════════════════════════════════════════════════════════════════════════════
# #1517 — the producer persists regime LABEL IDENTITIES, not just the cardinality
# ═══════════════════════════════════════════════════════════════════════════════


class _RecordingDb:
    """Captures the UPDATE statements _persist issues, mimicking rowcount==1."""

    class _Result:
        rowcount = 1

    def __init__(self):
        self.calls = []

    def execute(self, statement, params=None):
        self.calls.append((str(statement), params or {}))
        return self._Result()


def test_regime_label_codec_is_canonical_and_closed_set():
    assert xv.encode_regime_labels({"trend", "chop", "trend"}) == "chop,trend"
    assert xv.encode_regime_labels(["low_vol"]) == "low_vol"
    # A label outside the closed set is a producer bug, not evidence — it must not persist.
    assert xv.encode_regime_labels(["news"]) is None
    # Empty means "nothing classifiable", which must persist as SQL NULL rather than "",
    # so a consumer can never read an empty string as authoritative zero-regime evidence.
    assert xv.encode_regime_labels(set()) is None
    assert xv.decode_regime_labels("chop,news") == {"chop"}
    assert xv.decode_regime_labels(None) == set()
    assert set(xv.REGIME_LABELS) == {"chop", "high_vol", "low_vol", "trend"}


def test_classify_session_regime_only_ever_emits_closed_set_members():
    """Guards the codec's premise: an unexpected classifier literal would be silently dropped."""
    allowed = set(xv.REGIME_LABELS)
    samples = [
        [],                                   # degradation path
        [100.0],                              # too few bars
        [100.0, 100.0, 100.0],                # zero volatility
        [100.0, 100.5, 101.0, 101.8, 102.6],  # strong net move
        [100.0, 100.1, 99.9, 100.05, 99.95],  # oscillating
        [100.0, 130.0, 90.0, 140.0],          # violent
    ]
    for bars in samples:
        assert xv.classify_session_regime(bars) in allowed, bars
        assert xv.classify_session_regime(bars, [0.0001] * 40) in allowed, bars


def test_persist_writes_regime_labels_alongside_the_count():
    db = _RecordingDb()
    xv._persist(db, sid=7, current_status="verifying", verdict="execution_verified",
                t0=0, t1=10, t2=0, matched=10, unmatched_bt=0, unmatched_live=0,
                regimes=2, pnl_gap=0.0, fail_reason=None, dry_run=False,
                regime_labels="trend,low_vol")

    statement, params = db.calls[-1]
    assert "regime_buckets_seen=:rls" in statement
    assert params["r"] == 2
    # Re-canonicalized on the way out: the persisted form is always sorted and deduped,
    # so two callers passing the same set in different orders write the same bytes.
    assert params["rls"] == "low_vol,trend"


def test_persist_nulls_the_labels_when_the_recomputed_set_is_empty():
    """Stale labels must never outlive the count they belong to.

    regime_buckets_covered is overwritten unconditionally every run; if the labels were
    preserved on an empty recompute, a seat's union could exceed its own count — a phantom
    regime the evidence no longer supports.
    """
    db = _RecordingDb()
    xv._persist(db, sid=7, current_status="verifying", verdict="verifying",
                t0=0, t1=0, t2=0, matched=0, unmatched_bt=0, unmatched_live=0,
                regimes=0, pnl_gap=0.0, fail_reason="defer: no evidence", dry_run=False,
                regime_labels=None)

    _statement, params = db.calls[-1]
    assert params["r"] == 0
    assert params["rls"] is None


def test_persist_seat_result_forwards_labels_on_both_the_defer_and_normal_paths():
    class _Args:
        dry_run = False

    for reason, expect_status in (("defer: not enough evidence", "verifying"), ("ok", "execution_verified")):
        db = _RecordingDb()
        db.rollback = lambda: None
        xv.persist_seat_result(db, {
            "id": 11, "current_status": "verifying", "status": expect_status,
            "t0": 0, "t1": 10, "t2": 0, "matched": 10, "unmatched_bt": 0,
            "unmatched_live": 0, "regimes": 2, "pnl_gap": 0.0, "reason": reason,
            "regime_labels": "high_vol,chop",
        }, _Args())
        _statement, params = db.calls[-1]
        assert params["rls"] == "chop,high_vol", reason


def test_persisted_label_count_always_equals_the_persisted_regime_count():
    """The invariant every consumer relies on: len(labels) == regime_buckets_covered.

    Both are derived from the same `regimes_seen` set in _result, so a union can never
    exceed a seat's own recorded count for post-#1517 evidence.
    """
    for labels in ([], ["low_vol"], ["low_vol", "trend"], ["chop", "high_vol", "low_vol", "trend"]):
        seen = set(labels)
        encoded = xv.encode_regime_labels(seen)
        assert len(xv.decode_regime_labels(encoded)) == len(seen)
