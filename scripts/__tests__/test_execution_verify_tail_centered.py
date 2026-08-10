"""#1523 decision 2 — is the fill-delta TAIL guard confounded by the CENTRE?

The issue's claim:

    The tail guard's stated job is to catch what the median cannot ... But it is computed as a
    magnitude tail around ZERO, not around the seat's own median. So a seat with a systematic
    centre offset of -84 ticks has |delta| ~ 84 on nearly every pair and blows the 32-tick
    threshold MECHANICALLY, however tight its actual dispersion. The two gates are therefore not
    measuring two different things — one centre defect trips both.

The unbounded form of that claim is REFUTED BY GATE ORDERING, and these tests pin the refutation
rather than asserting it in prose. `decide_execution_verdict` runs the median gate first and
RETURNS on breach, so a -84t centre exec_fails on the median and the tail guard is never reached.
Every seat that DOES reach the tail guard has already been shown to have |median| <=
max_fill_delta_ticks on both legs, which bounds the two measures against each other:

    | p95(|d|) - p95(|d - median|) | <= |median| <= max_fill_delta_ticks

— one band of a four-band threshold. The confound is real but capped at 25% of the threshold, and
the class it can actually mislabel is narrow: median near the band edge AND centred p95 inside
(threshold - |median|, threshold].

Two of these tests are the differential in unit form, and they are the ones that matter most:
`test_fat_tail_with_clean_centre_still_fails_under_the_flag` and
`test_centered_absent_falls_back_to_zero_anchored_fail_closed` both ask the only question a
narrowing change has to answer — did anything that BLOCKED before now ALLOW?

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify_tail_centered.py -q
"""
import datetime
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "ev_tail_centered", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

BAND = float(ev.DEFAULT_MAX_FILL_DELTA_TICKS)              # 8.0
TAIL_MULT = float(ev.DEFAULT_FILL_DELTA_TAIL_MULT)         # 4.0
THRESHOLD = BAND * TAIL_MULT                               # 32.0


def _verdict(**overrides):
    """Everything the verdict needs, with every gate but the fill-delta pair inert.

    matched=40 clears both the #1178 tail floor and the #1393 median floor (20 each), so a
    breach here is a real exec_failed and never a defer.
    """
    values = dict(
        t0=0, t1=40, t2=0, matched=40, regimes=2, sessions=3,
        roll_intersected=False, pnl_gap=None, min_matched=10,
        t1_rate_threshold=0.9, min_regimes=2, min_sessions=3,
        median_entry_fill_delta_ticks=0.0,
        median_exit_fill_delta_ticks=0.0,
        entry_fill_delta_p95_ticks=0.0,
        exit_fill_delta_p95_ticks=0.0,
        max_fill_delta_ticks=BAND,
        fill_delta_tail_mult=TAIL_MULT,
        fill_delta_tail_min_matched=20,
        fill_delta_median_min_matched=20,
    )
    values.update(overrides)
    return ev.decide_execution_verdict(**values)


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Gate ordering — the -84t centre the issue describes never reaches the tail
# ═══════════════════════════════════════════════════════════════════════════════

def test_the_issues_84_tick_centre_fails_on_the_median_not_the_tail():
    """#1523's worked example. A -84t median with |delta| ~ 84 on every pair.

    The issue reasons that this "blows the 32-tick threshold mechanically". It never gets the
    chance: the median gate is evaluated first and returns.
    """
    status, reason = _verdict(
        median_entry_fill_delta_ticks=-84.08,
        entry_fill_delta_p95_ticks=84.5,
        entry_fill_delta_p95_centered_ticks=1.2,
    )
    assert status == "exec_failed"
    assert "median entry fill delta -84.08" in reason
    # The tail guard did not author this verdict — so re-centring it cannot rescue this seat.
    assert "fill-delta p95" not in reason
    assert "fat two-sided fill-delta tail" not in reason


