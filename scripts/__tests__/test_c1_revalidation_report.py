#!/usr/bin/env python3
"""Pure-function tests for scripts/c1_revalidation_report.py (issue #991)."""

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO = os.path.dirname(SCRIPTS)
if os.path.join(REPO, "engine") not in sys.path:
    sys.path.insert(0, os.path.join(REPO, "engine"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load("c1_revalidation_report", os.path.join(SCRIPTS, "c1_revalidation_report.py"))


def test_classify_revalidation():
    assert M.classify_revalidation(1.4, 0.8) == "edge_lost"
    assert M.classify_revalidation(1.4, 1.2) == "still_edge"
    assert M.classify_revalidation(0.7, 0.6) == "still_dead"
    assert M.classify_revalidation(0.8, 1.3) == "revived"
    assert M.classify_revalidation(None, 1.3) == "unknown"
    assert M.classify_revalidation(1.3, None) == "unknown"


def test_weekly_trade_rate():
    assert M.weekly_trade_rate(30, 30) == 7.0
    assert M.weekly_trade_rate(5, 0) is None


def test_coverage_rollup():
    rows = [
        {"base_timeframe": "1m", "total": 10, "active": 9, "ever_fresh": 8,
         "fresh_post_c1": 7, "stale_pre_c1": 1},
        {"base_timeframe": "5m", "total": 4, "active": 4, "ever_fresh": 4,
         "fresh_post_c1": 1, "stale_pre_c1": 3},
        {"base_timeframe": "15m", "total": 6, "active": 5, "ever_fresh": 5,
         "fresh_post_c1": 2, "stale_pre_c1": 3},
    ]
    assert M.coverage_rollup(rows) == {
        "total": 10,
        "active": 9,
        "ever_fresh": 9,
        "fresh_post_c1": 3,
        "stale_pre_c1": 6,
    }


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([os.path.abspath(__file__), "-v", "-p", "no:cacheprovider"]))
