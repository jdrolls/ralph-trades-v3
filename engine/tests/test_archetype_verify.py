"""
Pure tests for scripts/archetype_verify.py.

These tests load the standalone script directly and avoid DB, pandas, numpy, and
sqlalchemy imports by exercising only pure functions.
"""

import os
import re
import importlib.util

import pytest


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
        "regimes": 1,
        "t0": 0,
        "t1": 5,
    }
    seat.update(overrides)
    return seat


class _BadStr:
    def __str__(self):
        raise RuntimeError("bad str")


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _DemotionFakeDB:
    def __init__(self, row=None, raises=False):
        self.row = row
        self.raises = raises
        self.function_calls = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, stmt, params=None):
        if "demote_inherited_bench_strategy(" in str(stmt):
            self.function_calls.append(params)
            if self.raises:
                raise RuntimeError("simulated inherited-bench demotion failure")
            return _FakeResult(self.row)
        raise AssertionError(f"unexpected SQL: {stmt}")

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _PromotionFakeDB:
    def __init__(self, row=None, raises=False):
        self.row = row
        self.raises = raises
        self.function_calls = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, stmt, params=None):
        if "inherit_archetype_bench_strategy(" in str(stmt):
            self.function_calls.append(params)
            if self.raises:
                raise RuntimeError("simulated inheritance promotion failure")
            return _FakeResult(self.row)
        raise AssertionError(f"unexpected SQL: {stmt}")

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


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


def test_pool_archetype_evidence_inherited_descendants_do_not_anchor_source():
    contributors = _contributors(
        matched_each=10, t1_each=10, t0_each=0, regimes_each=2, count=3
    )
    for contributor in contributors:
        contributor["inherited_status"] = "inherited_from_archetype"
    pooled = av.pool_archetype_evidence(contributors)
    assert pooled["status"] == "archetype_unverified"
    assert pooled["verified_seats"] == 0
    assert "verified seats" in pooled["reason"]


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


def test_decide_inheritance_pending_waits_for_execution_verification():
    status, reason = av.decide_inheritance(
        _seat(execution_status="pending"), "archetype_verified", False
    )
    assert status == "inherit_pending"
    assert "has not entered execution verification" in reason


def test_decide_inheritance_own_matched_below_floor_pending():
    status, reason = av.decide_inheritance(_seat(matched=4, t1=4), "archetype_verified", False)
    assert status == "inherit_pending"
    assert "own matched 4 < 5" in reason


def test_decide_inheritance_own_t1_rate_is_diagnostic_not_gate():
    status, reason = av.decide_inheritance(_seat(matched=5, t1=4), "archetype_verified", False)
    assert status == "inherit_execution_verified"
    assert "archetype verified" in reason


def test_decide_inheritance_zero_regime_rejected_even_when_archetype_verified():
    status, reason = av.decide_inheritance(
        _seat(regimes=0), "archetype_verified", False
    )
    assert status == "inherit_pending"
    assert "regime floor" in reason


def test_decide_inheritance_regime_floor_independent_of_pooled():
    pooled = av.pool_archetype_evidence(
        _contributors(matched_each=7, t1_each=7, regimes_each=2, count=3)
    )
    assert pooled["status"] == "archetype_verified", pooled["reason"]
    status, reason = av.decide_inheritance(
        _seat(regimes=0), pooled["status"], False
    )
    assert status == "inherit_pending"
    assert "regime floor" in reason


def test_decide_demotion_t0_quarantines():
    status, reason = av.decide_demotion({"t0": 2, "pnl_gap": 0})
    assert status == "quarantined"
    assert "fatal fill-timing divergence" in reason


def test_decide_demotion_pnl_gap_breach_reverifies():
    status, reason = av.decide_demotion({"t0": 0, "pnl_gap": -100})
    assert status == "verifying"
    assert "P&L-gap breach" in reason


def test_decide_demotion_clean_no_action():
    status, reason = av.decide_demotion({"t0": 0, "pnl_gap": -1.0})
    assert status is None
    assert reason == "no divergence"


def test_decide_demotion_none_pnl_gap_safe():
    status, reason = av.decide_demotion({"t0": 0, "pnl_gap": None})
    assert status is None
    assert reason == "no divergence"


def test_apply_inherited_demotions_armed_calls_fn_scoped():
    db = _DemotionFakeDB(row=(417, True, "demoted to quarantined"))
    counts = av.apply_inherited_demotions(
        db,
        [{"id": 417, "winner_id": "winner-1", "t0_count": 2, "pnl_gap": 0}],
        dry_run=False,
        armed=True,
    )
    assert len(db.function_calls) == 1
    assert db.function_calls[0]["id"] == 417
    assert db.function_calls[0]["ts"] == "quarantined"
    assert counts["demoted"] == 1
    assert counts["write_failures"] == 0