def test_the_tail_guard_is_only_reachable_inside_the_median_band():
    """One tick either side of the band decides WHICH gate speaks. This is the bound's source."""
    just_over = _verdict(
        median_entry_fill_delta_ticks=-(BAND + 0.01),
        entry_fill_delta_p95_ticks=THRESHOLD + 50.0,
    )
    just_under = _verdict(
        median_entry_fill_delta_ticks=-(BAND - 0.01),
        entry_fill_delta_p95_ticks=THRESHOLD + 50.0,
    )
    assert just_over[0] == "exec_failed" and "median entry fill delta" in just_over[1]
    assert just_under[0] == "exec_failed" and "fill-delta p95" in just_under[1]


def test_centering_shifts_a_reachable_tail_by_at_most_one_band():
    """The inequality itself, over synthetic delta distributions.

    ||x| - |x - m|| <= |m| pointwise, and a pointwise bound survives the order statistic, so the
    two p95s can never differ by more than |median|. Only distributions whose median is INSIDE
    the band are used, because those are the only ones the tail guard ever sees.
    """
    distributions = [
        [0.0] * 20 + [40.0],                                     # clean centre, one fat outlier
        [-7.9] * 30 + [-60.0, 60.0],                             # centre at the band edge
        [float(i) - 20.0 for i in range(41)],                    # symmetric spread, median 0
        [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0, 250.0],           # heavy right tail
        [5.0, 5.0, 5.0, 5.0, -120.0, 130.0],                     # offset centre, two-sided tail
    ]
    for deltas in distributions:
        median = ev._median(deltas)
        assert abs(median) <= BAND, "fixture must be reachable by the tail guard"
        p95_zero = ev._percentile([abs(x) for x in deltas], 95)
        p95_centered = ev._percentile([abs(x - median) for x in deltas], 95)
        assert abs(p95_zero - p95_centered) <= abs(median) + 1e-9, (
            f"bound violated on {deltas}: {p95_zero} vs {p95_centered}, median {median}")


# ═══════════════════════════════════════════════════════════════════════════════
# 2. The flag is OFF by default — the deployed verdict does not move
# ═══════════════════════════════════════════════════════════════════════════════

def test_centered_value_is_inert_by_default():
    """Supplying a centred p95 that would clear the gate changes nothing with the flag off."""
    status, reason = _verdict(
        median_entry_fill_delta_ticks=-7.5,
        entry_fill_delta_p95_ticks=THRESHOLD + 1.0,
        entry_fill_delta_p95_centered_ticks=1.0,
    )
    assert status == "exec_failed"
    assert f"fill-delta p95 {THRESHOLD + 1.0:.2f}" in reason


def test_default_matches_a_legacy_caller_that_never_passes_the_centered_kwarg():
    """Byte-identical status AND reason between a legacy call and one carrying the new kwargs."""
    common = dict(
        median_entry_fill_delta_ticks=-2.31,
        median_exit_fill_delta_ticks=-0.5,
        entry_fill_delta_p95_ticks=56.55,
        exit_fill_delta_p95_ticks=12.0,
    )
    legacy = _verdict(**common)
    modern = _verdict(entry_fill_delta_p95_centered_ticks=54.4,
                      exit_fill_delta_p95_centered_ticks=11.9, **common)
    assert legacy[0] == modern[0]
    # Only the bracketed diagnostic differs; the gating clause is the same text.
    assert "fill-delta p95 56.55 ticks" in legacy[1]
    assert "fill-delta p95 56.55 ticks [centered 54.40t]" in modern[1]


# ═══════════════════════════════════════════════════════════════════════════════
# 3. The flag ON — exactly the narrow class moves, and nothing else
# ═══════════════════════════════════════════════════════════════════════════════

