"""Epic #1095: tests for the within-session basis-drift null control.

Stdlib-only: no database, no bar cache, no pandas.

The load-bearing tests are the ones that try to make the tool report a finding it should not.
Two of them come straight from defects this tool hit while it was being built:

  * `test_null_is_blind_to_time_for_every_model` — the first cut permuted the LIST ORDER of a
    session's pairs. `basis_local`/`basis_blocks` read position, so that blinded them; but
    `basis_linear` reads each pair's own timestamp, which travels WITH the pair, so its null
    draws were bit-identical to the candidate and it scored p = 1.0000 on all three statistics
    by construction. A null that cannot reject is worse than no null: it launders the claim.
  * `test_drift_report_withholds_p95_it_cannot_compute` — the shared `_p95` is an index-based
    order statistic, so on two values it returns the SMALLER, printing a "p95" below the median.
"""

from __future__ import annotations

import json
import random
import os
import subprocess
import sys
import textwrap

import pytest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)

import score_basis_drift_null as mod  # noqa: E402
import score_basis_split_null as split_mod  # noqa: E402

TOOL = os.path.join(SCRIPTS, "score_basis_drift_null.py")


# ---------------------------------------------------------------- helpers

def _pair(seat, sess, bt_t, bt_e, lv_e, tick=1.0, direction="L"):
    """One PAIR dump line whose `d_e` is consistent with a zero basis.

    `enrich` recovers the tick size by inverting the dump's own identity, so `d_e` has to be
    the real delta or the recovered tick size is wrong.
    """
    bt_dir = 1.0 if direction == "L" else -1.0
    d_e = bt_dir * ((lv_e - 0.0) - bt_e) / tick
    return (f"PAIR seat={seat} sess={sess} tier=T2 dir={direction} basis=0 "
            f"bt_e={bt_e} lv_e={lv_e} bt_x={bt_e} lv_x={lv_e} "
            f"d_e={d_e:+.4f} d_x=+0.0 d_x_adj=+0.0 d_e_gate={d_e:+.4f} d_x_gate=+0.0 "
            f"bt_leg=OTHER lv_leg=OTHER flip=0 flip_excluded=0 divergent=0 "
            f"bt_t={bt_t} lv_t={bt_t} dt_s=0.0 late_entry=0 entry_lateness_s=+0.0")


def _drifting_session(seat="1", sess="2026-06-10", n=12, slope=1.0):
    """A session whose frame offset walks linearly with time and nothing else moves."""
    lines = []
    for i in range(n):
        offset = slope * i
        lines.append(_pair(seat, sess, bt_t=1000.0 + 60 * i, bt_e=100.0, lv_e=100.0 + offset))
    return lines


def _rows(lines):
    rows = mod.enrich(mod.parse_pair_lines(lines))
    for row in rows:
        row["_t"] = mod.pair_time(row)
    return rows


