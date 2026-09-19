"""Pure-function coverage for issue #1417 single-frame price sanity."""
from datetime import datetime, timedelta, timezone
import importlib.util
import os

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
_spec = importlib.util.spec_from_file_location(
    "single_frame_price_sanity", os.path.join(_SCRIPTS, "single_frame_price_sanity.py")
)
sanity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sanity)

_START = datetime(2026, 8, 3, 14, 0)


def _fills(offsets, root="GC", aware=False):
    fills = []
    for index, offset in enumerate(offsets):
        timestamp = _START + timedelta(minutes=index)
        if aware:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        fills.append({
            "account": f"acct-{index}",
            "instrument": f"{root} AUG26",
            "price": 2000.0 + offset,
            "nt_time": timestamp,
            "live_strategy_id": 100 + index,
        })
    return fills


def _bars(root, session_date):
    return {
        _START + timedelta(minutes=index): (2001.0, 1999.0)
        for index in range(20)
    }


def _assess(fills, **kwargs):
    return sanity.assess_single_frame_prices(
        fills, _bars, {"GC": 100.0, "SI": 5000.0}, **kwargs
    )


def test_contract_basis_immunity_constant_gc_basis_has_no_outliers():
    assessment = _assess(_fills([-28.0] * 8))
    cohort = assessment["cohorts"][0]

    assert cohort["status"] == "assessed"
    assert cohort["basis_points"] == -28.0
    assert cohort["outliers"] == []
    assert assessment["outlier_count"] == 0


def test_one_seat_ten_point_frame_drift_is_flagged_at_measured_resolution():
    fills = _fills([-28.0] * 7 + [-18.0])
    fills[-1]["account"] = "drifted-seat"
    assessment = _assess(fills)
    findings = sanity.build_single_frame_findings(assessment)

    assert assessment["outlier_count"] == 1
    assert assessment["cohorts"][0]["outliers"][0]["account"] == "drifted-seat"
    assert abs(findings[0]["max_residual_usd"] - 1000.0) < 0.001


def test_five_point_drift_below_floor_is_silent_with_declared_resolution():
    assessment = _assess(_fills([-28.0] * 7 + [-23.0]))
    cohort = assessment["cohorts"][0]

    assert cohort["outliers"] == []
    assert cohort["sensitivity_usd"] >= 750.0


def test_insufficient_cohort_is_unassessed_not_clean():
    assessment = _assess(_fills([-28.0] * 7))

    assert assessment["cohorts"][0]["status"] == "insufficient_cohort"
    assert assessment["outlier_count"] == 0
    assert assessment["unassessed_cohort_count"] == 1


def test_no_reference_and_no_point_value_are_unassessed():
    no_reference = sanity.assess_single_frame_prices(
        _fills([-28.0] * 8), lambda root, session_date: None, {"GC": 100.0}
    )
    missing_value = sanity.assess_single_frame_prices(
        _fills([-28.0] * 8, root="XX"), _bars, {"GC": 100.0}
    )

    assert no_reference["cohorts"][0]["status"] == "no_reference"
    assert missing_value["cohorts"][0]["status"] == "no_point_value"
    assert no_reference["unassessed_cohort_count"] == 1
    assert missing_value["unassessed_cohort_count"] == 1


def test_uncovered_fills_are_counted_not_silently_dropped():
    fills = _fills([-28.0] * 8)
    fills[-1]["nt_time"] = _START + timedelta(hours=2)
    assessment = _assess(fills)

    assert assessment["cohorts"][0]["unmatched_fill_count"] == 1
    assert assessment["unmatched_fill_count"] == 1
    assert assessment["cohorts"][0]["assessed_count"] == 7


def test_whole_root_basis_shift_finding_and_stable_shift_are_distinguished():
    shifted = _assess(_fills([-18.0] * 8), trailing_basis={"GC": [-28.0, -28.5, -27.5]})
    stable = _assess(_fills([-27.0] * 8), trailing_basis={"GC": [-28.0, -28.5, -27.5]})

    assert shifted["cohorts"][0]["basis_shift"]["shifted"] is True
    assert any(f["kind"] == "H_SINGLE_FRAME_BASIS_SHIFT" for f in sanity.build_single_frame_findings(shifted))
    assert stable["cohorts"][0]["basis_shift"]["shifted"] is False


def test_roll_day_basis_shift_keeps_alert_until_exact_contract_evidence(capsys):
    def resolver(root, session_date):
        return f"{root} 08-26" if session_date == _START.date() else f"{root} 12-26"

    assessment = _assess(
        _fills([-18.0] * 8),
        trailing_basis={"GC": [-28.0, -28.5, -27.5]},
        contract_resolver=resolver,
    )
    cohort = assessment["cohorts"][0]
    findings = sanity.build_single_frame_findings(assessment)

    assert cohort["roll_transition"] == {
        "source_contract": "GC 2026-08",
        "next_contract": "GC 2026-12",
        "status": "exact_contract_reference_required",
    }
    assert assessment["basis_shift_count"] == 1
    assert assessment["roll_transition_unassessed_count"] == 1
    assert any(
        finding["kind"] == "G_SINGLE_FRAME_ROLL_TRANSITION_UNASSESSED"
        for finding in findings
    )
    assert any(finding["kind"] == "H_SINGLE_FRAME_BASIS_SHIFT" for finding in findings)

    sanity.print_single_frame_sanity(assessment)
    output = capsys.readouterr().out
    assert "⚠ ALERT + COVERAGE-LIMITED GC" in output
    assert "ROLL-TRANSITION UNASSESSED" in output
    assert "✓ clean GC" not in output


