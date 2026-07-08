"""
Pure tests for scripts/archetype_verify.py.

These tests load the standalone script directly and avoid DB, pandas, numpy, and
sqlalchemy imports by exercising only pure functions.
"""

import os
import re
import importlib.util


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "archetype_verify.py")
_spec = importlib.util.spec_from_file_location("archetype_verify_under_test", _MOD_PATH)
av = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(av)


def _contributors(matched_each=10, t1_each=10, t0_each=0, regimes_each=1, count=3,
                  execution_status="execution_verified"):
    return [
        {
            "seat_id": i + 1,
            "matched": matched_each,
            "t0": t0_each,
            "t1": t1_each,
            "t2": max(matched_each - t1_each - t0_each, 0),
            "regimes": regimes_each,
            "execution_status": execution_status,
        }
        for i in range(count)
    ]


def _seat(**overrides):
    seat = {
        "execution_status": "verifying",
        "edge_status": "edge_validated",
        "matched": 5,
        "t0": 0,
        "t1": 5,
    }
    seat.update(overrides)
    return seat


class _BadStr:
    def __str__(self):
        raise RuntimeError("bad str")


def test_instrument_root_branches():
    assert av.instrument_root("MNQ.v.0") == "MNQ"
    assert av.instrument_root("") == "UNKNOWN"
    assert av.instrument_root(_BadStr()) == "UNKNOWN"


def test_contract_scale_branches():
    assert av.contract_scale(0.5) == "micro"
    assert av.contract_scale(1.0) == "standard"
    assert av.contract_scale(None) == "standard"


def test_entry_mechanic_class_branches():
    assert av.entry_mechanic_class("anything", "aggressive") == "limit_scalp"
    assert av.entry_mechanic_class("donchian", "standard") == "stop_breakout"
    assert av.entry_mechanic_class("bb_squeeze", "standard") == "limit_revert"
    assert av.entry_mechanic_class("custom_alpha", "standard") == "type:custom_alpha"
    assert av.entry_mechanic_class(_BadStr(), "standard") == "type:unknown"


def test_bracket_band_branches():
    assert av.bracket_band(None) == "unknown"
    assert av.bracket_band(8) == "tight"
    assert av.bracket_band(30) == "mid"
    assert av.bracket_band(80) == "wide"


def test_derive_archetype_key_same_axes_same_key_and_band_changes_key():
    key1 = av.derive_archetype_key("MNQ.v.0", 0.5, "orb", "standard", 16)
    key2 = av.derive_archetype_key("MNQ.v.0", 0.5, "orb", "standard", 12)
    key3 = av.derive_archetype_key("MNQ.v.0", 0.5, "orb", "standard", 30)
    assert key1 == key2
    assert key1 != key3


def test_timeframe_class_known_buckets():
    assert av.timeframe_class("1m") == "scalp"
    assert av.timeframe_class("2m") == "scalp"
    assert av.timeframe_class("3m") == "scalp"
    assert av.timeframe_class("5m") == "intraday_fast"
    assert av.timeframe_class("10m") == "intraday_fast"
    assert av.timeframe_class("15m") == "intraday_fast"
    assert av.timeframe_class("30m") == "intraday_slow"
    assert av.timeframe_class("1h") == "intraday_slow"
    assert av.timeframe_class("2h") == "intraday_slow"
    assert av.timeframe_class("4h") == "swing"
    assert av.timeframe_class("1d") == "swing"
    assert av.timeframe_class("1D") == "swing"
    assert av.timeframe_class("240m") == "swing"


def test_timeframe_class_invalid_inputs_are_unknown():
    assert av.timeframe_class(None) == "unknown"
    assert av.timeframe_class("") == "unknown"
    assert av.timeframe_class("daily") == "unknown"
    assert av.timeframe_class("0m") == "unknown"
    assert av.timeframe_class([]) == "unknown"
    assert av.timeframe_class(_BadStr()) == "unknown"


def test_session_window_class_known_unscored_and_other():
    for session in ("RTH", "NY_EXT", "LONDON", "OVERLAP", "ASIA", "GLOBEX"):
        assert av.session_window_class(session.lower()) == session
    assert av.session_window_class(None) == "unscored"
    assert av.session_window_class("") == "unscored"
    assert av.session_window_class("CUSTOM") == "other"
    assert av.session_window_class(_BadStr()) == "unscored"


