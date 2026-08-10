"""#1525 — the degrees-of-freedom null model for fill-delta `basis` splits.

The harness under test answers one question: when a proposed basis split makes the measured
fill deltas smaller, is that because the split found real structure, or because fitting TWO
medians to a session instead of ONE always shrinks residuals?

The load-bearing test here is `test_a_dump_with_no_direction_structure_does_not_beat_the_null`.
A harness that only ever says "yes, real" is worthless as a control, and would have waved
through the artifact #1525 was filed on. The two synthetic dumps are identical in every respect
except whether the entry offset is CORRELATED with direction, and the harness has to separate
them.

    python3 -m pytest scripts/__tests__/test_score_basis_split_null.py -q
"""
import importlib.util
import os
import random
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)

_spec = importlib.util.spec_from_file_location(
    "score_basis_null", os.path.join(_SCRIPTS, "score_basis_split_null.py")
)
sbn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sbn)

TICK = 0.25
BT_ENTRY = 29500.0
N_SESSIONS = 40
PER_DIRECTION = 4          # 4 longs + 4 shorts per session, comfortably over the floor


def _pair_line(seat, sess, direction, offset, index):
    """One PAIR line in the shape `execution_verify --dump-pairs` emits.

    `basis` is written as 0.0 so `d_e` and the recovered tick size stay exactly consistent —
    the harness re-derives tick size from `d_e = bt_dir*((lv_e - basis) - bt_e)/tick_size`.
    """
    bt_dir = 1.0 if direction == "L" else -1.0
    lv_e = BT_ENTRY + offset
    d_e = bt_dir * (lv_e - BT_ENTRY) / TICK
    return (f"PAIR seat={seat} sess={sess} tier=T2 dir={direction} basis=0 "
            f"bt_e={BT_ENTRY:.6g} lv_e={lv_e:.6g} bt_x={BT_ENTRY + 5:.6g} "
            f"lv_x={lv_e + 5:.6g} d_e={d_e:+.4f} d_x=+0.0000 "
            f"bt_t={1000.0 + 60.0 * index:.1f} lv_t={1005.0 + 60.0 * index:.1f}")


def _dump(direction_driven, seed=11):
    """N sessions of 4 longs + 4 shorts.

    direction_driven=True : the entry offset is +2.5 for longs and -2.5 for shorts, i.e. a real
                            market-frame offset the direction split can recover.
    direction_driven=False: the SAME offsets are drawn from one pool independent of direction —
                            same spread, same magnitudes, no direction structure at all.
    """
    rng = random.Random(seed)
    lines = []
    for session in range(N_SESSIONS):
        sess = f"2026-08-{(session % 28) + 1:02d}"
        offsets = []
        for _ in range(PER_DIRECTION):
            offsets.append(("L", +2.5 + rng.gauss(0, 0.2)))
            offsets.append(("S", -2.5 + rng.gauss(0, 0.2)))
        if not direction_driven:
            # Break ONLY the direction<->offset correlation. The multiset of offsets and the
            # per-direction counts are untouched, so the two dumps differ in nothing else.
            shuffled = [value for _, value in offsets]
            rng.shuffle(shuffled)
            offsets = [(label, shuffled[i]) for i, (label, _) in enumerate(offsets)]
        for index, (label, offset) in enumerate(offsets):
            lines.append(_pair_line(f"70{session}", sess, label, offset, index))
    return lines


def _score(lines, tmp_path, name, **overrides):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rows = sbn.enrich(sbn.parse_pair_lines(path.read_text(encoding="utf-8").splitlines()))
    sessions = {}
    for rec in rows:
        sessions.setdefault((rec["seat"], rec["sess"]), []).append(rec)
    candidate = sbn.CANDIDATES["direction"](sessions)
    floor = overrides.get("floor", 3)
    draws = overrides.get("draws", 300)
    observed = sbn.score_split(sessions, candidate, floor)
    null = [sbn.score_split(sessions, sbn.size_matched_null(sessions, candidate, d), floor)
            for d in range(draws)]
    p_median = sum(1 for n in null if n[0] <= observed[0]) / draws
    p_p95 = sum(1 for n in null if n[1] <= observed[1]) / draws
    return observed, p_median, p_p95, str(path)