def test_apply_inherited_demotions_observe_mode_no_writes():
    db = _DemotionFakeDB()
    counts = av.apply_inherited_demotions(
        db,
        [{"id": 418, "winner_id": "winner-2", "t0_count": 1, "pnl_gap": None}],
        dry_run=False,
        armed=False,
    )
    assert db.function_calls == []
    assert db.commits == 0
    assert counts["observed"] == 1


def test_apply_inherited_demotions_idempotent_second_call_skipped():
    db = _DemotionFakeDB(row=(419, False, "skipped: already demoted"))
    counts = av.apply_inherited_demotions(
        db,
        [{"id": 419, "winner_id": "winner-3", "t0_count": 0, "pnl_gap": -100}],
        dry_run=False,
        armed=True,
    )
    assert len(db.function_calls) == 1
    assert db.function_calls[0]["id"] == 419
    assert counts["skipped"] == 1
    assert counts["demoted"] == 0


def test_apply_inherited_demotions_write_failure_rolls_back():
    db = _DemotionFakeDB(raises=True)
    counts = av.apply_inherited_demotions(
        db,
        [{"id": 420, "winner_id": "winner-4", "t0_count": 3, "pnl_gap": None}],
        dry_run=False,
        armed=True,
    )
    assert db.rollbacks == 1
    assert counts["write_failures"] == 1


def test_apply_inherited_promotions_calls_guarded_function_for_exact_candidates():
    db = _PromotionFakeDB(row=(501, True, "inherited"))
    rows = [{
        "live_strategy_id": 501,
        "archetype_key": "MNQ|standard|stop_breakout|tight",
        "inherited_status": "inherit_execution_verified",
    }, {
        "live_strategy_id": 502,
        "archetype_key": "ES|standard|stop_breakout|tight",
        "inherited_status": "inherit_pending",
    }]
    counts = av.apply_inherited_promotions(db, rows, "2026-07-15", dry_run=False, armed=True)
    assert len(db.function_calls) == 1
    assert db.function_calls[0]["id"] == 501
    assert db.function_calls[0]["key"].startswith("MNQ|")
    assert counts["promoted"] == 1


def test_apply_inherited_promotions_kill_switch_observes_without_writing():
    db = _PromotionFakeDB()
    rows = [{
        "live_strategy_id": 503,
        "archetype_key": "MNQ|standard|stop_breakout|tight",
        "inherited_status": "inherit_execution_verified",
    }]
    counts = av.apply_inherited_promotions(db, rows, "2026-07-15", dry_run=False, armed=False)
    assert db.function_calls == []
    assert counts["observed"] == 1


def test_apply_inherited_promotions_write_failure_rolls_back_and_alarms():
    db = _PromotionFakeDB(raises=True)
    rows = [{
        "live_strategy_id": 504,
        "archetype_key": "MNQ|standard|stop_breakout|tight",
        "inherited_status": "inherit_execution_verified",
    }]
    counts = av.apply_inherited_promotions(db, rows, "2026-07-15", dry_run=False, armed=True)
    assert db.rollbacks == 1
    assert counts["write_failures"] == 1


def test_inherited_bench_demotion_sql_structure():
    migration_path = os.path.join(
        _HERE, "..", "..", "scripts", "migrate_2026-07-12_inherited_bench_demotion.sql"
    )
    with open(migration_path) as f:
        source = f.read()
    normalized = re.sub(r"\s+", " ", source)

    assert "demote_inherited_bench_strategy" in source
    assert "pg_advisory_xact_lock(1163218053)" in source
    assert "closed_at IS NULL" in source
    assert "execution_status = 'execution_verified'" in source
    assert "role = 'bench'" in source
    assert "p_target_status NOT IN ('verifying','quarantined')" in source
    assert "WHERE live_strategies.id = p_id " \
           "AND live_strategies.role = 'bench' " \
           "AND live_strategies.execution_status = 'execution_verified' " \
           "AND NOT EXISTS" in normalized
    assert source.upper().count("UPDATE LIVE_STRATEGIES") == 1
    assert "SET role" not in source
    assert "is_enabled =" not in source
    assert "(integer,text,text,text,integer,numeric,text)'::regprocedure" in source

    activation_path = os.path.join(
        _HERE, "..", "..", "scripts", "migrate_2026-07-15_activate_archetype_inheritance.sql"
    )
    with open(activation_path) as f:
        activation = f.read()
    assert "NEW.inherited_status := 'inheritance_revoked'" in activation


