"""#1393 median fill-delta evidence-floor regression coverage."""
import importlib.util
from pathlib import Path


_SCRIPTS = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("execution_verify_1393", _SCRIPTS / "execution_verify.py")
ev = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ev)


def _verdict(matched=12, entry=0.0, exit_delta=0.0, **overrides):
    values = dict(
        t0=0, t1=matched, t2=0, matched=matched, regimes=2, sessions=3,
        roll_intersected=False, pnl_gap=None, min_matched=10,
        t1_rate_threshold=0.9, min_regimes=2, min_sessions=3,
        median_entry_fill_delta_ticks=entry,
        median_exit_fill_delta_ticks=exit_delta,
        entry_fill_delta_p95_ticks=0.0,
        exit_fill_delta_p95_ticks=0.0,
    )
    values.update(overrides)
    return ev.decide_execution_verdict(**values)


def test_below_floor_entry_breach_defers_with_matched_and_floor_diagnostics():
    status, reason = _verdict(entry=9.37)
    assert status == "verifying"
    assert reason.startswith("defer:")
    assert "only 12 matched trade(s)" in reason
    assert "below the 20-pair median-gate evidence floor" in reason


def test_at_floor_breach_fails_with_pre_1393_wording():
    status, reason = _verdict(matched=20, entry=9.0)
    assert status == "exec_failed"
    assert reason == (
        "exec_failed: median entry fill delta +9.00 ticks exceeds +/-8.00 band over "
        "20 matched trade(s) — consistent adverse fill drift (P&L-orthogonal fidelity; "
        # #1523 appends the wider bracket-outcome divergence summary next to the flip summary,
        # on EVERY fill-delta verdict string. Rendered even at zero so a reader can tell
        # "measured, none found" from "not measured" — the same reason the flip count is.
        "entry +9.00t exit +0.00t; bracket_flips 0; not excluded; "
        "bracket_divergent 0; not excluded)"
    )


def test_above_floor_breach_fails():
    status, _ = _verdict(matched=25, entry=9.0)
    assert status == "exec_failed"


def test_below_floor_breach_never_fail_opens_to_execution_verified():
    status, _ = _verdict(entry=9.0)
    assert status == "verifying"


def test_in_band_median_does_not_defer_at_twelve_matches():
    status, reason = _verdict(entry=8.0, exit_delta=-8.0)
    assert status == "execution_verified"
    assert not reason.startswith("defer: median")


def test_zero_median_floor_restores_pre_1393_breach_failure():
    status, _ = _verdict(entry=9.0, fill_delta_median_min_matched=0)
    assert status == "exec_failed"


def test_below_floor_exit_breach_defers():
    status, reason = _verdict(entry=0.0, exit_delta=-9.0)
    assert status == "verifying"
    assert "median exit fill delta -9.00 ticks" in reason


def test_fill_delta_constants_are_pinned():
    assert ev.DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED == 20
    assert ev.DEFAULT_MAX_FILL_DELTA_TICKS == 8.0
    assert ev.DEFAULT_FILL_DELTA_TAIL_MULT == 4.0
    assert ev.DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED == 20
    assert ev.DEFAULT_MIN_MATCHED == 10