def _write(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- models

def test_every_model_falls_back_to_the_deployed_basis_when_it_cannot_fit():
    # Three pairs cannot support a 5-block, a 4-neighbour window, or a 5-pair trend. Falling
    # back to the session median is what makes candidate and null identical on such a session
    # rather than one arm quietly getting a different rule.
    ordered = mod.order_session(_rows(_drifting_session(n=3)))
    expected = mod.basis_session_wide(ordered)
    for name, model in mod.MODELS.items():
        assert model(ordered) == expected, name


def test_local_basis_never_reads_the_pair_it_is_scoring():
    # The fail-open property, stated as the only thing that proves it: a pair's own fill must
    # not be able to MOVE its own band centre. (Value equality is not the test — on a linear
    # ramp the leave-one-out median of a symmetric window legitimately equals the excluded
    # pair's diff.) A self-inclusive window would let a bad fill drag the centre toward
    # itself, and at window 1 set the centre to it: delta 0.0, band passed unconditionally.
    lines = _drifting_session(n=12, slope=5.0)
    clean = mod.basis_local(mod.order_session(_rows(lines)), window=4)
    wild = list(lines)
    wild[6] = _pair("1", "2026-06-10", bt_t=1000.0 + 60 * 6, bt_e=100.0, lv_e=9999.0)
    moved = mod.basis_local(mod.order_session(_rows(wild)), window=4)
    assert moved[6] == clean[6], "a pair moved its own band centre"
    # Its neighbours legitimately see it — that is what makes the estimate local at all.
    assert moved[5] != clean[5]


def test_local_window_is_clamped_below_its_safety_floor():
    ordered = mod.order_session(_rows(_drifting_session(n=12)))
    assert mod.basis_local(ordered, window=0) == mod.basis_local(ordered,
                                                                 window=mod.MIN_LOCAL_WINDOW)
    ordered_b = mod.order_session(_rows(_drifting_session(n=12)))
    assert mod.basis_blocks(ordered_b, block_size=1) == mod.basis_blocks(
        ordered_b, block_size=mod.MIN_BLOCK_SIZE)


def test_linear_tracks_a_planted_drift():
    ordered = mod.order_session(_rows(_drifting_session(n=12, slope=2.0)))
    bases = mod.basis_linear(ordered)
    # The planted frame walks 0 -> 22 across the session; the fitted basis must follow it, and
    # the residual against it must be far smaller than against one session-wide median.
    residual_linear = max(abs(p["raw_diff"] - b) for p, b in zip(ordered, bases))
    session = mod.basis_session_wide(ordered)
    residual_flat = max(abs(p["raw_diff"] - b) for p, b in zip(ordered, session))
    assert residual_linear < 1e-6 < residual_flat


def test_theil_sen_ignores_a_single_wild_outlier():
    times = [float(i) for i in range(10)]
    values = [2.0 * t for t in times]
    values[4] = 900.0
    slope, _ = mod._theil_sen(times, values)
    assert abs(slope - 2.0) < 0.5


# ---------------------------------------------------------------- the null

def test_null_is_blind_to_time_for_every_model():
    """Regression: a null draw must actually differ from the candidate, for EVERY model.

    `basis_linear` reads the timestamp off the pair, so a null built by shuffling the LIST
    leaves it bit-identical to the candidate and it can never be rejected. The null permutes
    the timestamps instead, which blinds a model whichever axis it reads.
    """
    sessions = {("1", "2026-06-10"): _rows(_drifting_session(n=14, slope=3.0))}
    for name, model in mod.MODELS.items():
        candidate = mod.score_model(sessions, model, {}, 32.0)
        draws = [mod.score_model(sessions, model, {}, 32.0, shuffle_seed=seed)
                 for seed in range(12)]
        assert any(draw != candidate for draw in draws), (
            f"{name}: every null draw reproduced the candidate exactly — the null is a no-op")


def test_null_draws_are_reproducible_from_their_seed():
    sessions = {("1", "2026-06-10"): _rows(_drifting_session(n=14, slope=3.0))}
    first = mod.score_model(sessions, mod.basis_linear, {}, 32.0, shuffle_seed=7)
    again = mod.score_model(sessions, mod.basis_linear, {}, 32.0, shuffle_seed=7)
    assert first == again


def test_the_null_does_not_change_the_pairs_it_scores():
    # The permutation must move TIMESTAMPS, never the fills: a null arm that also permuted
    # `lv_e`/`bt_e` would be scoring a different population from the candidate.
    rows = _rows(_drifting_session(n=10, slope=2.0))
    before = [(r["lv_e"], r["bt_e"], r["raw_diff"], r["_t"]) for r in rows]
    mod.score_model({("1", "s"): rows}, mod.basis_linear, {}, 32.0, shuffle_seed=3)
    assert [(r["lv_e"], r["bt_e"], r["raw_diff"], r["_t"]) for r in rows] == before


def test_planted_drift_beats_its_null_and_pure_noise_does_not(tmp_path):
    # Positive control: a session whose frame genuinely walks must be detectable...
    drifting = []
    for seat in range(6):
        drifting += _drifting_session(seat=str(seat), n=14, slope=3.0)
    path = _write(tmp_path, "drift.log", drifting)
    out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                          "--draws", "200", "--json"], capture_output=True, text=True)
    verdict = json.loads(out.stdout)
    assert verdict["p"]["p95"] < 0.05
    assert out.returncode == 0

    # ...and the same data with its time structure destroyed at SOURCE must not be, however
    # many parameters the model fits. This is the negative control on the control: the scrambled
    # input is one draw from the null's own distribution, so its p is uniform and a single seed
    # would false-positive about 5% of the time. Three independent scrambles, majority verdict.
    verdicts = []
    for seed in (11, 12, 13):
        rng = random.Random(seed)
        noise = []
        for seat in range(6):
            session = _drifting_session(seat=str(seat), n=14, slope=3.0)
            stamps = [line.split("bt_t=")[1].split()[0] for line in session]
            scrambled = list(stamps)
            rng.shuffle(scrambled)
            noise += [line.replace(f"bt_t={old} ", f"bt_t={new} ")
                      for line, old, new in zip(session, stamps, scrambled)]
        path = _write(tmp_path, f"noise{seed}.log", noise)
        out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                              "--draws", "200", "--json"], capture_output=True, text=True)
        verdicts.append(json.loads(out.stdout)["p"]["p95"])
    assert sum(1 for p in verdicts if p >= 0.05) >= 2, verdicts