def test_derive_planning_key_adds_timeframe_and_session_segments():
    key = av.derive_planning_key("MNQ.v.0", 0.5, "orb", "standard", 16, "5m", "RTH")
    assert key == "MNQ|micro|stop_breakout|tight|intraday_fast|RTH"
    assert len(key.split("|")) == 6


def test_derive_planning_key_fallback_never_raises(monkeypatch):
    monkeypatch.setattr(av, "instrument_root", lambda _value: (_ for _ in ()).throw(RuntimeError("boom")))
    assert (
        av.derive_planning_key("MNQ.v.0", 0.5, "orb", "standard", 16, "5m", "RTH")
        == "UNKNOWN|standard|type:unknown|unknown|unknown|unscored"
    )


def test_derive_planning_key_timeframe_and_session_are_load_bearing():
    base = av.derive_planning_key("MNQ.v.0", 0.5, "orb", "standard", 16, "5m", "RTH")
    slow = av.derive_planning_key("MNQ.v.0", 0.5, "orb", "standard", 16, "30m", "RTH")
    asia = av.derive_planning_key("MNQ.v.0", 0.5, "orb", "standard", 16, "5m", "ASIA")
    assert base != slow
    assert base != asia


def test_pool_archetype_evidence_clears_floor_verified_and_regimes_max_not_sum():
    # regimes pool by MAX not SUM: 3 contributors each covering 2 regimes -> pooled 2 (not 6),
    # which also clears the #835-restored floor of 2 (ARCHETYPE_MIN_REGIMES mirrors execution_verify).
    pooled = av.pool_archetype_evidence(_contributors(matched_each=7, t1_each=7, regimes_each=2, count=3))
    assert pooled["status"] == "archetype_verified", pooled["reason"]
    assert pooled["pooled_matched"] == 21
    assert pooled["distinct_seats"] == 3
    assert pooled["pooled_regimes"] == 2   # max(2,2,2)=2, NOT sum 6
    assert pooled["verified_seats"] == 3


def test_pool_archetype_evidence_less_than_20_matched_unverified():
    pooled = av.pool_archetype_evidence(_contributors(matched_each=6, t1_each=6, count=3))
    assert pooled["status"] == "archetype_unverified"
    assert "pooled matched" in pooled["reason"]


def test_pool_archetype_evidence_only_two_distinct_seats_unverified():
    pooled = av.pool_archetype_evidence(_contributors(matched_each=10, t1_each=10, count=2))
    assert pooled["status"] == "archetype_unverified"
    assert "distinct seats" in pooled["reason"]


def test_pool_archetype_evidence_t0_fatal_hides_in_pool_unverified():
    contributors = _contributors(matched_each=7, t1_each=7, count=3)
    contributors[1]["t0"] = 1
    pooled = av.pool_archetype_evidence(contributors)
    assert pooled["status"] == "archetype_unverified"
    assert "every contributor t0==0" in pooled["reason"]


def test_pool_archetype_evidence_fewer_than_three_verified_unverified():
    # All other floors clear (>=20 matched, 3 distinct seats, regimes, t0==0); only
    # 2 of 3 contributors carry the persisted 'execution_verified' verdict, so the
    # #736 verified-seats floor (>=3) is the sole failing check.
    contributors = _contributors(matched_each=10, t1_each=10, t0_each=0, count=3)
    contributors[2]["execution_status"] = "verifying"
    pooled = av.pool_archetype_evidence(contributors)
    assert pooled["status"] == "archetype_unverified"
    assert "verified seats" in pooled["reason"]
    assert pooled["verified_seats"] == 2


def test_pool_archetype_evidence_low_t1_rate_still_verified_when_three_verified():
    # #736 demotion proof: a low pooled_t1_rate (~0.5) no longer blocks verification
    # once 3 contributors are execution_verified; t1_rate is recorded as a diagnostic only.
    pooled = av.pool_archetype_evidence(
        _contributors(matched_each=10, t1_each=5, t0_each=0, regimes_each=2, count=3))
    assert pooled["status"] == "archetype_verified", pooled["reason"]
    assert pooled["pooled_t1_rate"] == 0.5
    assert pooled["verified_seats"] == 3


def test_decide_inheritance_full_pass():
    status, reason = av.decide_inheritance(_seat(), "archetype_verified", False)
    assert status == "inherit_execution_verified"
    assert "would inherit" in reason