def test_inheritance_active_but_python_has_no_direct_execution_status_update():
    assert av.INHERITANCE_OPERATOR_AUTHORIZED is True
    assert av.INHERITANCE_ENABLED is True
    with open(_MOD_PATH) as f:
        source = f.read()
    assert re.search(r"UPDATE\s+live_strategies\s+SET\s+execution_status", source) is None
    assert "inherit_archetype_bench_strategy" in source
    assert "armed=True" in source  # safety demotions ignore the promotion kill switch
    assert "complete_snapshot = not scoped and loaded_seats > 0 and skipped == 0" in source

    migration_path = os.path.join(
        _HERE, "..", "..", "scripts", "migrate_2026-07-15_activate_archetype_inheritance.sql"
    )
    with open(migration_path) as f:
        migration = f.read()
    assert "FOR UPDATE" in migration
    assert "sv.winner_id = v_winner" in migration
    assert "ls.winner_id = v_winner" in migration
    assert "ls.archetype_key = p_archetype_key" in migration


def test_decide_demotion_revokes_when_source_archetype_loses_verification():
    status, reason = av.decide_demotion({
        "t0": 0, "pnl_gap": None, "archetype_status": "archetype_unverified"
    })
    assert status == "verifying"
    assert "no longer verified" in reason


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


def test_pool_archetype_evidence_takes_no_lifetime_regimes_floor():
    """#1095: the key-level lifetime regime floor is GONE and must stay gone.

    #1326 added `pool_archetype_evidence(contribs, lifetime_regimes=N)`, sourced from
    `MAX(archetype_shadow_verdicts.pooled_regimes)` — the very column this function's
    return value is written to. That made the floor a self-feeding ratchet: once a value
    was published it re-floored every later run regardless of the evidence, so neither
    #1516's recalibration nor #1517's measured-labels-only union could ever correct it
    down. The predecessor of this test asserted exactly that fail-open as intent.

    Pinned as a SIGNATURE check, not just a behaviour check: a future caller that passes
    a floor must fail loudly at the call site rather than silently re-arming the ratchet.
    """
    import inspect

    params = inspect.signature(av.pool_archetype_evidence).parameters
    assert list(params) == ["contributors"], (
        f"pool_archetype_evidence must derive pooled_regimes from contributor evidence "
        f"alone; got extra parameters {list(params)[1:]}"
    )

    contribs = _contributors(matched_each=10, regimes_each=1, count=3)
    pooled = av.pool_archetype_evidence(contribs)
    assert pooled["pooled_regimes"] == 1
    assert pooled["status"] == "archetype_unverified"

    with pytest.raises(TypeError):
        av.pool_archetype_evidence(contribs, lifetime_regimes=2)


def test_lifetime_evidence_loader_never_reimports_its_own_published_verdict():
    """#1095: the ratchet's source column must not be read back as an input.

    `pooled_regimes` is a DERIVED VERDICT this module publishes into
    archetype_shadow_verdicts. Selecting it back out closes a feedback loop in which the
    gate is satisfied by a number whose contributing evidence can no longer be inspected
    or invalidated. Per-seat `seat_regimes`/`seat_regime_labels` are measurements and stay.
    """
    with open(_MOD_PATH) as f:
        source = f.read()
    loader = source.split("def _load_lifetime_evidence")[1].split("\ndef ")[0]

    assert "sv.seat_regimes" in loader, "per-seat measured evidence must still be loaded"
    assert "sv.seat_regime_labels" in loader, "#1517 label sets must still be loaded"
    assert "sv.pooled_regimes" not in loader, (
        "_load_lifetime_evidence must not read back the pooled_regimes verdict it publishes "
        "(#1095 self-feeding ratchet)"
    )
    assert "run_pooled_regimes" not in source


