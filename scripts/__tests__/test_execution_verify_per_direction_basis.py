"""#1525 — per-direction fill-delta `basis`, and the fail-OPEN hole its floor closes.

`accumulate_window` recovers one market-frame offset per session as the median of
`live_entry - bt_entry`, and every fill-delta gate is measured against it. In a session holding
both longs and shorts the two directions' entry slippage enters that median with OPPOSITE price
signs, so the recovered offset reports the direction mixture rather than the frame.

Two things are pinned here, and the SECOND one is why the floor is not optional:

1. Behaviour of the split itself — off by default, no-op on single-direction sessions, and
   per-direction only where a direction clears the small-N floor.
2. **A direction group of size 1 sets the band centre to its own entry diff**, so that pair's
   scored delta becomes exactly 0.0 and it passes the band unconditionally, whatever the fill
   was. That is a fail-open hole in a fidelity gate, reachable only through this feature, and
   the floor clamp is what makes it unreachable — including when a caller explicitly asks for
   a floor of 1.

Whether the split should ever be turned ON is a separate, measured question: scored against a
size-matched random split of the same sessions it does not beat chance on the centre it was
filed for (scripts/score_basis_split_null.py, docs/forward-testing/1525-basis-split-null-model.md).

Run under the engine venv (execution_verify imports src.* lazily):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_execution_verify_per_direction_basis.py -q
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
    "ev_basis", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

# NQ shape: tick 0.25, an 8-tick fidelity band (2.00 in price).
TICK = 0.25
BAND = 8
ENTRY = 29500.0
# A 10-tick frame offset — outside the band, so a pair scored against the WRONG basis is T2 and
# the same pair scored against its OWN direction's basis is T1. The offset is applied to both
# legs, which is what a frame offset does (and what makes exit_ok track entry_ok).
OFFSET = 10 * TICK


def _pair(action, index):
    """One round-trip whose live side sits OFFSET away from the backtest, in PRICE terms.

    A long pays UP and a short receives DOWN for the same adverse market frame, so the live
    price moves in opposite directions for the two — that opposition is the whole mechanism.
    """
    sign = 1.0 if action == "Buy" else -1.0
    bt_entry = ENTRY
    bt_exit = ENTRY + sign * 20 * TICK
    return {
        "bt_trade": {"action": action, "size": 1, "entry_price": bt_entry,
                     "exit_price": bt_exit, "entry_time_s": 1000.0 + 60.0 * index},
        "live_trade": {"action": action, "size": 1,
                       "entry_price": bt_entry + sign * OFFSET,
                       "exit_price": bt_exit + sign * OFFSET,
                       "opened_at_s": 1005.0 + 60.0 * index},
    }


def _session(n_long, n_short):
    pairs = [_pair("Buy", i) for i in range(n_long)]
    pairs += [_pair("Sell", 100 + i) for i in range(n_short)]
    return {
        "session_date": datetime.date(2026, 8, 6),
        "pairs": pairs,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "session_bars": [100.0, 101.0, 100.5, 102.0],
    }


def _run(session, *, per_direction=False, floor=None):
    kwargs = {}
    if floor is not None:
        kwargs["per_direction_basis_min_pairs"] = floor
    return ev.accumulate_window(
        sessions=[session],
        band_ticks=BAND,
        tick_size=TICK,
        timing_tol_secs=120,
        roll_intersected=False,
        min_matched=len(session["pairs"]),
        per_direction_basis=per_direction,
        **kwargs,
    )


# ── 1. Default is off, and off means byte-identical to the deployed behaviour ──────────────
def test_flag_off_leaves_a_mixed_session_scored_against_the_session_wide_basis():
    """Both directions are 10 ticks off a session-wide basis of 0.0, so both fail the band."""
    off = _run(_session(3, 3))
    assert off["per_direction_basis_active"] is False
    assert off["matched"] == 6
    assert off["t1"] == 0 and off["t2"] == 6
    # The mixture cancels: median of three +2.50s and three -2.50s is 0.00, so neither
    # direction's real 10-tick frame offset is removed.
    assert off["median_entry_fill_delta_ticks"] == 10.0


def test_default_signature_matches_the_flag_off_result():
    """A caller that never heard of #1525 gets the pre-#1525 numbers."""
    session = _session(3, 3)
    assert _run(session)["t2"] == _run(session, per_direction=False)["t2"] == 6