# ── The harness must SEE real structure ───────────────────────────────────────────────────
def test_a_dump_whose_offset_really_tracks_direction_beats_the_null(tmp_path):
    observed, p_median, _p95, _path = _score(_dump(True), tmp_path, "real.txt")
    # The direction split removes a 10-tick offset that the session-wide median cancels away.
    assert observed[0] < 1.0, observed
    assert p_median < 0.05, p_median


# ── ...and must NOT see structure that is only extra degrees of freedom (the #1525 case) ──
def test_a_dump_with_no_direction_structure_does_not_beat_the_null(tmp_path):
    """Same offsets, same group sizes, correlation with direction removed.

    The direction split still shrinks the residuals here — that is exactly the artifact — so a
    harness comparing it against the SESSION-WIDE basis would call it a win. Compared against a
    size-matched random split it must not be distinguishable.
    """
    observed, p_median, _p95, _path = _score(_dump(False), tmp_path, "noise.txt")
    session_wide = sbn.score_split(
        {k: v for k, v in _sessions_of(_dump(False)).items()}, lambda k, i: "all", 3)
    # The split really does look better than the deployed single median — the trap.
    assert observed[0] < session_wide[0], (observed, session_wide)
    # And it is nonetheless indistinguishable from a meaningless split.
    assert p_median > 0.05, p_median


def _sessions_of(lines):
    rows = sbn.enrich(sbn.parse_pair_lines(lines))
    sessions = {}
    for rec in rows:
        sessions.setdefault((rec["seat"], rec["sess"]), []).append(rec)
    return sessions


# ── Fairness of the comparison ────────────────────────────────────────────────────────────
def test_the_null_preserves_the_candidate_group_sizes_exactly():
    sessions = _sessions_of(_dump(True))
    candidate = sbn.CANDIDATES["direction"](sessions)
    null = sbn.size_matched_null(sessions, candidate, seed=3)
    for key, pairs in sessions.items():
        def counts(labeler):
            out = {}
            for index in range(len(pairs)):
                out[labeler(key, index)] = out.get(labeler(key, index), 0) + 1
            return sorted(out.values())
        assert counts(candidate) == counts(null), key


def test_the_floor_is_applied_to_the_null_as_well_as_the_candidate():
    """A floor applied to one arm only would hand the candidate a free win."""
    sessions = _sessions_of(_dump(True))
    candidate = sbn.CANDIDATES["direction"](sessions)
    # Floor above every group size -> nobody may carry their own basis, so BOTH arms collapse
    # onto the session-wide basis and must score identically.
    huge = PER_DIRECTION + 1
    observed = sbn.score_split(sessions, candidate, huge)
    drawn = sbn.score_split(sessions, sbn.size_matched_null(sessions, candidate, 0), huge)
    assert observed == drawn
    assert observed[2] == 0  # groups_used


# ── CLI contract ──────────────────────────────────────────────────────────────────────────
def test_cli_exit_status_reports_the_verdict(tmp_path, capsys):
    real = tmp_path / "real_cli.txt"
    real.write_text("\n".join(_dump(True)) + "\n", encoding="utf-8")
    assert sbn.main([str(real), "--draws", "200", "--json"]) == 0
    payload = capsys.readouterr().out
    assert '"beats_null": true' in payload
    assert '"candidate": "direction"' in payload