def test_lifetime_evidence_returns_pair_evidence_without_a_key_level_floor():
    """#1095: rotated-out seats still donate (#1326 intent); no key-level floor survives."""

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

    key = "NQ|standard|stop_breakout|wide"

    class _Db:
        def execute(self, _stmt, _params=None):
            # One rotated-off pair: modest MEASURED per-seat evidence, but a historical
            # published pooled verdict of 4. Only the measurement may survive.
            return _Result([{
                "archetype_key": key,
                "live_strategy_id": 41,
                "winner_key": "w41",
                "fingerprint": None,
                "matched": 30, "t0": 0, "t1": 30, "t2": 0,
                "seat_regimes": 1,
                # The pre-fix loader aliased MAX(sv.pooled_regimes) AS run_pooled_regimes;
                # supplying it under that exact alias is what makes this a faithful
                # mutation check — against the pre-fix build the key-level floor comes
                # back as 4 off one seat that measured 1.
                "run_pooled_regimes": 4,
                "seat_regime_labels": "chop",
                "ever_verified": 1,
                "is_inherited": 0,
            }])

    class _Args:
        strategy_id = None

    lifetime = av._load_lifetime_evidence(_Db(), _Args)

    assert set(lifetime) == {key}
    entry = lifetime[key]
    assert "regimes" not in entry, "key-level lifetime regime floor must not be returned"
    assert len(entry["pairs"]) == 1

    pair = entry["pairs"][0]
    assert pair["matched"] == 30 and pair["regimes"] == 1
    assert pair["regime_labels"] == {"chop"}

    # End to end: the rotated-off pair's MEASURED breadth is credited, the published 4 is not.
    pooled = av.pool_archetype_evidence(
        av.merge_lifetime_contributors([], entry["pairs"])
    )
    assert pooled["pooled_regimes"] == 1, pooled["reason"]


def test_merge_lifetime_contributors_rotated_off_seat_keeps_credit():
    """#1326 a rotated-off verified seat remains a lifetime contributor."""
    current = [{"id": 1, "winner_id": "w1", "matched": 10, "t0": 0, "t1": 10,
                "t2": 0, "regimes": 2, "execution_status": "execution_verified"}]
    lifetime = [
        {"live_strategy_id": 2, "winner_id": "w2", "matched": 10, "t0": 0, "t1": 10,
         "t2": 0, "regimes": 2, "ever_verified": True, "is_inherited": False},
        {"live_strategy_id": 3, "winner_id": "w3", "matched": 10, "t0": 0, "t1": 10,
         "t2": 0, "regimes": 2, "ever_verified": True, "is_inherited": False},
    ]
    pooled = av.pool_archetype_evidence(av.merge_lifetime_contributors(current, lifetime))
    assert pooled["status"] == "archetype_verified", pooled["reason"]
    assert pooled["verified_seats"] == 3


def test_merge_lifetime_contributors_takes_max_not_sum_per_pair():
    """#1326 one seat/winner pair is never double counted across snapshots."""
    merged = av.merge_lifetime_contributors(
        [{"id": 1, "winner_id": "w", "matched": 5, "t0": 0, "t1": 5, "t2": 0,
          "regimes": 2, "execution_status": "execution_verified"}],
        [{"live_strategy_id": 1, "winner_id": "w", "matched": 50, "t0": 0, "t1": 50,
          "t2": 0, "regimes": 2, "ever_verified": True, "is_inherited": False}],
    )
    pooled = av.pool_archetype_evidence(merged)
    assert len(merged) == 1
    assert merged[0]["matched"] == 50
    assert pooled["distinct_seats"] == 1


def test_merge_lifetime_contributors_inherited_descendant_still_excluded():
    """#1326 inherited lifetime descendants cannot anchor their own source verdict."""
    merged = av.merge_lifetime_contributors([], [
        {"live_strategy_id": 1, "winner_id": "w", "matched": 20, "t0": 0, "t1": 20,
         "t2": 0, "regimes": 2, "ever_verified": True, "is_inherited": True},
    ])
    pooled = av.pool_archetype_evidence(merged)
    assert pooled["verified_seats"] == 0


def test_merge_lifetime_contributors_lifetime_t0_is_never_waived():
    """#1326 a historical T0 remains a fatal lifetime evidence fact."""
    merged = av.merge_lifetime_contributors(_contributors(regimes_each=2), [
        {"live_strategy_id": 99, "winner_id": "w99", "matched": 1, "t0": 1, "t1": 0,
         "t2": 0, "regimes": 0, "ever_verified": False, "is_inherited": False},
    ])
    pooled = av.pool_archetype_evidence(merged)
    assert pooled["every_contributor_t0_zero"] is False
    assert pooled["status"] == "archetype_unverified"


def test_merge_lifetime_contributors_current_status_wins_when_not_verified_lifetime():
    """#1326 current proof and monotone historical proof both produce verified status."""
    current_verified = av.merge_lifetime_contributors(
        [{"id": 1, "matched": 1, "execution_status": "execution_verified"}],
        [{"live_strategy_id": 1, "winner_id": "", "ever_verified": False}],
    )
    historical_verified = av.merge_lifetime_contributors(
        [{"id": 2, "matched": 1, "execution_status": "exec_failed"}],
        [{"live_strategy_id": 2, "winner_id": "", "ever_verified": True}],
    )
    assert current_verified[0]["execution_status"] == "execution_verified"
    assert historical_verified[0]["execution_status"] == "execution_verified"