def test_the_narrow_class_is_the_only_thing_the_flag_rescues():
    """Median at the band edge, zero-anchored p95 just over, centred p95 comfortably under.

    This is the entire population the re-anchoring can move: threshold - |median| < centred <=
    threshold is empty here because centred (25.0) is well under 32.0, so the seat is genuinely
    tight around its own centre and the breach was the centre showing up twice.
    """
    off = _verdict(
        median_entry_fill_delta_ticks=BAND,
        entry_fill_delta_p95_ticks=THRESHOLD + 1.0,
        entry_fill_delta_p95_centered_ticks=25.0,
    )
    on = _verdict(
        median_entry_fill_delta_ticks=BAND,
        entry_fill_delta_p95_ticks=THRESHOLD + 1.0,
        entry_fill_delta_p95_centered_ticks=25.0,
        fill_delta_tail_centered=True,
    )
    assert off[0] == "exec_failed"
    assert on[0] == "execution_verified"


def test_fat_tail_with_clean_centre_still_fails_under_the_flag():
    """The protection the tail guard exists for is NOT dropped.

    A seat whose centre is clean (median -0.5t) and whose dispersion is genuinely fat still
    exec_fails with the flag on — re-centring barely moves a tail that was never the centre.
    This is the 'did anything that BLOCKED now ALLOW?' check in unit form.
    """
    for leg_kwargs in (
        dict(median_entry_fill_delta_ticks=-0.5,
             entry_fill_delta_p95_ticks=120.0,
             entry_fill_delta_p95_centered_ticks=119.5),
        dict(median_exit_fill_delta_ticks=-0.5,
             exit_fill_delta_p95_ticks=120.0,
             exit_fill_delta_p95_centered_ticks=119.5),
    ):
        status, reason = _verdict(fill_delta_tail_centered=True, **leg_kwargs)
        assert status == "exec_failed", leg_kwargs
        assert "fat two-sided fill-delta tail" in reason


def test_the_production_tail_cohort_survives_re_centring():
    """The 12 fleet seats that actually reach the tail guard, at their measured values.

    (ralph-discovery, 70 seats, 2026-08-10 dry-run.) Smallest breaching p95 is 56.55t and the
    largest |median| in the cohort is 7.78t, so the worst case re-centres to 48.77t — still over
    the 32t threshold. Every one of them stays exec_failed with the flag ON, which is why
    decision 2 is not the `verified_seats >= 3` lever the issue's comment expected.
    """
    # (seat, entry median, entry p95, exit median, exit p95)
    cohort = [
        (253, -0.86, 107.15, -0.03, 155.18),
        (255, -5.84, 229.74, -0.00, 346.60),
        (257, -2.82, 236.55, -0.00, 311.85),
        (373, -1.51, 71.08, -5.45, 185.76),
        (374, -0.00, 146.78, 0.00, 124.47),
        (743, 0.00, 30.19, -0.79, 106.57),
        (763, -0.00, 56.55, -2.31, 60.19),
        (775, 0.00, 12.98, -1.71, 83.61),
        (785, -0.07, 15.69, -0.69, 63.00),
        (791, -4.81, 155.70, -7.78, 471.80),
        (892, -1.64, 134.81, -6.43, 366.29),
        (945, -2.63, 139.16, -6.06, 336.29),
    ]
    for seat, m_entry, p95_entry, m_exit, p95_exit in cohort:
        assert abs(m_entry) <= BAND and abs(m_exit) <= BAND, (
            f"seat {seat} would have failed the MEDIAN gate, not the tail")
        # Worst-case re-centring: shift each breaching leg toward zero by the full |median|.
        status, _ = _verdict(
            median_entry_fill_delta_ticks=m_entry,
            median_exit_fill_delta_ticks=m_exit,
            entry_fill_delta_p95_ticks=p95_entry,
            exit_fill_delta_p95_ticks=p95_exit,
            entry_fill_delta_p95_centered_ticks=max(0.0, p95_entry - abs(m_entry)),
            exit_fill_delta_p95_centered_ticks=max(0.0, p95_exit - abs(m_exit)),
            fill_delta_tail_centered=True,
        )
        assert status == "exec_failed", f"seat {seat} escaped under the worst-case re-centring"