# ---------------------------------------------------------------- population accounting

def test_undated_pairs_are_excluded_from_every_arm_and_counted(tmp_path):
    lines = _drifting_session(n=12)
    lines.append(_pair("1", "2026-06-10", bt_t="None", bt_e=100.0, lv_e=180.0))
    path = _write(tmp_path, "mixed.log", lines)
    out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                          "--draws", "20", "--allow-undated", "--json"],
                         capture_output=True, text=True)
    verdict = json.loads(out.stdout)
    assert verdict["undated_pairs_excluded"] == 1
    assert verdict["undated_acknowledged"] is True
    # The undated pair is a 80-tick outlier: if it had leaked into the deployed baseline but
    # not the candidate (or the reverse), the comparison would be between two populations.
    assert verdict["pairs_scored"] == 12


def test_score_refuses_a_quotable_null_verdict_when_any_pair_is_undated(tmp_path):
    # #1574: removing most timestamps can make a time-model result look stronger, so the CLI
    # must refuse before it computes any null draws or emits a JSON artifact to quote.
    lines = _drifting_session(n=12)
    lines.append(_pair("1", "2026-06-10", bt_t="None", bt_e=100.0, lv_e=180.0))
    path = _write(tmp_path, "undated.log", lines)
    out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                          "--draws", "5", "--json"], capture_output=True, text=True)
    assert out.returncode == 2
    assert out.stdout == ""
    assert "1 undated pairs; 12 dated pairs would be scored" in out.stderr
    assert "--allow-undated" in out.stderr


def test_fitted_only_drops_sessions_the_model_leaves_alone(tmp_path):
    lines = _drifting_session(seat="1", n=12) + _drifting_session(seat="2", n=3)
    path = _write(tmp_path, "mixed.log", lines)
    out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                          "--draws", "20", "--json"], capture_output=True, text=True)
    verdict = json.loads(out.stdout)
    assert verdict["sessions_in_dump"] == 2
    assert verdict["sessions_scored"] == 1


def test_session_selection_cannot_be_changed_by_the_permutation():
    """The scored population must be a function of session SIZE, not of the time structure.

    Selecting on "does the fit differ from the session median?" would choose the candidate's
    population using the very thing under test, and hand the null a population picked for it.
    """
    sessions = {}
    for index in range(8):
        rows = _rows(_drifting_session(seat=str(index), n=6 + index, slope=index))
        sessions[(str(index), "s")] = rows
    for candidate, params in (("linear", {"min_pairs": 5}),
                              ("blocks", {"block_size": 3}),
                              ("local", {"window": 4})):
        chosen = set(fitted := mod.fitted_sessions(sessions, candidate, params))
        # Scramble every session's timestamps and re-select: the set must be identical.
        scrambled = {}
        rng = random.Random(5)
        for key, pairs in sessions.items():
            stamps = [p["_t"] for p in pairs]
            rng.shuffle(stamps)
            scrambled[key] = [dict(p, _t=t) for p, t in zip(pairs, stamps)]
        assert set(mod.fitted_sessions(scrambled, candidate, params)) == chosen, candidate
        assert fitted, candidate


def test_p_value_cannot_report_zero_and_is_bonferroni_corrected(tmp_path):
    # A permutation p of exactly 0 overstates the evidence: the observed arrangement is itself
    # one draw. The floor is 1/(draws+1), and three statistics are tested per run.
    path = _write(tmp_path, "d.log", sum((_drifting_session(seat=str(s), n=14, slope=3.0)
                                          for s in range(6)), []))
    out = subprocess.run([sys.executable, TOOL, "score", path, "--candidate", "linear",
                          "--draws", "100", "--json"], capture_output=True, text=True)
    verdict = json.loads(out.stdout)
    assert min(verdict["p"].values()) >= 1 / 101
    assert verdict["per_statistic_alpha_bonferroni"] == pytest.approx(0.05 / 3)
    assert verdict["statistics_tested"] == ["median", "p95", "tail_rate"]


def test_empty_or_untimed_input_is_a_usage_error_not_a_verdict(tmp_path):
    path = _write(tmp_path, "empty.log", ["SUMMARY total=0"])
    out = subprocess.run([sys.executable, TOOL, "score", path, "--draws", "5"],
                         capture_output=True, text=True)
    assert out.returncode == 2