def test_merge_lifetime_contributors_never_raises_and_falls_back():
    """#1326 malformed lifetime ledger input cannot erase current-run evidence."""
    current = [{"id": 1, "matched": 10}]
    merged = av.merge_lifetime_contributors(current, [object(), {"winner_id": _BadStr()}])
    assert merged == current


def test_merge_lifetime_contributors_accepts_seat_id_or_id_key():
    """#1326 current test helper's seat_id shape deduplicates ledger ids."""
    current = _contributors(count=1)
    merged = av.merge_lifetime_contributors(current, [
        {"live_strategy_id": 1, "winner_id": "", "matched": 50, "t0": 0, "t1": 50,
         "t2": 0, "regimes": 2, "ever_verified": True, "is_inherited": False},
    ])
    assert len(merged) == 1
    assert merged[0]["matched"] == 50


def test_staleness_sweep_exempts_ever_certified_keys():
    """#1326 stale sweep cannot reopen a certificate merely for absent current rows."""
    with open(_MOD_PATH) as f:
        source = f.read()
    expected_not_exists = "AND NOT EXISTS"
    expected_certified = "e.resulting_lifecycle = 'certified'"
    assert expected_not_exists in source, expected_not_exists
    assert expected_certified in source, expected_certified


def test_lifetime_evidence_query_scopes_fingerprint_and_joins_live_strategies():
    """#1326 lifetime query scopes evidence to the current semantic fingerprint."""
    with open(_MOD_PATH) as f:
        source = f.read()
    expected_ledger = "archetype_shadow_verdicts"
    expected_join = "LEFT JOIN live_strategies"
    expected_inherited = "inherited_from_archetype"
    expected_fingerprint = "derive_execution_fingerprint(key)"
    assert expected_ledger in source, expected_ledger
    assert expected_join in source, expected_join
    assert expected_inherited in source, expected_inherited
    assert expected_fingerprint in source, expected_fingerprint


def test_latch_requires_positive_divergence_literals():
    """#1326 latch only opens on explicit fresh divergence evidence.

    #1521: the gate itself was previously asserted by grepping this module for the literal
    `and not divergent`, which pinned a source string rather than the rule. The closed-set
    status pin is kept; the gate is now exercised through `decide_certificate_latch`, so a
    refactor that preserves behaviour passes and one that widens the revocation set fails.
    """
    expected_statuses = frozenset({"exec_failed", "quarantined"})
    assert av.DIVERGENCE_STATUSES == expected_statuses, expected_statuses
    # No divergence evidence -> the certificate is retained.
    assert av.decide_certificate_latch(True, "certifying", "archetype_unverified", "r", [])[0] == "latched"
    # Any divergent contributor -> retention is refused.
    divergent = [{"live_strategy_id": 1, "winner_id": 2, "seat_t0": 0,
                  "seat_execution_status": "exec_failed"}]
    assert av.decide_certificate_latch(
        True, "certifying", "archetype_unverified", "r", divergent)[0] == "diverged"


# ═══════════════════════════════════════════════════════════════════════════════
# #1517 — pooled regime coverage is a UNION of label sets, floored by the old max
# ═══════════════════════════════════════════════════════════════════════════════


def test_regime_label_codec_round_trips_and_drops_unknown_literals():
    """The persisted form is canonical (sorted, deduped) and closed-set."""
    assert av.encode_regime_labels(["trend", "chop", "trend"]) == "chop,trend"
    assert av.encode_regime_labels({"low_vol"}) == "low_vol"
    # Unknown literals are producer bugs, not new evidence — they must not inflate a union.
    assert av.encode_regime_labels(["news", "banana"]) is None
    assert av.decode_regime_labels("chop,news,trend") == {"chop", "trend"}
    # Empty / absent / malformed all degrade to "contributes nothing", never to an exception.
    assert av.encode_regime_labels([]) is None
    assert av.encode_regime_labels(None) is None
    assert av.decode_regime_labels(None) == set()
    assert av.decode_regime_labels("") == set()
    assert av.decode_regime_labels(" chop , trend ") == {"chop", "trend"}
    assert av.decode_regime_labels(12345) == set()
    # Already-decoded collections are accepted so callers can pass either form.
    assert av.decode_regime_labels(["chop", "trend"]) == {"chop", "trend"}


