"""
Tests for scripts/link_roundtrip_fills.py (issue #505).

Pure-logic tests on plan_links_for_position + helpers — no DB, pollution-immune by
construction (no pandas / src.config imports).
"""

import os
import sys
import importlib.util
from datetime import datetime

import pytest


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "link_roundtrip_fills.py")
_spec = importlib.util.spec_from_file_location("link_roundtrip_fills_under_test", _MOD_PATH)
lk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lk)


O = datetime(2026, 6, 3, 16, 51, 5)   # opened_at
C = datetime(2026, 6, 3, 16, 53, 8)   # closed_at


def _pos(qty):
    return {"quantity": qty, "opened_at": O, "closed_at": C}


def _cand(cid, side, ts):
    return {"id": cid, "side": side, "nt_time": ts}


def test_norm_side_axis():
    assert lk._norm_side("Long") == "buy"
    assert lk._norm_side("Short") == "sell"
    assert lk._norm_side("Buy") == "buy"
    assert lk._norm_side("Sell") == "sell"
    assert lk._norm_side(None) == ""


def test_missing_close_leg_links_opposite_candidate():
    # Short position: entry leg "Short" already linked; the missing close leg is a "Long"
    # (buy-to-close) fill near closed_at. It should be linked.
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cand(6669, "Long", C)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == [6669]
    assert 6669 in consumed


def test_missing_open_leg_links_opposite_candidate():
    # Short position: only the close leg "Long" linked; missing open leg is a "Short" near
    # opened_at (this is the literal #505 position-3158 shape).
    consumed = set()
    linked = [{"side": "Long"}]
    cands = [_cand(6660, "Short", O)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == [6660]


def test_both_legs_present_links_nothing():
    consumed = set()
    linked = [{"side": "Short"}, {"side": "Long"}]
    cands = [_cand(999, "Long", C), _cand(998, "Short", O)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == []


def test_no_candidate_skips_no_link():
    consumed = set()
    linked = [{"side": "Short"}]      # missing the buy/close leg
    cands = [_cand(1, "Short", O)]    # only a same-side (sell) candidate -> no match
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == []


def test_consumed_fill_not_reused_across_positions():
    # One candidate, two positions each missing the same-side leg: only the first claims it.
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cand(42, "Long", C)]
    first = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    second = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert first == [42]
    assert second == []   # already consumed


def test_picks_nearest_in_time_candidate():
    # Two valid close-leg candidates; the one nearest closed_at wins.
    consumed = set()
    linked = [{"side": "Short"}]
    near = _cand(2, "Long", datetime(2026, 6, 3, 16, 53, 9))   # 1s after close
    far = _cand(3, "Long", datetime(2026, 6, 3, 16, 55, 0))    # ~2min after close
    out = lk.plan_links_for_position(_pos(-1), linked, [far, near], consumed)
    assert out == [2]


def test_far_candidate_beyond_max_delta_rejected():
    # Neighbor cross-link guard (PR #506 review): the only candidate sits >MAX_LEG_DELTA_SECS
    # from the leg's expected time (a likely neighbor-round-trip fill) -> NOT linked (the
    # round-trip stays uncomputable -> DEFER, never a wrong-fill link).
    from datetime import timedelta
    consumed = set()
    linked = [{"side": "Short"}]  # missing close leg (buy/Long), expected near C
    far_ts = C + timedelta(seconds=lk.MAX_LEG_DELTA_SECS + 60)
    out = lk.plan_links_for_position(_pos(-1), linked, [_cand(99, "Long", far_ts)], consumed)
    assert out == []
    assert 99 not in consumed


def test_candidate_within_max_delta_accepted():
    from datetime import timedelta
    consumed = set()
    linked = [{"side": "Short"}]
    near_ts = C + timedelta(seconds=lk.MAX_LEG_DELTA_SECS - 10)
    out = lk.plan_links_for_position(_pos(-1), linked, [_cand(77, "Long", near_ts)], consumed)
    assert out == [77]


def test_zero_quantity_position_links_nothing():
    consumed = set()
    out = lk.plan_links_for_position(_pos(0), [{"side": "Long"}], [_cand(1, "Short", O)], consumed)
    assert out == []


def test_long_position_legs():
    # Long position: open leg = buy (Long), close leg = sell (Short).
    consumed = set()
    linked = [{"side": "Long"}]                 # entry present
    cands = [_cand(7, "Short", C)]              # missing exit (sell/Short)
    out = lk.plan_links_for_position(_pos(1), linked, cands, consumed)
    assert out == [7]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