def test_draws_must_be_positive(tmp_path):
    path = _write(tmp_path, "d.log", _drifting_session(n=12))
    out = subprocess.run([sys.executable, TOOL, "score", path, "--draws", "0"],
                         capture_output=True, text=True)
    assert out.returncode == 2


# ---------------------------------------------------------------- corpus guardrail

def _corpus(tmp_path, rows):
    path = tmp_path / "corpus.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return str(path)


def _corpus_row(seat, sess, bt_t, label, bt_e, lv_e, band=8.0, tick=1.0):
    return {"seat_id": seat, "session_date": sess, "label": label, "direction": "LONG",
            "bt_dir": 1, "timing": {"bt_t": bt_t},
            "inputs": {"bt_e": bt_e, "lv_e": lv_e, "tick_size": tick, "band_ticks": band}}


def test_corpus_mode_counts_lost_slippage_detections(tmp_path):
    # A session where the frame walks, plus one genuinely bad fill riding along with it. A
    # drift-tracking basis that absorbs the bad fill into the frame stops flagging it — that is
    # the failure mode #1246's guardrail exists to price, and it must appear as breach->pass on
    # GENUINE_SLIPPAGE, not be silently netted against the frame fixes.
    rows = []
    for i in range(10):
        rows.append(_corpus_row("1", "2026-06-10", 1000.0 + 60 * i, "FRAME_OFFSET",
                                100.0, 100.0 + 20.0 * i))
    rows.append(_corpus_row("1", "2026-06-10", 1000.0 + 60 * 10, "GENUINE_SLIPPAGE",
                            100.0, 100.0 + 20.0 * 10 + 3.0))
    report = mod.score_corpus(mod.load_corpus(_corpus(tmp_path, rows)),
                              mod.basis_linear, {})
    assert report["labels"]["FRAME_OFFSET"]["breach_to_pass"] > 0
    assert report["labels"]["GENUINE_SLIPPAGE"]["breach_to_pass"] == 1
    assert report["collateral_label_crossings"] >= 1


def test_corpus_mode_charges_newly_manufactured_frame_offset_breaches(tmp_path):
    """A model that CREATES frame-offset breaches must be charged for them.

    The sibling split tool counts only `FRAME_OFFSET breach->pass` as intended and ignores
    `FRAME_OFFSET pass->breach` entirely, so a model could manufacture new breaches on the very
    label it exists to fix, land one intended correction and report a collateral ratio of 0.0.
    """
    rows = []
    # Nine clean, on-frame pairs and one true frame offset the model can correct...
    for i in range(9):
        rows.append(_corpus_row("1", "2026-06-10", 1000.0 + 60 * i, "FRAME_OFFSET",
                                100.0, 100.0))
    rows.append(_corpus_row("1", "2026-06-10", 1000.0 + 60 * 9, "FRAME_OFFSET",
                            100.0, 100.0 + 40.0))
    report = mod.score_corpus(rows_with_time := mod.load_corpus(_corpus(tmp_path, rows)),
                              mod.basis_local, {"window": 2})
    labels = report["labels"]["FRAME_OFFSET"]
    manufactured = labels["pass_to_breach"]
    assert manufactured > 0, "fixture did not manufacture a breach; test is vacuous"
    assert report["collateral_label_crossings"] >= manufactured
    assert len(rows_with_time) == 10


def test_corpus_mode_reports_undated_rows_rather_than_scoring_them(tmp_path):
    rows = [_corpus_row("1", "2026-06-10", 1000.0 + 60 * i, "FRAME_OFFSET", 100.0,
                        100.0 + 20.0 * i) for i in range(6)]
    rows.append({"seat_id": "1", "session_date": "2026-06-10", "label": "FRAME_OFFSET",
                 "direction": "LONG", "bt_dir": 1,
                 "inputs": {"bt_e": 100.0, "lv_e": 900.0, "tick_size": 1.0,
                            "band_ticks": 8.0}})
    report = mod.score_corpus(mod.load_corpus(_corpus(tmp_path, rows)), mod.basis_linear, {})
    assert report["undated_rows"] == 1
    assert sum(stats["n"] for stats in report["labels"].values()) == 6