def test_pooled_regimes_unions_disjoint_single_regime_seats():
    """THE #1517 DEFECT: three seats each spanning ONE regime, but three DIFFERENT ones.

    Pre-fix, pooled_regimes = max(1,1,1) = 1 and the archetype was blocked forever.
    The evidence genuinely spans three regimes, so the union reports 3 and it certifies.
    """
    contribs = _contributors(matched_each=10, t1_each=10, regimes_each=1, count=3)
    for contributor, label in zip(contribs, ("low_vol", "high_vol", "trend")):
        contributor["regime_labels"] = label

    pooled = av.pool_archetype_evidence(contribs)

    assert pooled["pooled_regimes"] == 3, pooled["reason"]
    assert pooled["pooled_regime_labels"] == "high_vol,low_vol,trend"
    assert pooled["status"] == "archetype_verified", pooled["reason"]

    # Control: identical evidence WITHOUT persisted labels is still blocked at 1. The fix
    # does not loosen the gate for unlabelled (pre-migration) evidence.
    unlabelled = av.pool_archetype_evidence(
        _contributors(matched_each=10, t1_each=10, regimes_each=1, count=3)
    )
    assert unlabelled["pooled_regimes"] == 1
    assert unlabelled["status"] == "archetype_unverified"


def test_pooled_regimes_union_never_undercuts_the_legacy_max_floor():
    """Monotonicity: max() is retained as a FLOOR so no granted certificate can regress.

    A seat carrying a stale/short label set (count says 3, labels say 1) must still be
    credited its persisted COUNT — the union corrects an undercount, it never introduces one.
    """
    contribs = _contributors(matched_each=10, t1_each=10, regimes_each=3, count=3)
    contribs[0]["regime_labels"] = "chop"
    pooled = av.pool_archetype_evidence(contribs)
    assert pooled["pooled_regimes"] == 3, pooled["reason"]

    # #1095: the count floor is the CONTRIBUTORS' own persisted counts — there is no
    # key-level lifetime floor above them any more (see
    # test_pool_archetype_evidence_takes_no_lifetime_regimes_floor).
    count_floored = av.pool_archetype_evidence(
        [dict(c, regimes=2, regime_labels="chop") for c in contribs]
    )
    assert count_floored["pooled_regimes"] == 2


def test_pooled_regimes_union_excludes_zero_matched_and_degraded_seats():
    """Union obeys the same matched>0 eligibility filter as every other pooled dimension."""
    contribs = _contributors(matched_each=10, t1_each=10, regimes_each=1, count=3)
    contribs[0]["regime_labels"] = "low_vol"
    contribs[1]["regime_labels"] = "low_vol"
    contribs[2]["regime_labels"] = "low_vol"
    # A seat with no real-signal evidence must not donate regime breadth.
    contribs.append({
        "seat_id": 99, "matched": 0, "t0": 0, "t1": 0, "t2": 0, "regimes": 3,
        "regime_labels": "chop,high_vol,trend", "execution_status": "execution_verified",
    })

    pooled = av.pool_archetype_evidence(contribs)

    assert pooled["distinct_seats"] == 3
    assert pooled["pooled_regimes"] == 1, pooled["reason"]
    assert pooled["pooled_regime_labels"] == "low_vol"
    assert pooled["status"] == "archetype_unverified"
    assert "pooled regimes 1" in pooled["reason"]


def test_pooled_regimes_degradation_cannot_manufacture_diversity():
    """classify_session_regime degrades to `low_vol`, so degraded seats collapse to ONE member."""
    contribs = _contributors(matched_each=10, t1_each=10, regimes_each=1, count=3)
    for contributor in contribs:
        contributor["regime_labels"] = "low_vol"
    pooled = av.pool_archetype_evidence(contribs)
    assert pooled["pooled_regimes"] == 1
    assert pooled["status"] == "archetype_unverified"


def test_merge_lifetime_contributors_unions_labels_across_rotation():
    """#1326 ledger rows carry label identities so rotated-out seats keep donating breadth."""
    current = [{"id": 1, "winner_id": "w1", "matched": 10, "t0": 0, "t1": 10, "t2": 0,
                "regimes": 1, "regime_labels": "low_vol",
                "execution_status": "execution_verified"}]
    lifetime = [
        # Same pair, an EARLIER ledger run whose window sat in a different regime.
        {"live_strategy_id": 1, "winner_id": "w1", "matched": 8, "t0": 0, "t1": 8, "t2": 0,
         "regimes": 1, "regime_labels": "high_vol", "ever_verified": True, "is_inherited": False},
        # A rotated-off pair that no longer appears in the current run at all.
        {"live_strategy_id": 2, "winner_id": "w2", "matched": 10, "t0": 0, "t1": 10, "t2": 0,
         "regimes": 1, "regime_labels": "trend", "ever_verified": True, "is_inherited": False},
    ]

    merged = av.merge_lifetime_contributors(current, lifetime)
    by_seat = {row["seat_id"]: row for row in merged}

    assert by_seat[1]["regime_labels"] == {"high_vol", "low_vol"}
    assert by_seat[2]["regime_labels"] == {"trend"}
    assert av.pool_archetype_evidence(merged)["pooled_regimes"] == 3