def test_centered_absent_falls_back_to_zero_anchored_fail_closed():
    """Flag ON but no centred evidence (a legacy caller) must NOT skip the guard.

    A None centred value silently disabling the tail check is precisely the false-pass-on-absent-
    evidence failure #1174 and #835 both wrote fail-closed handling against.
    """
    status, reason = _verdict(
        median_entry_fill_delta_ticks=-1.0,
        entry_fill_delta_p95_ticks=THRESHOLD + 20.0,
        entry_fill_delta_p95_centered_ticks=None,
        fill_delta_tail_centered=True,
    )
    assert status == "exec_failed"
    assert "fill-delta p95" in reason


def test_reason_names_the_measure_that_did_not_gate():
    """Both directions, so a triager always sees the counterfactual on the failing line."""
    _, off_reason = _verdict(
        median_entry_fill_delta_ticks=-3.0,
        entry_fill_delta_p95_ticks=90.0,
        entry_fill_delta_p95_centered_ticks=87.0,
    )
    _, on_reason = _verdict(
        median_entry_fill_delta_ticks=-3.0,
        entry_fill_delta_p95_ticks=90.0,
        entry_fill_delta_p95_centered_ticks=87.0,
        fill_delta_tail_centered=True,
    )
    assert "p95 90.00 ticks [centered 87.00t]" in off_reason
    assert "p95 87.00 ticks [zero-anchored 90.00t]" in on_reason


# ═══════════════════════════════════════════════════════════════════════════════
# 4. The accumulator records the centred tail on BOTH paths
# ═══════════════════════════════════════════════════════════════════════════════

TICK = 0.25
SL_TICKS = 40.0
TP_TICKS = 60.0
ENTRY = 5000.0


def _pair(t_bt, live_entry, live_exit, bt_exit):
    return {
        "bt_trade": {"action": "Buy", "size": 1, "entry_price": ENTRY,
                     "exit_price": bt_exit, "entry_time_s": float(t_bt)},
        "live_trade": {"action": "Buy", "size": 1, "entry_price": live_entry,
                       "exit_price": live_exit, "opened_at_s": float(t_bt) + 5.0},
    }


def _accumulate(pairs):
    session = {
        "session_date": datetime.date(2026, 8, 6),
        "pairs": pairs,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "session_bars": [100.0, 101.0, 100.5, 102.0],
    }
    return ev.accumulate_window(
        sessions=[session],
        band_ticks=int(BAND),
        tick_size=TICK,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=len(pairs),
        sl_ticks=SL_TICKS,
        tp_ticks=TP_TICKS,
    )


def test_accumulator_records_centered_p95_unconditionally():
    """The flag gates the VERDICT, never the measurement — recorded on the default path."""
    bt_exit = ENTRY + TP_TICKS * TICK
    pairs = [_pair(1786024200.0 + 600.0 * i,
                   ENTRY + (i % 5) * TICK,          # a spread of entry fills
                   ENTRY + TP_TICKS * TICK,
                   bt_exit)
             for i in range(24)]
    acc = _accumulate(pairs)
    for key in ("entry_fill_delta_p95_centered_ticks", "exit_fill_delta_p95_centered_ticks"):
        assert key in acc, f"{key} missing from the accumulator result"
    assert acc["entry_fill_delta_p95_centered_ticks"] is not None
    # And the bound holds on real accumulated deltas, not just synthetic ones.
    assert abs(acc["entry_fill_delta_p95_ticks"]
               - acc["entry_fill_delta_p95_centered_ticks"]) <= (
        abs(acc["median_entry_fill_delta_ticks"]) + 1e-9)


def test_centered_p95_is_none_exactly_where_the_zero_anchored_one_is():
    """Absent evidence must not become a fabricated 0.0 — the #835/#1174 None contract."""
    acc = _accumulate([])
    assert acc["entry_fill_delta_p95_ticks"] is None
    assert acc["entry_fill_delta_p95_centered_ticks"] is None
    assert acc["exit_fill_delta_p95_ticks"] is None
    assert acc["exit_fill_delta_p95_centered_ticks"] is None
