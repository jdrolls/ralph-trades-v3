from __future__ import annotations

import json
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from execution_verify import (REGIME_BASELINE_MIN_SESSIONS, REGIME_HIGH_VOL_PCTL,
                              REGIME_HIGH_VOL_RET_STD, REGIME_LOW_VOL_PCTL,
                              REGIME_LOW_VOL_RET_STD, REGIME_TREND_NET_MOVE_FRAC,
                              classify_session_regime, session_return_std)
_spec = importlib.util.spec_from_file_location("_regime_capacity_snapshot", SCRIPTS / "regime_capacity_snapshot.py")
assert _spec is not None and _spec.loader is not None
_snapshot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_snapshot)
SCHEMA_VERSION = _snapshot.SCHEMA_VERSION
atomic_write = _snapshot.atomic_write
build_snapshot = _snapshot.build_snapshot
classify_sessions = _snapshot.classify_sessions
group_sessions = _snapshot.group_sessions
measure_instruments = _snapshot.measure_instruments


def test_group_sessions_uses_raw_bar_count_and_drops_nonfinite_closes():
    bars = [("2026-08-01", 100.0)] * 119 + [("2026-08-02", None)] + [("2026-08-02", 100.0)] * 119
    grouped = group_sessions(bars, min_bars_per_session=120)
    assert list(grouped) == ["2026-08-02"]
    assert grouped["2026-08-02"] == {"bars": 120, "closes": [100.0] * 119}


def test_group_sessions_keeps_certifier_finite_decimal_values():
    grouped = group_sessions([("2026-08-01", Decimal("100.5"))] * 120, min_bars_per_session=120)
    assert grouped["2026-08-01"]["closes"] == [100.5] * 120


def test_classify_sessions_matches_certifier_for_each_regime():
    examples = {
        "low_vol": [100, 100.01, 100.02],
        "high_vol": [100, 100.2, 99.8],
        "trend": [100, 100.1, 100.2, 100.3, 100.6],
        "chop": [100, 100.1, 100, 100.1, 100],
    }
    grouped = {name: {"closes": closes, "bars": 120} for name, closes in examples.items()}
    baseline = [std for std in (session_return_std(closes) for closes in examples.values()) if std is not None]
    results = classify_sessions("ES.v.0", grouped)
    assert [item["regime"] for item in results] == [classify_session_regime(closes, baseline)
                                                    for closes in examples.values()]


def test_build_snapshot_has_certifier_fingerprint():
    snapshot = build_snapshot(sessions=[], instruments=["ES.v.0"], errors=[], window_days=90,
                              min_bars_per_session=120, generated_at="2026-08-09T13:00:00.000Z")
    assert snapshot["version"] == (f"{SCHEMA_VERSION}:{REGIME_HIGH_VOL_RET_STD}:{REGIME_LOW_VOL_RET_STD}:"
                                   f"{REGIME_TREND_NET_MOVE_FRAC}:{REGIME_LOW_VOL_PCTL}:"
                                   f"{REGIME_HIGH_VOL_PCTL}:{REGIME_BASELINE_MIN_SESSIONS}:120")
    assert snapshot["thresholds"]["high_vol_ret_std"] == REGIME_HIGH_VOL_RET_STD
    assert snapshot["thresholds"]["low_vol_pctl"] == REGIME_LOW_VOL_PCTL
    assert snapshot["thresholds"]["high_vol_pctl"] == REGIME_HIGH_VOL_PCTL
    assert snapshot["thresholds"]["baseline_min_sessions"] == REGIME_BASELINE_MIN_SESSIONS
    assert snapshot["generated_at"].endswith("Z")


def test_classify_sessions_splits_low_scale_instrument_by_own_baseline():
    def closes_for_std(amplitude):
        closes = [100.0]
        for index in range(8):
            closes.append(closes[-1] * (1 + (amplitude if index % 2 == 0 else -amplitude)))
        return closes

    grouped = {f"2026-07-{day:02d}": {"closes": closes_for_std(0.00002 + day * 0.000006), "bars": 120}
               for day in range(1, 41)}
    absolute = {classify_session_regime(group["closes"]) for group in grouped.values()}
    relative = {item["regime"] for item in classify_sessions("ZF.v.0", grouped)}
    assert absolute == {"low_vol"}
    assert len(relative) >= 2


def test_measure_many_instruments_is_per_instrument_fail_open():
    def adapter(instrument_id, *, window_days):
        if instrument_id == "BAD.v.0":
            raise RuntimeError("cache missing")
        return [("2026-08-01", 100.0)] * 120

    sessions, instruments, errors = measure_instruments(["ES.v.0", "BAD.v.0"], window_days=90,
                                                         min_bars_per_session=120, adapter=adapter)
    assert instruments == ["ES.v.0"]
    assert sessions[0]["instrument_id"] == "ES.v.0"
    assert errors == [{"instrument_id": "BAD.v.0", "error": "cache missing"}]


def test_atomic_write_has_valid_json_and_no_temporary_residue(tmp_path):
    target = tmp_path / "nested" / "snapshot.json"
    payload = {"version": "test", "sessions": []}
    atomic_write(target, payload)
    assert json.loads(target.read_text()) == payload
    assert not list(target.parent.glob("snapshot.json.tmp-*"))
