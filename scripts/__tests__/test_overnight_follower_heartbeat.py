#!/usr/bin/env python3
"""Unit tests for the pure helpers of overnight_follower_heartbeat.py (#645 E1).

Covers ONLY the DB-free pure core (side normalization, per-follower propagation
pairing, stale-vs-pending, malformed fail-closed, consume-once, findings shape)
so the suite runs on a depless py3.x — SQLAlchemy/get_db are lazy-imported inside
the module's DB helpers, never at import time.

Run:  python3 scripts/__tests__/test_overnight_follower_heartbeat.py
      (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import overnight_follower_heartbeat as m  # noqa: E402

MAX_LAG = 600.0  # 10 minutes in seconds
NOW = datetime(2026, 6, 16, 20, 0, 0, tzinfo=timezone.utc)


def _t(mins_ago: float) -> datetime:
    from datetime import timedelta
    return NOW - timedelta(minutes=mins_ago)


def _fill(account, side, qty, mins_ago):
    return m.Fill(account=account, side=side, quantity=qty, nt_time=_t(mins_ago))


# --------------------------------------------------------------------------- #
# normalize_side
# --------------------------------------------------------------------------- #

def test_normalize_side():
    assert m.normalize_side("Long") == "long"
    assert m.normalize_side("Short") == "short"
    assert m.normalize_side(" buy ") == "long"
    assert m.normalize_side("SELL") == "short"
    # Unknown / empty / None -> None (unverifiable, never coerced).
    for bad in (None, "", "  ", "flat", "xyz"):
        assert m.normalize_side(bad) is None, f"{bad!r} should normalize to None"


def test_fill_is_malformed():
    assert not _fill("SimCT-X", "Long", 1, 5).is_malformed
    assert _fill("SimCT-X", None, 1, 5).is_malformed       # no side
    assert _fill("SimCT-X", "Long", None, 5).is_malformed  # no qty
    assert m.Fill("SimCT-X", "Long", 1, None).is_malformed  # no time
    assert _fill("SimCT-X", "garbage", 1, 5).is_malformed  # unknown side


# --------------------------------------------------------------------------- #
# evaluate_follower_propagation
# --------------------------------------------------------------------------- #

def test_isc4_matched_within_lag_is_ok():
    """A master fill mirrored by a same-side follower fill within max-lag -> OK."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30)]      # 30 min ago
    follower = [_fill("PAAPEX", "Long", 1, 29.9)]        # ~same time
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 1 and not v.stale and v.pending == 0


def test_isc3_unmatched_old_is_stale():
    """A master fill OLDER than max-lag with no echo -> STALE (page)."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30)]      # 30 min > 10 min lag
    v = m.evaluate_follower_propagation(master, [], "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and len(v.stale) == 1 and v.pending == 0


def test_isc5_unmatched_young_is_pending_not_stale():
    """A master fill YOUNGER than max-lag with no echo yet -> PENDING (no page)."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 3)]       # 3 min < 10 min lag
    v = m.evaluate_follower_propagation(master, [], "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and not v.stale and v.pending == 1


def test_wrong_side_echo_does_not_match():
    """A follower fill of the WRONG side does not satisfy propagation -> stale."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30)]
    follower = [_fill("PAAPEX", "Short", 1, 30)]          # wrong side
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and len(v.stale) == 1


def test_echo_outside_lag_does_not_match():
    """A follower fill same-side but beyond max-lag is not an echo."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30)]
    follower = [_fill("PAAPEX", "Long", 1, 18)]           # 12 min apart > 10 min lag
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and len(v.stale) == 1


def test_isc8_consume_once():
    """Two master fills need TWO distinct follower echoes — one echo can't cover both."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30), _fill("SimCT-Apex-2", "Long", 1, 30)]
    follower = [_fill("PAAPEX", "Long", 1, 30)]           # only ONE echo
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 1 and len(v.stale) == 1           # second master fill stale


def test_isc8_two_echoes_cover_two():
    master = [_fill("SimCT-Apex-2", "Long", 1, 30), _fill("SimCT-Apex-2", "Long", 1, 30)]
    follower = [_fill("PAAPEX", "Long", 1, 30), _fill("PAAPEX", "Long", 1, 30)]
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 2 and not v.stale


def test_qty_mismatch_still_matches():
    """Partial fills: qty is NOT a hard match criterion (Copier may split). A
    same-side echo within lag counts as propagation regardless of qty."""
    master = [_fill("SimCT-Apex-2", "Long", 2, 30)]
    follower = [_fill("PAAPEX", "Long", 1, 30)]           # partial
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 1 and not v.stale


def test_malformed_follower_not_usable_as_echo():
    """A malformed follower fill cannot satisfy a master fill (fail-closed)."""
    master = [_fill("SimCT-Apex-2", "Long", 1, 30)]
    follower = [_fill("PAAPEX", None, 1, 30)]             # malformed
    v = m.evaluate_follower_propagation(master, follower, "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and len(v.stale) == 1


def test_malformed_master_skipped_in_pairing():
    """A malformed master fill is skipped by the matcher (caller surfaces it)."""
    master = [_fill("SimCT-Apex-2", None, 1, 30)]         # malformed
    v = m.evaluate_follower_propagation(master, [], "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 0 and not v.stale and v.pending == 0


# --------------------------------------------------------------------------- #
# SeatVerdict.findings
# --------------------------------------------------------------------------- #

def test_isc6_malformed_master_is_a_finding():
    """A malformed master fill -> MALFORMED_FILL finding (fail-closed, not dropped)."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex-3", followers=["APEX"])
    sv.malformed_master = [_fill("SimCT-Apex-3", None, 1, 30)]
    types = [f[0] for f in sv.findings]
    assert "MALFORMED_FILL" in types


def test_findings_stale_surfaces_per_follower():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex-3", followers=["APEX"])
    fv = m.FollowerVerdict(follower="APEX")
    fv.stale = [_fill("SimCT-Apex-3", "Long", 1, 30)]
    sv.per_follower = [fv]
    findings = sv.findings
    assert len(findings) == 1 and findings[0][0] == "STALE_PROPAGATION" and findings[0][1] == "APEX"


def test_clean_seat_no_findings():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex-3", followers=["APEX"])
    fv = m.FollowerVerdict(follower="APEX", matched=3)
    sv.per_follower = [fv]
    assert sv.findings == []


def test_naive_timestamps_treated_as_utc():
    """A naive nt_time is treated as UTC (defensive) and still pairs/ages correctly."""
    from datetime import timedelta
    naive_master = m.Fill("SimCT-Apex-2", "Long", 1, (NOW - timedelta(minutes=30)).replace(tzinfo=None))
    naive_follower = m.Fill("PAAPEX", "Long", 1, (NOW - timedelta(minutes=30)).replace(tzinfo=None))
    v = m.evaluate_follower_propagation([naive_master], [naive_follower], "PAAPEX", NOW, MAX_LAG)
    assert v.matched == 1 and not v.stale


# --------------------------------------------------------------------------- #
# Standalone runner (mirrors sibling tests; also pytest-collectable).
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for fn in fns:
        try:
            fn()
            passed += 1
            print(f"PASS {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {fn.__name__}: {e!r}")
    print(f"\n{passed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