def test_decide_inheritance_own_t0_blocks_first():
    status, reason = av.decide_inheritance(_seat(t0=1, edge_status="not_validated"), "archetype_verified", True)
    assert status == "not_inherited"
    assert reason == "per-seat t0>0 fatal — never waived"


def test_decide_inheritance_gold_no_longer_blocks():
    status, reason = av.decide_inheritance(_seat(), "archetype_verified", True)
    assert status == "inherit_execution_verified"
    assert "would inherit" in reason


def test_decide_inheritance_gold_matches_non_gold_verdict():
    pooled = av.pool_archetype_evidence(
        _contributors(matched_each=7, t1_each=7, t0_each=0, regimes_each=2, count=3))
    assert pooled["status"] == "archetype_verified"
    seat = _seat(matched=5, t0=0, t1=5)
    gold_status, gold_reason = av.decide_inheritance(seat, pooled["status"], True)
    non_gold_status, non_gold_reason = av.decide_inheritance(seat, pooled["status"], False)
    assert (gold_status, gold_reason) == (non_gold_status, non_gold_reason)
    assert gold_status == "inherit_execution_verified"
    assert "would inherit" in gold_reason


def test_decide_inheritance_archetype_unverified_blocks():
    status, reason = av.decide_inheritance(_seat(), "archetype_unverified", False)
    assert status == "not_inherited"
    assert reason == "archetype not verified"


def test_decide_inheritance_edge_status_blocks():
    status, reason = av.decide_inheritance(_seat(edge_status="pending"), "archetype_verified", False)
    assert status == "not_inherited"
    assert reason == "seat winner not edge_validated"


def test_decide_inheritance_execution_status_blocks():
    status, reason = av.decide_inheritance(_seat(execution_status="execution_verified"), "archetype_verified", False)
    assert status == "not_inherited"
    assert "not an inheritance candidate" in reason


def test_decide_inheritance_own_matched_below_floor_pending():
    status, reason = av.decide_inheritance(_seat(matched=4, t1=4), "archetype_verified", False)
    assert status == "inherit_pending"
    assert "own matched 4 < 5" in reason


def test_decide_inheritance_own_t1_rate_below_floor_pending():
    status, reason = av.decide_inheritance(_seat(matched=5, t1=4), "archetype_verified", False)
    assert status == "inherit_pending"
    assert "own t1_rate 0.800 < 0.9" in reason


def test_shadow_safety_master_off_and_no_execution_status_update_pattern():
    assert av.INHERITANCE_ENABLED is False
    with open(_MOD_PATH) as f:
        source = f.read()
    assert re.search(r"UPDATE\s+live_strategies\s+SET\s+execution_status", source) is None


def test_should_alarm_on_skips_escalation_logic():
    # mass-skip -> alarm; below-threshold -> no alarm; zero-loaded -> no alarm; bad input -> alarm.
    assert av.should_alarm_on_skips(10, 10) is True
    assert av.should_alarm_on_skips(10, 5) is True       # exactly at 0.5 threshold
    assert av.should_alarm_on_skips(10, 4) is False      # 0.4 < 0.5
    assert av.should_alarm_on_skips(0, 0) is False       # empty cohort is a WARN, not an alarm
    assert av.should_alarm_on_skips("x", 1) is True      # uncomputable -> fail-safe alarm


def test_pool_t0_checked_over_all_contributors_not_just_eligible():
    # A contributor with t0>0 but matched==0 (dropped from `eligible`) must STILL block the
    # pooled verdict — "no fatal hides in a pooled average" cannot depend on the matched>0 filter.
    contribs = [
        {"seat_id": 1, "matched": 10, "t1": 10, "t0": 0, "regimes": 1},
        {"seat_id": 2, "matched": 10, "t1": 10, "t0": 0, "regimes": 1},
        {"seat_id": 3, "matched": 10, "t1": 10, "t0": 0, "regimes": 1},
        {"seat_id": 4, "matched": 0, "t1": 0, "t0": 1, "regimes": 0},  # fatal, zero matched
    ]
    pooled = av.pool_archetype_evidence(contribs)
    assert pooled["every_contributor_t0_zero"] is False
    assert pooled["status"] == "archetype_unverified"


def test_decide_inheritance_none_matched_no_crash():
    # own matched None -> coerced to 0 -> inherit_pending, never a ZeroDivision crash.
    status, reason = av.decide_inheritance(_seat(matched=None, t1=None), "archetype_verified", False)
    assert status == "inherit_pending"
    assert "own matched 0 < 5" in reason