def test_pooled_regime_labels_absent_on_the_pooling_error_path():
    """The fail-closed except branch still returns the full contract (no KeyError downstream).

    The input must actually RAISE inside the try — a list of junk does not, because the
    isinstance guards just leave `eligible` empty and it returns down the success path.
    Iterating a non-iterable is what genuinely reaches the handler.
    """
    pooled = av.pool_archetype_evidence(object())
    assert "pooling error" in pooled["reason"], pooled["reason"]
    assert pooled["pooled_regimes"] == 0
    assert pooled["pooled_regime_labels"] is None
    assert pooled["status"] == "archetype_unverified"

    # And the non-raising junk path still degrades safely, just via the success branch.
    junk = av.pool_archetype_evidence(["not-a-dict", 7])
    assert junk["pooled_regimes"] == 0
    assert junk["pooled_regime_labels"] is None
    assert junk["status"] == "archetype_unverified"


def test_regime_union_cannot_substitute_for_seat_independence():
    """Review boundary (PR #1518): temporal union across ONE pair's ledger rows is allowed
    — the lifetime ledger's whole purpose (#1326) is durable evidence, and every counted
    field already max()es across time — but it must never let a single seat certify.

    `distinct_seats >= 3` and `verified_seats >= 3` are the independence gates; the regime
    check is a market-CONDITION breadth check and is deliberately orthogonal to them.
    """
    lone_seat_many_regimes = [{
        "seat_id": 1, "winner_id": "w1", "matched": 40, "t0": 0, "t1": 40, "t2": 0,
        "regimes": 1, "regime_labels": "chop,high_vol,low_vol,trend",
        "execution_status": "execution_verified",
    }]

    pooled = av.pool_archetype_evidence(lone_seat_many_regimes)

    assert pooled["pooled_regimes"] == 4           # the regime check alone is satisfied
    assert pooled["distinct_seats"] == 1
    assert pooled["verified_seats"] == 1
    assert pooled["status"] == "archetype_unverified", pooled["reason"]
    assert "distinct seats" in pooled["reason"] and "verified seats" in pooled["reason"]


# ═══════════════════════════════════════════════════════════════════════════════
# #1521 — certificate latch vs inheritance: a DELIBERATE, behaviourally-pinned split
#
# The #1326 latch can restore "archetype_verified" for a durably-certified key whose
# live pooled gate now fails, but it runs in _persist_live_archetype_state — AFTER
# _build_shadow_rows has already decided inheritance against the pre-latch status.
# The two therefore disagree for a latched-but-ungated key. That divergence is
# intentional and fail-closed; these tests pin it as a decision rather than an
# ordering accident. Prior latch coverage grepped the source; these exercise behaviour.
# ═══════════════════════════════════════════════════════════════════════════════


def _bench_seat_row(seat_id, winner_id, execution_status="verifying", matched=40, t0=0):
    """A live_strategies-shaped bench-seat row; all rows here land on ONE archetype key."""
    return {
        "id": seat_id,
        "winner_id": winner_id,
        "execution_status": execution_status,
        "inherited_status": None,
        "edge_status": "edge_validated",
        "instrument_id": "NQ",
        "contract_size": 1,
        "strategy_type_id": "stop_breakout",
        "parameters": {"sl_ticks": 40},
        "matched_trades": matched,
        "t0_count": t0,
        "t1_count": matched,
        "t2_count": 0,
        "regime_buckets_covered": 2,
        "regime_buckets_seen": "chop,trend",
        "last_signal_time": None,
    }