def test_cli_rejects_a_capture_with_no_pair_lines(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("execution_verify: per-seat execution-fidelity scorer\n", encoding="utf-8")
    assert sbn.main([str(empty)]) == 2


# ── #1246's FP/FN guardrail against the labeled corpus ────────────────────────────────────
_CORPUS = os.path.join(_SCRIPTS, "__fixtures__", "fidelity_corpus",
                       "corpus_2026-07-27_43seat.jsonl")


def test_corpus_crossings_match_an_independent_recomputation_from_the_raw_rows():
    """Cross-check the crossing counts against a from-scratch derivation.

    Deliberately NOT `collateral == genuine + flip`: that is `score_corpus`'s own definition
    restated, so it would hold even if every crossing count were wrong. This recomputes each
    label's band crossings straight from the corpus JSON, without touching `score_corpus`'s
    grouping or basis code, and requires the two to agree.
    """
    import json as _json
    from collections import defaultdict as _dd

    rows = [_json.loads(line) for line in open(_CORPUS, encoding="utf-8") if line.strip()]
    sessions = _dd(list)
    for row in rows:
        sessions[(row["seat_id"], row["session_date"])].append(row)

    def _med(values):
        ordered = sorted(values)
        n = len(ordered)
        return 0.0 if not n else (ordered[n // 2] if n % 2 else
                                  (ordered[n // 2 - 1] + ordered[n // 2]) / 2)

    expected = _dd(lambda: {"breach_to_pass": 0, "pass_to_breach": 0})
    for pairs in sessions.values():
        diffs = [p["inputs"]["lv_e"] - p["inputs"]["bt_e"] for p in pairs]
        session_basis = _med(diffs)
        by_dir = _dd(list)
        for p in pairs:
            by_dir[p["direction"]].append(p)
        for members in by_dir.values():
            if len(by_dir) > 1 and len(members) >= 3:
                basis = _med([p["inputs"]["lv_e"] - p["inputs"]["bt_e"] for p in members])
            else:
                basis = session_basis
            for p in members:
                sign = 1.0 if p["bt_dir"] == 1 else -1.0
                tick, band = p["inputs"]["tick_size"], p["inputs"]["band_ticks"]
                before = abs(sign * ((p["inputs"]["lv_e"] - session_basis)
                                     - p["inputs"]["bt_e"]) / tick)
                after = abs(sign * ((p["inputs"]["lv_e"] - basis) - p["inputs"]["bt_e"]) / tick)
                if before > band >= after:
                    expected[p["label"]]["breach_to_pass"] += 1
                elif after > band >= before:
                    expected[p["label"]]["pass_to_breach"] += 1

    report = sbn.score_corpus(sbn.load_corpus(_CORPUS), floor=3)
    assert set(report["labels"]) == {"BRACKET_FLIP", "FRAME_OFFSET", "GENUINE_SLIPPAGE"}
    # Every labeled row is accounted for exactly once.
    assert sum(stats["n"] for stats in report["labels"].values()) == len(rows)
    for label, stats in report["labels"].items():
        assert stats["breach_to_pass"] == expected[label]["breach_to_pass"], label
        assert stats["pass_to_breach"] == expected[label]["pass_to_breach"], label


def test_the_measured_verdict_on_this_corpus_vintage_is_a_failure():
    """Regression pin on the #1525 finding, so a future change cannot quietly reverse it.

    Measured 2026-08-09 on the frozen 2026-07-27 vintage: 23 intended FRAME_OFFSET fixes
    against 49 crossings on labels that must not move (ratio 2.13). If a later change to the
    basis or the corpus makes this pass, that is a result worth re-reading, not a flake.
    """
    report = sbn.score_corpus(sbn.load_corpus(_CORPUS), floor=3)
    assert report["intended_frame_offset_fixes"] == 23
    assert report["labels"]["GENUINE_SLIPPAGE"]["breach_to_pass"] == 20
    assert report["labels"]["GENUINE_SLIPPAGE"]["pass_to_breach"] == 24
    assert report["collateral_ratio"] > 1.0
    assert sbn.main(["--corpus", _CORPUS]) == 1


def test_a_higher_floor_shrinks_the_collateral_because_fewer_groups_move():
    """Sanity on the floor's direction: a floor nobody clears is a no-op on every label."""
    report = sbn.score_corpus(sbn.load_corpus(_CORPUS), floor=10_000)
    for stats in report["labels"].values():
        assert stats["breach_to_pass"] == 0
        assert stats["pass_to_breach"] == 0
        assert stats["median_before_ticks"] == stats["median_after_ticks"]
