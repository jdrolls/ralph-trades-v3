#!/usr/bin/env python3
"""Pin day-clustered CI behavior and split-day alignment for edge_validate (#1471).

The pure CI helpers are deliberately exercised under a bare interpreter: edge_validate
imports only stdlib at module top, while the one split test imports pandas lazily.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate  # noqa: E402


# These are regression constants measured from the pre-#1471 i.i.d. implementation.
A = [(-50.0 if i % 5 == 0 else 30.0) for i in range(39)]
B = [1.0, 2.0, 3.0, -1.0, 0.5, 4.0, -2.0, 2.5, 1.5, 0.0]


def test_legacy_iid_bootstrap_regression_constants_are_byte_unchanged():
    # These exact historical constants use the production NumPy RNG stream.
    pytest.importorskip("numpy")
    assert edge_validate.compute_expectancy_ci(A) == (
        13.58974358974359, 3.3333333333333335, 39
    ), "days=None must preserve the pre-clustering i.i.d. result for A exactly"
    assert edge_validate.compute_expectancy_ci(B) == (1.15, 0.05, 10), (
        "days=None must preserve the pre-clustering default-seed result for B exactly"
    )
    assert edge_validate.compute_expectancy_ci(B, seed=7) == (1.15, 0.1, 10), (
        "days=None must preserve the pre-clustering alternate-seed result for B exactly"
    )


def test_single_day_cluster_defers_instead_of_claiming_iid_certainty():
    iid = edge_validate.compute_expectancy_ci(A)
    clustered = edge_validate.compute_expectancy_ci(A, days=["2026-06-01"] * len(A))
    assert iid[1] > 0, "the control proves i.i.d. resampling would have cleared the CI>0 gate"
    assert clustered[1] is None, (
        "one day has no between-day variance, so clustering must fail safe to DEFER"
    )


def test_correlated_days_widen_ci_past_the_iid_pass_gate():
    profits = [30.0] * 13 + [30.0] * 13 + [-20.0] * 13
    days = ["2026-06-01"] * 13 + ["2026-06-02"] * 13 + ["2026-06-03"] * 13
    iid = edge_validate.compute_expectancy_ci(profits)
    clustered = edge_validate.compute_expectancy_ci(profits, days=days)
    assert clustered[0] == iid[0], "changing only the resampling unit must not change expectancy"
    assert clustered[1] < iid[1], "within-day correlation must make the clustered interval wider"
    assert iid[1] > 0, "the naive i.i.d. interval must demonstrate the false pass risk"
    assert clustered[1] <= 0, "the honest clustered interval must block that false CI>0 pass"


def test_singleton_day_clusters_equal_iid_bootstrap_exactly():
    days = ["2026-06-%02d" % (i + 1) for i in range(len(A))]
    assert edge_validate.compute_expectancy_ci(A, days=days) == edge_validate.compute_expectancy_ci(A), (
        "one trade per day makes day-block and per-trade resampling mathematically identical"
    )


def test_clustered_bootstrap_is_seeded_and_stable_without_order_claims():
    # A varied, day-diverse sample keeps the lower percentile seed-sensitive.
    profits = [float(i * i - 3 * i) for i in range(15)]
    days = ["2026-06-%02d" % (i + 1) for i in range(len(profits))]
    first = edge_validate.compute_expectancy_ci(profits, days=days, seed=486)
    second = edge_validate.compute_expectancy_ci(profits, days=days, seed=486)
    other_seed = edge_validate.compute_expectancy_ci(profits, days=days, seed=7)
    assert first == second, "the same ordered clustered inputs and seed must reproduce exactly"
    assert other_seed[1] != first[1], "a different seed must alter this non-degenerate CI sample"
    # Cluster order follows input first-seen order; this pins repeatability, not reorder invariance.


def test_misaligned_day_keys_raise_value_error():
    with pytest.raises(ValueError) as exc_info:
        edge_validate.compute_expectancy_ci([1.0, 2.0], days=["2026-06-01"])
    assert "days length" in str(exc_info.value), (
        "misaligned keys must fail loudly rather than cluster a trade under the wrong day"
    )


def test_fail_safe_inputs_remain_fail_safe_when_day_keys_are_present():
    assert edge_validate.compute_expectancy_ci([], days=[]) == (None, None, 0), (
        "an empty clustered sample must remain uncomputable and therefore safe to DEFER"
    )
    assert edge_validate.compute_expectancy_ci(
        [float("nan")], days=["2026-06-01"]
    ) == (None, None, 0), "a non-finite clustered profit must poison the sample and DEFER"
    assert edge_validate.compute_expectancy_ci(
        [12.5], days=["2026-06-01"]
    ) == (12.5, None, 1), "one clustered trade cannot establish a CI and must DEFER"


def test_split_with_days_keeps_oos_keys_aligned_and_wrapper_keeps_arity():
    pytest.importorskip("pandas")
    import pandas as pd

    trades = pd.DataFrame({
        "EntryTime": pd.to_datetime([
            "2026-06-01 10:00:00", "2026-06-02 09:30:00",
            "2026-06-02 15:00:00", "2026-06-03 11:00:00",
        ]),
        "Profit": [1.0, 2.0, 3.0, 4.0],
    })
    boundary = pd.Timestamp("2026-06-01")
    oos_profits, oos_days, insample_profits, bad_mark = (
        edge_validate.split_oos_insample_with_days(trades, boundary)
    )
    expected_oos = trades[trades["EntryTime"].dt.normalize() > boundary]
    expected_days = expected_oos["EntryTime"].dt.strftime("%Y-%m-%d").tolist()
    expected_profits = expected_oos["Profit"].tolist()

    assert len(oos_days) == len(oos_profits), (
        "each OOS profit needs exactly one day key for correctly aligned block resampling"
    )
    assert oos_days == expected_days, "each OOS day key must come from its corresponding EntryTime"
    assert oos_profits == expected_profits, "OOS profits must retain EntryTime order alongside day keys"
    assert edge_validate.split_oos_insample(trades, boundary) == (
        oos_profits, insample_profits, bad_mark
    ), "the legacy wrapper must retain its exact three-member caller contract"