def test_1978_mcl_october_fills_vs_rolled_root_bars_are_explicitly_unassessed():
    start = datetime(2026, 9, 18, 13, 30)
    samples = [
        (0, 103.03, 97.65),
        (0, 103.03, 97.65),
        (2, 103.32, 97.735),
        (5, 103.28, 97.775),
        (15, 103.29, 97.83),
        (391, 99.73, 95.665),
        (391, 99.78, 95.665),
        (392, 99.75, 95.655),
    ]
    fills = [
        {
            "account": f"source-{index}",
            "instrument": "MCL OCT26",
            "price": price,
            "nt_time": start + timedelta(minutes=minutes),
        }
        for index, (minutes, price, _bar_mid) in enumerate(samples)
    ]
    bars = {
        start + timedelta(minutes=minutes): (bar_mid + 0.01, bar_mid - 0.01)
        for minutes, _price, bar_mid in samples
    }

    assessment = sanity.assess_single_frame_prices(
        fills,
        lambda _root, _session_date: bars,
        {"MCL": 100.0},
        trailing_basis={"MCL": [0.0, 0.0, 0.0]},
        contract_resolver=lambda root, session_date: (
            f"{root} 10-26" if session_date == start.date() else f"{root} 11-26"
        ),
    )
    findings = sanity.build_single_frame_findings(assessment)

    assert assessment["outlier_count"] == 0
    assert assessment["roll_transition_unassessed_count"] == 1
    assert [finding["kind"] for finding in findings] == [
        "G_SINGLE_FRAME_ROLL_TRANSITION_UNASSESSED",
        "H_SINGLE_FRAME_BASIS_SHIFT",
    ]
    assert findings[0]["source_contract"] == "MCL 2026-10"
    assert findings[0]["next_contract"] == "MCL 2026-11"


def test_non_roll_basis_shift_remains_loud():
    assessment = _assess(
        _fills([-18.0] * 8),
        trailing_basis={"GC": [-28.0, -28.5, -27.5]},
        contract_resolver=lambda root, session_date: f"{root} 08-26",
    )

    assert assessment["basis_shift_count"] == 1
    assert assessment["cohorts"][0]["roll_transition"] is None
    assert any(
        finding["kind"] == "H_SINGLE_FRAME_BASIS_SHIFT"
        for finding in sanity.build_single_frame_findings(assessment)
    )


def test_contract_month_key_equates_nt_and_resolver_spellings():
    assert sanity.contract_month_key("MCL OCT26") == "MCL 2026-10"
    assert sanity.contract_month_key("MCL 10-26") == "MCL 2026-10"
    assert sanity.contract_month_key("MCL.v.0") is None


def test_alert_summary_does_not_mislabel_basis_shift_as_per_leg_floor():
    label = sanity.format_single_frame_alert_cohort(
        {"kind": "H_SINGLE_FRAME_BASIS_SHIFT", "root": "MCL", "delta_usd": 537.12},
        {"MCL": 750.0},
    )

    assert label == "MCL (whole-root basis shift $537.12)"
    assert "$750" not in label


def test_too_little_basis_history_is_not_a_pass():
    assessment = _assess(_fills([-28.0] * 8), trailing_basis={"GC": [-28.0, -27.0]})
    cohort = assessment["cohorts"][0]

    assert cohort["basis_shift"] is None
    assert any("basis shift unavailable" in note for note in cohort["notes"])


def test_findings_never_use_category_f_kinds():
    assessment = _assess(_fills([-28.0] * 7 + [-18.0]))

    assert all(not finding["kind"].startswith("F_") for finding in sanity.build_single_frame_findings(assessment))


def test_aware_fill_and_naive_utc_bar_key_match():
    assessment = _assess(_fills([-28.0] * 8, aware=True))

    assert assessment["cohorts"][0]["assessed_count"] == 8
    assert assessment["cohorts"][0]["unmatched_fill_count"] == 0


def test_render_declares_each_assessed_cohorts_sensitivity_and_unassessed_reason(capsys):
    assessed = _assess(_fills([-28.0] * 8))
    unassessed = _assess(_fills([-28.0] * 7))

    sanity.print_single_frame_sanity({"cohorts": [*assessed["cohorts"], *unassessed["cohorts"]]})
    output = capsys.readouterr().out

    assert "minimum detectable per-leg frame error=$750.00" in output
    assert "UNASSESSED" in output
    assert "insufficient_cohort" in output
