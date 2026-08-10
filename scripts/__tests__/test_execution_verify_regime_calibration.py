from __future__ import annotations

import statistics
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from execution_verify import (REGIME_BASELINE_MIN_SESSIONS, classify_session_regime,
                              session_return_std)


def _closes_for_std(amplitude):
    closes = [100.0]
    for index in range(8):
        closes.append(closes[-1] * (1 + (amplitude if index % 2 == 0 else -amplitude)))
    return closes


def test_session_return_std_degenerate_and_normal_cases():
    assert session_return_std([]) is None
    assert session_return_std([100.0]) is None
    assert session_return_std([None, None]) is None

    closes = [100.0, 101.0, 100.5, 102.0]
    returns = [(closes[index] - closes[index - 1]) / closes[index - 1]
               for index in range(1, len(closes))]
    assert session_return_std(closes) == statistics.pstdev(returns)


def test_classifier_without_baseline_matches_absolute_fixtures():
    examples = {
        "low_vol": [100, 100.01, 100.02],
        "high_vol": [100, 100.2, 99.8],
        "trend": [100, 100.1, 100.2, 100.3, 100.6],
        "chop": [100, 100.1, 100, 100.1, 100],
    }
    assert {expected: classify_session_regime(closes) for expected, closes in examples.items()} == {
        expected: expected for expected in examples
    }


def test_short_and_degenerate_baselines_fall_back_to_absolutes():
    high_vol = [100, 100.2, 99.8]
    assert classify_session_regime(high_vol, [0.00001] * (REGIME_BASELINE_MIN_SESSIONS - 1)) == "high_vol"
    assert classify_session_regime(high_vol, [0.00001] * REGIME_BASELINE_MIN_SESSIONS) == "high_vol"


def test_valid_low_scale_baseline_splits_quiet_and_active_sessions():
    baseline = [0.00002 + index * 0.000006 for index in range(40)]
    quiet = _closes_for_std(baseline[0])
    active = _closes_for_std(baseline[-1])
    assert classify_session_regime(quiet) == "low_vol"
    assert classify_session_regime(active) == "low_vol"
    assert classify_session_regime(quiet, baseline) == "low_vol"
    assert classify_session_regime(active, baseline) == "high_vol"


def test_baseline_junk_is_ignored_without_corrupting_cutoffs():
    baseline = [0.00002 + index * 0.000006 for index in range(40)]
    active = _closes_for_std(baseline[-1])
    dirty_baseline = baseline + [None, "not-a-number", float("nan"), float("inf"), -0.1, 0]
    assert classify_session_regime(active, dirty_baseline) == "high_vol"
