#!/usr/bin/env python3
"""Pin day-clustered CI behavior and split-day alignment for edge_validate (#1471).

The pure CI helpers are deliberately exercised under a bare interpreter: edge_validate
imports only stdlib at module top, while the one split test imports pandas lazily.
"""
import os
import sys

import pytest

from types import SimpleNamespace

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


# --------------------------------------------------------------------------- #
# One-sided conservatism (#1471): clustering may only ever TIGHTEN the gate.
# --------------------------------------------------------------------------- #
# A cluster bootstrap resolves only BETWEEN-day variance, so it is NOT uniformly wider than
# the i.i.d. one. Without the min() envelope these tests fail — the clustered bound alone
# reads +5.0 on the homogeneous-day sample below and would VALIDATE a strategy the current
# gate rejects, turning #1471 into a gate loosening nobody asked for.

def test_homogeneous_day_means_cannot_loosen_the_gate():
    """The measured inversion case: every day's mean is +5, per-trade swing is +-100.

    Pure day-clustering sees zero between-day variance -> ci_low=+5.0 -> PASS, while the
    i.i.d. bound is -15.0 -> REJECT. The gate must keep rejecting.
    """
    profits = ([105.0, -95.0] * 5) * 10
    days = ["2026-06-%02d" % (i // 10 + 1) for i in range(100)]
    iid = edge_validate.compute_expectancy_ci(profits)
    clustered = edge_validate.compute_expectancy_ci(profits, days=days)
    assert iid[1] < 0, "control: the i.i.d. bound must reject this sample"
    assert clustered[1] <= iid[1], (
        "clustering must never produce a LOOSER bound than i.i.d. — that would validate "
        "strategies the current gate rejects"
    )
    assert clustered[1] <= 0, "the sample must still fail the CI>0 gate after clustering"


def test_clustered_bound_never_exceeds_iid_bound_across_random_samples():
    """Property sweep: over many day/size/noise shapes, clustered ci_low <= i.i.d. ci_low.

    One-directional by construction is the whole safety argument for shipping this without a
    fleet-wide re-score first: the change can DEFER or REJECT more, never validate more.
    """
    import random

    rng = random.Random(42)
    violations = []
    for _ in range(200):
        profits = []
        days = []
        for day_idx in range(rng.randint(2, 12)):
            day_mean = rng.gauss(rng.choice([-20.0, 0.0, 5.0, 40.0]), 15.0)
            for _ in range(rng.randint(1, 8)):
                profits.append(day_mean + rng.gauss(0.0, rng.choice([1.0, 30.0, 120.0])))
                days.append("d%02d" % day_idx)
        iid = edge_validate.compute_expectancy_ci(profits)
        clustered = edge_validate.compute_expectancy_ci(profits, days=days)
        if iid[1] is not None and clustered[1] is not None and clustered[1] > iid[1] + 1e-12:
            violations.append((clustered[1], iid[1], len(profits), len(set(days))))
    assert not violations, f"clustered bound exceeded the i.i.d. bound on {len(violations)} samples: {violations[:3]}"


def test_cato_two_day_inversion_case_cannot_validate():
    """The independent cross-vendor review's counterexample (2 days x [+19, -1 x9]).

    Both days have identical sum=10/count=10, so a pure cluster bootstrap sees zero
    between-day variance and returns ci_low=+1.0 -> edge_validated, while i.i.d. rejects.
    Pinned separately from the homogeneous-day case because it was found by a different
    route and is the shape most likely to recur: equal day totals, lumpy within-day P&L.
    """
    profits = ([19.0] + [-1.0] * 9) * 2
    days = ["2026-06-01"] * 10 + ["2026-06-02"] * 10
    iid = edge_validate.compute_expectancy_ci(profits)
    clustered = edge_validate.compute_expectancy_ci(profits, days=days)
    assert clustered[1] <= iid[1], "clustering must not out-run the i.i.d. bound"
    iid_status, _ = edge_validate.decide_edge_verdict(iid[0], iid[1], iid[2], 1.0, 20, 0.5)
    clu_status, _ = edge_validate.decide_edge_verdict(
        clustered[0], clustered[1], clustered[2], 1.0, 20, 0.5
    )
    assert iid_status != "edge_validated", "control: the legacy path does not validate this"
    assert clu_status != "edge_validated", (
        "the clustered path must not validate a strategy the legacy gate rejects — that "
        "would make #1471 a gate loosening"
    )


def test_unplaceable_day_keys_are_uncomputable_not_a_phantom_cluster():
    """None/NaN/NaT/blank day keys must poison the sample, not group into a fake day.

    Grouping unplaceable trades together invents a trading day that never happened and can
    hand back a bounded CI built on it — a fail-OPEN in a function whose whole contract is
    fail-safe.
    """
    profits = [1.0] * 20
    for bad in (None, float("nan"), "", "   ", "NaT"):
        days = [bad] * 10 + ["2026-06-02"] * 10
        assert edge_validate.compute_expectancy_ci(profits, days=days) == (None, None, 0), (
            f"day key {bad!r} must make the metric uncomputable so the caller DEFERs"
        )
    # Sanity: the same profits WITH valid keys are computable, so the guard above is the
    # thing doing the work (not an unrelated fail-safe swallowing the input).
    ok = edge_validate.compute_expectancy_ci(profits, days=["2026-06-0%d" % (i // 10 + 1) for i in range(20)])
    assert ok[0] == 1.0 and ok[1] is not None, "valid keys must still produce a bounded CI"


def test_compute_winner_verdict_actually_threads_day_keys_into_the_ci():
    """Pin the PRODUCTION WIRING, not just the helpers.

    Every other test here calls compute_expectancy_ci directly, so a mutation that leaves the
    helpers perfect but passes days=None from compute_winner_verdict would ship the old
    behavior with a green suite. This asserts the real caller hands the split's day keys in.
    """
    pd = pytest.importorskip("pandas")
    captured = {}

    trades = pd.DataFrame({
        "EntryTime": pd.to_datetime([
            "2026-06-02 10:00:00", "2026-06-02 14:00:00", "2026-06-03 10:00:00",
        ]),
        "Profit": [1.0, 2.0, 3.0],
    })

    # `**kw` so the stub tolerates keyword-only options the production caller adds
    # (#1472 passes with_regime_features=True); this test pins the CI day-key wiring,
    # not run_full_backtest's exact kwarg set. The sibling stub below already does this.
    def fake_backtest(stype, instrument, params, eta, conservative_tp_fill, **kw):
        return {"trades_df": trades}

    real_ci = edge_validate.compute_expectancy_ci

    def spy_ci(profits, **kwargs):
        captured["days"] = kwargs.get("days")
        return real_ci(profits, **kwargs)

    orig_bt, orig_ci = edge_validate.run_full_backtest, edge_validate.compute_expectancy_ci
    edge_validate.run_full_backtest, edge_validate.compute_expectancy_ci = fake_backtest, spy_ci
    try:
        args = SimpleNamespace(ci_confidence=0.95, ci_bootstrap=200, ci_seed=486,
                               min_oos_trades=2, expectancy_bound_frac=0.5,
                               tp_optimistic_fill=False)
        edge_validate.compute_winner_verdict(
            {"id": "w-1", "strategy_type_id": "s", "instrument_id": "MNQ",
             "parameters": {}, "discovery_data_end": pd.Timestamp("2026-06-01")},
            args, 0.10,
        )
    finally:
        edge_validate.run_full_backtest, edge_validate.compute_expectancy_ci = orig_bt, orig_ci

    assert captured["days"] == ["2026-06-02", "2026-06-02", "2026-06-03"], (
        "compute_winner_verdict must pass the split's OOS day keys into the CI — got "
        f"{captured['days']!r}"
    )


def test_legacy_iid_flag_still_reaches_the_ci_as_days_none():
    """The measurement flag's OTHER half: --ci-iid-bootstrap must actually disable clustering.

    Paired with the argparse guard that forbids it without --dry-run, this pins both ends of
    the escape hatch: it works, and it cannot write verdicts.
    """
    pd = pytest.importorskip("pandas")
    captured = {}
    trades = pd.DataFrame({
        "EntryTime": pd.to_datetime(["2026-06-02 10:00:00", "2026-06-03 10:00:00"]),
        "Profit": [1.0, 2.0],
    })
    real_ci = edge_validate.compute_expectancy_ci
    orig_bt, orig_ci = edge_validate.run_full_backtest, edge_validate.compute_expectancy_ci
    edge_validate.run_full_backtest = lambda *a, **k: {"trades_df": trades}

    def spy_ci(profits, **kwargs):
        captured["days"] = kwargs.get("days")
        return real_ci(profits, **kwargs)

    edge_validate.compute_expectancy_ci = spy_ci
    try:
        args = SimpleNamespace(ci_confidence=0.95, ci_bootstrap=200, ci_seed=486,
                               min_oos_trades=2, expectancy_bound_frac=0.5,
                               tp_optimistic_fill=False, ci_iid_bootstrap=True)
        edge_validate.compute_winner_verdict(
            {"id": "w-2", "strategy_type_id": "s", "instrument_id": "MNQ",
             "parameters": {}, "discovery_data_end": pd.Timestamp("2026-06-01")},
            args, 0.10,
        )
    finally:
        edge_validate.run_full_backtest, edge_validate.compute_expectancy_ci = orig_bt, orig_ci
    assert captured["days"] is None, "--ci-iid-bootstrap must fall back to the i.i.d. resample"