# ── 2. The split, where it applies ─────────────────────────────────────────────────────────
def test_mixed_session_above_the_floor_scores_each_direction_against_its_own_basis():
    on = _run(_session(3, 3), per_direction=True)
    assert on["per_direction_basis_active"] is True
    assert on["per_direction_basis_mixed_sessions"] == 1
    assert on["per_direction_basis_groups_used"] == 2
    assert on["per_direction_basis_fallback_groups"] == 0
    # Each direction's own median removes its own frame offset exactly.
    assert on["median_entry_fill_delta_ticks"] == 0.0
    # This is the loosening the differential has to answer for: six pairs the deployed build
    # scored T2 are T1 under the split.
    assert on["t1"] == 6 and on["t2"] == 0


def test_single_direction_session_is_a_no_op_even_with_the_flag_on():
    """One direction's diffs ARE the session's diffs, so there is nothing to split."""
    session = _session(4, 0)
    off, on = _run(session), _run(session, per_direction=True)
    assert on["per_direction_basis_mixed_sessions"] == 0
    assert on["per_direction_basis_groups_used"] == 0
    for key in ("t0", "t1", "t2", "matched", "median_entry_fill_delta_ticks"):
        assert on[key] == off[key], key


def test_max_split_ticks_is_measured_even_with_the_flag_off():
    """The diagnostic rides on BOTH paths, so one nightly cycle can compare them."""
    off = _run(_session(3, 3))
    # basis_long = +2.50, basis_short = -2.50 -> 5.00 in price -> 20 ticks apart.
    assert off["per_direction_basis_max_split_ticks"] == 20.0
    assert off["per_direction_basis_groups_used"] == 0
    assert off["per_direction_basis_fallback_groups"] == 2


# ── 3. The floor, and the fail-open hole it closes ────────────────────────────────────────
def test_a_direction_below_the_floor_falls_back_to_the_session_wide_basis():
    """Fail-closed: the short group (2 pairs, floor 3) keeps the deployed basis."""
    on = _run(_session(3, 2), per_direction=True, floor=3)
    assert on["per_direction_basis_groups_used"] == 1
    assert on["per_direction_basis_fallback_groups"] == 1
    # Longs (3, above the floor) clear the band; shorts (2, below it) do not.
    assert on["t1"] == 3 and on["t2"] == 2


def test_a_singleton_direction_never_scores_its_own_delta_to_zero():
    """The fail-OPEN case. A group of 1 would set the centre to its own diff -> delta 0.0.

    Asserted on the TAIL rather than the median: with one short against three longs, a median
    over four pairs sits inside the long block and would report 0.0 whether or not the short was
    self-fitted. The p95 is the statistic that can still see the single pair.
    """
    session = _session(3, 1)
    on = _run(session, per_direction=True, floor=3)
    off = _run(session)
    assert on["per_direction_basis_groups_used"] == 1      # the 3 longs
    assert on["per_direction_basis_fallback_groups"] == 1  # the lone short
    assert on["t1"] == 3 and on["t2"] == 1
    # The singleton short keeps a real, non-zero delta — the deployed one, unchanged. A
    # self-fitted basis would have driven it to exactly 0.0 and made it T1.
    assert on["entry_fill_delta_p95_ticks"] > 0.0
    assert on["entry_fill_delta_p95_ticks"] == off["entry_fill_delta_p95_ticks"]


def test_a_floor_below_two_is_clamped_so_the_singleton_hole_is_unreachable():
    """Even an explicit --per-direction-basis-min-pairs=1 cannot open it."""
    for requested in (1, 0, -5):
        on = _run(_session(3, 1), per_direction=True, floor=requested)
        assert on["per_direction_basis_groups_used"] == 1, requested
        assert on["per_direction_basis_fallback_groups"] == 1, requested
        # The singleton short is still measured against the session-wide basis -> still T2.
        assert on["t2"] == 1, requested