def test_certificate_latch_and_inheritance_deliberately_diverge():
    """The end-to-end latch-plus-candidate case #1521 says did not exist.

    One pooled result feeds both gates. The certificate latches to verified; the fresh
    same-archetype candidate still lands not_inherited. Both assertions come off the SAME
    pooled input, so this fails the moment either side is silently re-pointed at the other.
    """
    candidate_id = 9001
    # Two seats only -> distinct_seats 2 < 3 and verified_seats 0 < 3, so the live gate fails
    # while every OTHER pooled dimension (matched, regimes, t0) is clean. That is exactly the
    # latch-eligible shape: a previously-certified key with no fresh divergence evidence.
    seats = [_bench_seat_row(candidate_id, 7001), _bench_seat_row(9002, 7002)]
    rows, pooled_by_key, skipped = av._build_shadow_rows(seats)
    assert skipped == 0
    assert len(pooled_by_key) == 1
    key, pooled = next(iter(pooled_by_key.items()))

    # Precondition: the live gate genuinely fails, and fails ONLY on seat independence.
    assert pooled["status"] == "archetype_unverified", pooled["reason"]
    assert "distinct seats" in pooled["reason"]
    assert pooled["pooled_t0"] == 0

    # Side A — inheritance, decided on the PRE-LATCH status inside _build_shadow_rows.
    candidate_row = next(r for r in rows if r["live_strategy_id"] == candidate_id)
    assert candidate_row["archetype_key"] == key
    assert candidate_row["archetype_status"] == "archetype_unverified"
    assert candidate_row["inherited_status"] == "not_inherited"
    assert candidate_row["inherit_reason"] == "archetype not verified"

    # Side B — the certificate latch, off that same pooled result.
    outcome, lifecycle, status, reason = av.decide_certificate_latch(
        True, "certifying", pooled["status"], pooled["reason"],
        av.divergent_contributors(rows))
    assert outcome == "latched"
    assert lifecycle == "certified"
    assert status == "archetype_verified"
    assert reason.startswith("latched:")
    # The pin: certificate says verified, candidate says not_inherited, same input.
    assert status != candidate_row["archetype_status"]


def test_inheritance_is_blocked_only_by_the_pre_latch_status():
    """The candidate is otherwise fully eligible — the pre-latch status is the sole blocker.

    Without this, the divergence test above could pass for an unrelated reason (a candidate
    that fails the edge/regime/matched floors anyway), which would make the pin vacuous.
    """
    seats = [_bench_seat_row(9001, 7001), _bench_seat_row(9002, 7002)]
    rows, pooled_by_key, _ = av._build_shadow_rows(seats)
    pooled = next(iter(pooled_by_key.values()))
    seat = {
        "t0": 0,
        "edge_status": "edge_validated",
        "execution_status": "verifying",
        "regimes": 2,
        "matched": 40,
    }
    assert av.decide_inheritance(seat, pooled["status"], False)[0] == "not_inherited"
    # Feed the post-latch status the certificate would carry and the same seat inherits.
    assert av.decide_inheritance(seat, "archetype_verified", False)[0] == "inherit_execution_verified"


def test_certificate_latch_opens_only_on_positive_divergence_evidence():
    """#1326: exec_failed / quarantined / t0>0 revoke; anything else keeps the certificate."""
    clean = [{"live_strategy_id": 1, "winner_id": 2, "seat_t0": 0,
              "seat_execution_status": "verifying"}]
    assert av.divergent_contributors(clean) == []
    assert av.decide_certificate_latch(True, "certifying", "archetype_unverified", "r", [])[0] == "latched"

    for status in sorted(av.DIVERGENCE_STATUSES):
        contributors = [{"live_strategy_id": 3, "winner_id": 4, "seat_t0": 0,
                         "seat_execution_status": status}]
        divergent = av.divergent_contributors(contributors)
        assert divergent, status
        outcome, lifecycle, pooled_status, reason = av.decide_certificate_latch(
            True, "certifying", "archetype_unverified", "gate reason", divergent)
        assert outcome == "diverged", status
        # A de-certification must NOT rewrite the verdict the live gate produced.
        assert lifecycle == "certifying"
        assert pooled_status == "archetype_unverified"
        assert "de-certified on new divergence evidence" in reason
        assert "gate reason" in reason

    fatal_t0 = [{"live_strategy_id": 5, "winner_id": 6, "seat_t0": 1,
                 "seat_execution_status": "verifying"}]
    assert av.divergent_contributors(fatal_t0) == fatal_t0
    assert av.decide_certificate_latch(
        True, "certifying", "archetype_unverified", "r", fatal_t0)[0] == "diverged"


def test_certificate_latch_never_fires_without_a_prior_certification():
    """The latch may only RESTORE a certificate, never manufacture one."""
    outcome, lifecycle, status, reason = av.decide_certificate_latch(
        False, "certifying", "archetype_unverified", "gate reason", [])
    assert outcome is None
    assert (lifecycle, status, reason) == ("certifying", "archetype_unverified", "gate reason")


def test_certificate_latch_is_a_noop_when_the_live_gate_already_passes():
    """A passing gate is not a latch — it must not be counted as one."""
    outcome, lifecycle, status, reason = av.decide_certificate_latch(
        True, "certified", "archetype_verified", "gate reason", [])
    assert outcome is None
    assert (lifecycle, status, reason) == ("certified", "archetype_verified", "gate reason")