def test_corpus_refuses_undated_genuine_slippage_that_would_launder_the_guardrail(tmp_path):
    # #1574's reproduced fail-open: the dated frame offsets give linear an apparently safe
    # ratio, while the missing timestamps hide real GENUINE_SLIPPAGE detections from the only
    # corpus gate deciding whether this basis model may be enabled.
    rows = [_corpus_row("1", "2026-06-10", 1000.0 + 60 * i, "FRAME_OFFSET", 100.0,
                        100.0 + 20.0 * i) for i in range(10)]
    for _ in range(3):
        slippage = _corpus_row("1", "2026-06-10", None, "GENUINE_SLIPPAGE", 100.0, 900.0)
        del slippage["timing"]
        rows.append(slippage)
    path = _corpus(tmp_path, rows)
    refused = subprocess.run([sys.executable, TOOL, "corpus", path, "--candidate", "linear",
                              "--json"], capture_output=True, text=True)
    assert refused.returncode == 2
    assert refused.stdout == ""
    assert "3 undated labeled rows; 10 dated labeled rows would be scored" in refused.stderr

    acknowledged = subprocess.run([sys.executable, TOOL, "corpus", path, "--candidate",
                                   "linear", "--allow-undated", "--json"],
                                  capture_output=True, text=True)
    report = json.loads(acknowledged.stdout)
    assert acknowledged.returncode == 0
    assert report["collateral_ratio"] == 0.0
    assert report["undated_acknowledged"] is True
    assert report["rows_scored"] == 10


def test_shared_corpus_loader_still_accepts_rows_with_no_timing(tmp_path):
    # `score_basis_drift_null` needed `load_corpus` to carry bt_t. A split never reads the
    # clock, so making timing REQUIRED there would have silently shrunk the sibling tool's
    # population — the #1552 partial-mapping failure mode.
    rows = [_corpus_row("1", "2026-06-10", 1000.0, "FRAME_OFFSET", 100.0, 120.0)]
    del rows[0]["timing"]
    loaded = split_mod.load_corpus(_corpus(tmp_path, rows))
    assert len(loaded) == 1
    assert loaded[0]["bt_t"] is None


# ---------------------------------------------------------------- drift report

def test_drift_report_measures_the_planted_displacement():
    rows = _rows(_drifting_session(n=11, slope=2.0))
    # 10 intervals x 2.0 price units, tick size 1.0 -> 20 ticks of displacement.
    assert abs(mod.session_drift_ticks(mod.order_session(rows)) - 20.0) < 1e-6


def test_drift_report_withholds_p95_it_cannot_compute():
    sessions = {("1", f"d{i}"): _rows(_drifting_session(seat="1", sess=f"d{i}", n=6, slope=i + 1))
                for i in range(2)}
    row = mod.drift_report(sessions, 32.0)[0]
    assert row["median_session_drift_ticks"] is not None
    assert row["p95_session_drift_ticks"] is None, "a 2-session p95 is not a tail"


def test_drift_report_is_read_only_and_needs_no_null(tmp_path):
    path = _write(tmp_path, "d.log", _drifting_session(n=12))
    out = subprocess.run([sys.executable, TOOL, "drift", path, "--json"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    report = json.loads(out.stdout)
    assert report["seats"][0]["pairs"] == 12


def test_drift_refuses_a_quotable_report_when_any_pair_is_undated(tmp_path):
    lines = _drifting_session(n=12)
    lines.append(_pair("1", "2026-06-10", bt_t="None", bt_e=100.0, lv_e=180.0))
    path = _write(tmp_path, "undated.log", lines)
    out = subprocess.run([sys.executable, TOOL, "drift", path, "--json"],
                         capture_output=True, text=True)
    assert out.returncode == 2
    assert out.stdout == ""
    assert "1 undated pairs; 12 dated pairs would be scored" in out.stderr


def test_fully_dated_cli_runs_remain_eligible_and_acknowledge_no_truncation(tmp_path):
    dump = _write(tmp_path, "dated.log", _drifting_session(n=12))
    score = subprocess.run([sys.executable, TOOL, "score", dump, "--candidate", "linear",
                            "--draws", "5", "--json"], capture_output=True, text=True)
    score_report = json.loads(score.stdout)
    assert score.returncode in (0, 1)
    assert score_report["undated_acknowledged"] is False

    corpus = _corpus(tmp_path, [_corpus_row("1", "2026-06-10", 1000.0, "FRAME_OFFSET",
                                            100.0, 120.0)])
    corpus_run = subprocess.run([sys.executable, TOOL, "corpus", corpus, "--json"],
                                capture_output=True, text=True)
    corpus_report = json.loads(corpus_run.stdout)
    assert corpus_run.returncode in (0, 1)
    assert corpus_report["undated_acknowledged"] is False
    assert corpus_report["rows_scored"] == 1

    drift = subprocess.run([sys.executable, TOOL, "drift", dump, "--json"],
                           capture_output=True, text=True)
    drift_report = json.loads(drift.stdout)
    assert drift.returncode == 0
    assert drift_report["undated_acknowledged"] is False