def test_a_non_integer_floor_falls_back_to_the_documented_default():
    on = _run(_session(3, 3), per_direction=True, floor="not-a-number")
    assert ev.DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS >= 2
    assert on["per_direction_basis_groups_used"] == 2


# ── 4. Projection guard (the #1248 gotcha: a key present in the accumulator and missing from
#       either downstream projection arrives as None, silently) ───────────────────────────
def test_the_new_keys_are_declared_in_the_shared_projection_tuple():
    acc = _run(_session(3, 3))
    for key in ("per_direction_basis_active", "per_direction_basis_mixed_sessions",
                "per_direction_basis_groups_used", "per_direction_basis_fallback_groups",
                "per_direction_basis_max_split_ticks"):
        assert key in ev.BRACKET_FLIP_RESULT_KEYS, f"{key} missing from the projection tuple"
        assert key in acc, f"{key} declared for projection but not produced by the accumulator"


def test_cli_exposes_both_levers_and_defaults_them_off():
    args = ev._parse_args([])
    assert args.per_direction_basis is False
    assert args.per_direction_basis_min_pairs == ev.DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS
    on = ev._parse_args(["--per-direction-basis", "--per-direction-basis-min-pairs", "5"])
    assert on.per_direction_basis is True
    assert on.per_direction_basis_min_pairs == 5


def test_a_malformed_pair_defers_instead_of_crashing_the_basis_lookup():
    """The basis lookup runs BEFORE classify_trade_tier, so it must not raise where the
    deployed path merely DEFERs. `_pair_parts` yields None for a dict pair missing its
    bt_trade key, and non-dicts for the 2-tuple shape the engine suite still passes."""
    assert ev._bt_direction_key(None) is None
    assert ev._bt_direction_key(("Buy", 1)) is None
    assert ev._bt_direction_key({"action": "Buy"}) == "L"
    assert ev._bt_direction_key({"action": "Sell"}) == "S"
    # An action the schema never emits is grouped short — the SAME way the scoring loop's
    # `_bt_dir` reads it — so grouping and scoring can never disagree.
    assert ev._bt_direction_key({"action": "Bogus"}) == "S"

    session = _session(3, 3)
    session["pairs"].append({"bt_trade": None, "live_trade": None})
    result = _run(session, per_direction=True)   # must not raise
    assert result["error_defer"] is True


def test_basis_src_reports_provenance_not_value_equality(capsys):
    """A direction whose own median COINCIDES with the session's still used the directional
    branch; a `basis != session_basis` comparison would label it `session` and hide that."""
    # Three longs and three shorts all sitting on the SAME live-minus-backtest diff, so
    # basis_long == basis_short == session_basis and every value comparison is equal.
    pairs = []
    for i in range(3):
        for action in ("Buy", "Sell"):
            sign = 1.0 if action == "Buy" else -1.0
            pairs.append({
                "bt_trade": {"action": action, "size": 1, "entry_price": ENTRY,
                             "exit_price": ENTRY + sign * 20 * TICK,
                             "entry_time_s": 1000.0 + 60.0 * len(pairs)},
                "live_trade": {"action": action, "size": 1,
                               "entry_price": ENTRY + OFFSET,
                               "exit_price": ENTRY + sign * 20 * TICK + OFFSET,
                               "opened_at_s": 1005.0 + 60.0 * len(pairs)},
            })
    session = {"session_date": datetime.date(2026, 8, 6), "pairs": pairs,
               "unmatched_bt": 0, "unmatched_live": 0,
               "session_bars": [100.0, 101.0, 100.5, 102.0]}
    result = ev.accumulate_window(
        sessions=[session], band_ticks=BAND, tick_size=TICK, timing_tol_secs=120,
        roll_intersected=False, min_matched=len(pairs),
        per_direction_basis=True, dump_pairs=True, seat_id=1)
    assert result["per_direction_basis_groups_used"] == 2
    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("PAIR ")]
    assert len(lines) == 6
    assert all("basis_src=dir" in l for l in lines), lines[:2]
