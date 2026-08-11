"""#1552 (epic #1095): tests for the instrument-stratification null control.

Every test here runs on a stdlib-only interpreter: no database, no bar cache, no pandas. The
`measure-scale` mode is the only thing that needs pandas and it is exercised only through its
input-validation path, which is reached before the lazy import.

The load-bearing tests are the ones that try to make the tool report a finding it should not:
a grouping that is really about seats must fail the null, and a threshold change must not be
scoreable on rows whose instrument is unknown.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)

import score_fill_delta_instrument_null as mod  # noqa: E402

TOOL = os.path.join(SCRIPTS, "score_fill_delta_instrument_null.py")


# ---------------------------------------------------------------- inputs

def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return str(path)


def test_seat_instrument_csv_keeps_seat_ids_as_strings(tmp_path):
    path = _write(tmp_path, "seats.csv", """
        seat,symbol,tick_size
        253,GC,0.1
        785,ES,0.25
    """)
    mapping = mod.load_seat_instruments(path)
    assert mapping == {"253": "GC", "785": "ES"}
    # The dump carries seat ids as strings; an int key would match nothing.
    assert all(isinstance(k, str) for k in mapping)


def test_scale_csv_refuses_non_positive_ticks_per_minute(tmp_path):
    path = _write(tmp_path, "scale.csv", """
        symbol,ticks_per_minute
        NQ,46
        BAD,0
        WORSE,-3
        JUNK,notanumber
    """)
    assert mod.load_scale(path) == {"NQ": 46.0}


def test_measure_scale_refuses_a_two_column_mapping(tmp_path, capsys):
    """Without tick sizes there is no ticks-per-minute, so it must stop before importing pandas."""
    seats = _write(tmp_path, "seats.csv", "253,GC\n")
    rc = mod.main(["measure-scale", "--seat-instrument", seats, "--cache", str(tmp_path)])
    assert rc == 2
    assert "tick sizes" in capsys.readouterr().err


# ---------------------------------------------------------------- statistics

def test_group_stats_tail_rate_is_strictly_above_the_threshold():
    stats = mod.group_stats({"NQ": [31.9, 32.0, 32.1]}, threshold_ticks=32.0)
    # 32.0 is not a breach: the deployed gate fails when the measure EXCEEDS the threshold.
    assert stats["NQ"]["tail_rate"] == pytest.approx(1 / 3)


def test_spread_statistic_excludes_undersized_groups():
    stats = {
        "BIG": {"n": 100, "tail_rate": 0.10},
        "ALSOBIG": {"n": 100, "tail_rate": 0.40},
        "TINY": {"n": 1, "tail_rate": 1.00},
    }
    # TINY would set the max at 1.00 and inflate the spread to 0.90 if it counted.
    assert mod.spread_statistic(stats, "tail_rate", min_pairs=15) == pytest.approx(0.30)


def test_spread_statistic_is_zero_with_fewer_than_two_measured_groups():
    stats = {"BIG": {"n": 100, "tail_rate": 0.5}, "TINY": {"n": 2, "tail_rate": 0.0}}
    assert mod.spread_statistic(stats, "tail_rate", min_pairs=15) == 0.0


# ---------------------------------------------------------------- the null control

def _seat_deltas(spec):
    """{seat: [deltas]} from {seat: (n_over_threshold, n_under)}."""
    return {seat: [100.0] * over + [1.0] * under for seat, (over, under) in spec.items()}


def test_real_instrument_stratification_beats_the_seat_permutation_null():
    """Every seat of one instrument bad, every seat of the other clean -> the label means something."""
    seat_deltas = _seat_deltas({
        "1": (20, 20), "2": (20, 20), "3": (20, 20), "4": (20, 20),
        "5": (0, 40), "6": (0, 40), "7": (0, 40), "8": (0, 40),
    })
    seat_instrument = {s: ("NQ" if int(s) <= 4 else "ES") for s in seat_deltas}
    out = mod.seat_permutation_null(seat_deltas, seat_instrument, 32.0, "tail_rate",
                                    min_pairs=15, draws=500, seed=7)
    assert out["observed"] == pytest.approx(0.5)
    assert out["p"] < 0.05


def test_a_grouping_that_is_really_about_ONE_seat_fails_the_null():
    """The confound this control exists for.

    One extreme seat, alone in its bucket, against seven ordinary ones. The between-group spread
    is maximal — but the bucket holds exactly one seat, so a random reassignment reproduces the
    whole finding every time that seat happens to land there. The label explains nothing the
    seats did not already, and the p-value says so: it is roughly 1-in-8, the odds of drawing
    that seat, and it never clears the 0.05 bar the genuine stratification above clears.
    """
    seat_deltas = _seat_deltas({
        "1": (40, 0),
        "2": (0, 40), "3": (0, 40), "4": (0, 40), "5": (0, 40),
        "6": (0, 40), "7": (0, 40), "8": (0, 40),
    })
    seat_instrument = {s: ("LONE" if s == "1" else "REST") for s in seat_deltas}
    out = mod.seat_permutation_null(seat_deltas, seat_instrument, 32.0, "tail_rate",
                                    min_pairs=15, draws=500, seed=7)
    assert out["observed"] == pytest.approx(1.0)
    assert out["p"] > 0.05
    assert out["p"] == pytest.approx(0.125, abs=0.05)


def test_permutation_p_is_never_exactly_zero():
    """(hits + 1) / (draws + 1): a finite permutation cannot measure p = 0."""
    seat_deltas = _seat_deltas({str(i): ((40, 0) if i <= 3 else (0, 40)) for i in range(1, 7)})
    seat_instrument = {s: ("A" if int(s) <= 3 else "B") for s in seat_deltas}
    out = mod.seat_permutation_null(seat_deltas, seat_instrument, 32.0, "tail_rate",
                                    min_pairs=15, draws=100, seed=3)
    assert out["p"] >= 1 / 101
    assert out["p"] > 0.0


def test_null_is_deterministic_under_a_fixed_seed():
    seat_deltas = _seat_deltas({str(i): ((30, 10) if i <= 4 else (5, 35)) for i in range(1, 9)})
    seat_instrument = {s: ("A" if int(s) <= 4 else "B") for s in seat_deltas}
    kw = dict(threshold_ticks=32.0, key="tail_rate", min_pairs=15, draws=200, seed=99)
    first = mod.seat_permutation_null(seat_deltas, seat_instrument, **kw)
    second = mod.seat_permutation_null(seat_deltas, seat_instrument, **kw)
    assert first == second


def test_null_permutes_whole_seats_not_individual_pairs():
    """A seat's pairs must stay together, or the control answers a different question.

    Four all-bad and four all-clean seats, in buckets of four. A PAIR-level shuffle would mix
    every bucket to a tail rate of ~0.5 and drive the spread to ~0 on essentially every draw.
    Under a SEAT-level permutation the buckets stay lumpy — the null's own p95 spread is 0.5,
    i.e. a typical draw still separates the buckets by a 3:1 split of bad seats. A null that
    can produce a large spread by itself is the whole point of using one.
    """
    seat_deltas = _seat_deltas({str(i): ((40, 0) if i <= 4 else (0, 40)) for i in range(1, 9)})
    seat_instrument = {s: ("A" if int(s) <= 4 else "B") for s in seat_deltas}
    out = mod.seat_permutation_null(seat_deltas, seat_instrument, 32.0, "tail_rate",
                                    min_pairs=15, draws=800, seed=11)
    assert out["observed"] == pytest.approx(1.0)
    assert out["null_p95"] >= 0.5
    # 2 of the C(8,4)=70 arrangements reproduce the observed perfect split.
    assert out["p"] == pytest.approx(2 / 70, abs=0.02)


# ---------------------------------------------------------------- strictness

def test_strictness_ratio_reports_the_extremes_it_names():
    stats = {"NQ": {"n": 120, "tail_rate": .3, "median": 19, "p95": 134},
             "ZB": {"n": 40, "tail_rate": .0, "median": 0, "p95": 0}}
    out = mod.strictness(stats, {"NQ": 46.0, "ZB": 1.0}, threshold_ticks=32.0, min_pairs=15)
    assert out["strictest"] == "NQ"
    assert out["loosest"] == "ZB"
    assert out["ratio"] == pytest.approx(46.0)
    assert out["per_instrument"]["NQ"] == pytest.approx(32.0 / 46.0)


def test_strictness_needs_two_measured_scaled_instruments():
    stats = {"NQ": {"n": 120, "tail_rate": .3, "median": 19, "p95": 134},
             "ZB": {"n": 2, "tail_rate": .0, "median": 0, "p95": 0}}
    # ZB is under min-pairs, so there is only one comparable instrument and no ratio to report.
    assert mod.strictness(stats, {"NQ": 46.0, "ZB": 1.0}, 32.0, min_pairs=15)["ratio"] is None


# ---------------------------------------------------------------- corpus (#1246)

def _corpus(tmp_path, rows):
    path = tmp_path / "corpus.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return str(path)


def _row(seat, label, d_e):
    return {"seat_id": seat, "classification": {"label": label}, "deltas": {"d_e": d_e}}


def test_corpus_reports_detections_a_normalized_threshold_would_lose(tmp_path):
    rows = [_row(1, "GENUINE_SLIPPAGE", -60.0), _row(1, "FRAME_OFFSET", -50.0)]
    loaded = mod.load_corpus_rows(_corpus(tmp_path, rows))
    # NQ at 46 t/min: a 1.0x normalized threshold is 46t, so both 60t and 50t still breach.
    out = mod.score_corpus(loaded, {"1": "NQ"}, {"NQ": 46.0}, 32.0, multiple=1.0)
    assert out["GENUINE_SLIPPAGE"]["newly_passing"] == 0
    # At 1.5x (69t) the real slippage stops being caught — exactly what #1246 says to count.
    out = mod.score_corpus(loaded, {"1": "NQ"}, {"NQ": 46.0}, 32.0, multiple=1.5)
    assert out["GENUINE_SLIPPAGE"]["newly_passing"] == 1
    assert out["FRAME_OFFSET"]["newly_passing"] == 1


def test_corpus_marks_rows_it_cannot_score_instead_of_defaulting_them(tmp_path):
    """An unmapped seat must never be silently scored on the absolute threshold."""
    loaded = mod.load_corpus_rows(_corpus(tmp_path, [_row(999, "GENUINE_SLIPPAGE", -60.0)]))
    out = mod.score_corpus(loaded, {"1": "NQ"}, {"NQ": 46.0}, 32.0, multiple=1.0)
    counts = out["GENUINE_SLIPPAGE"]
    assert counts["unscored"] == 1
    assert counts["abs_breach"] == 1        # the absolute read still stands
    assert counts["norm_breach"] == 0       # but nothing is claimed about the normalized one
    assert counts["newly_passing"] == 0


def test_corpus_loader_skips_malformed_rows_without_dying(tmp_path):
    path = tmp_path / "corpus.jsonl"
    path.write_text("\n".join([
        json.dumps(_row(1, "GENUINE_SLIPPAGE", -60.0)),
        "{not json",
        json.dumps({"seat_id": 2}),
        "",
    ]), encoding="utf-8")
    assert len(mod.load_corpus_rows(str(path))) == 1


# ---------------------------------------------------------------- end to end

def test_score_mode_end_to_end_over_a_synthetic_dump(tmp_path):
    """A real `PAIR ` capture shape through the real CLI, including tick-size recovery."""
    seats = _write(tmp_path, "seats.csv", """
        seat,symbol,tick_size
        1,NQ,0.25
        2,NQ,0.25
        3,ES,0.25
        4,ES,0.25
    """)
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\nES,6\n")
    lines = []
    for seat in (1, 2):
        for i in range(20):
            # d_e = (lv_e - basis - bt_e)/0.25 -> 400t breach for half, 4t for the rest
            delta = 100.0 if i % 2 == 0 else 1.0
            lines.append(f"PAIR seat={seat} sess=2026-08-01 tier=T2 dir=L basis=0 "
                         f"bt_e=100 lv_e={100 + delta} d_e={delta / 0.25:+.4f} "
                         f"d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0")
    for seat in (3, 4):
        for _ in range(20):
            lines.append("PAIR seat=%d sess=2026-08-01 tier=T1 dir=L basis=0 "
                         "bt_e=100 lv_e=100.25 d_e=+1.0000 d_x=+0.0000 "
                         "bt_t=1 lv_t=2 dt_s=1.0" % seat)
    dump = _write(tmp_path, "dump.log", "\n".join(lines) + "\n")

    out = subprocess.run(
        [sys.executable, TOOL, "score", dump, "--seat-instrument", seats,
         "--scale", scale, "--draws", "200", "--json"],
        capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)

    assert report["pairs"] == 80
    assert report["unmapped_pairs"] == 0
    assert report["instruments"]["NQ"]["tail_rate"] == pytest.approx(0.5)
    assert report["instruments"]["ES"]["tail_rate"] == pytest.approx(0.0)
    assert report["instruments"]["NQ"]["seats"] == 2
    # 32t is 0.70 of an NQ minute and 5.33 of an ES minute: one threshold, 7.7x the strictness.
    assert report["strictness"]["ratio"] == pytest.approx(46.0 / 6.0)
    assert report["strictness"]["strictest"] == "NQ"
    assert report["null"]["p"] < 0.5


def test_score_mode_counts_unmapped_pairs_rather_than_dropping_them_silently(tmp_path):
    seats = _write(tmp_path, "seats.csv", "seat,symbol,tick_size\n1,NQ,0.25\n")
    dump = _write(tmp_path, "dump.log", _partly_mapped_dump())
    out = subprocess.run(
        [sys.executable, TOOL, "score", dump, "--seat-instrument", seats,
         "--draws", "10", "--json", "--allow-unmapped"],
        capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)
    assert report["pairs"] == 1
    assert report["unmapped_pairs"] == 1
    # The acknowledgement travels with the artifact, not only with the terminal that produced it.
    assert report["unmapped_acknowledged"] is True


# ------------------------------------------------- population adequacy (#1552)
#
# The tool's founding method note — "a partial mapping did not merely weaken the measurement,
# it manufactured significance" — was enforced by prose only. These tests are the enforcement.

def _partly_mapped_dump():
    return "\n".join(
        f"PAIR seat={seat} sess=2026-08-01 tier=T2 dir=L basis=0 bt_e=100 lv_e=110 "
        f"d_e=+40.0000 d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0"
        for seat in (1, 77)) + "\n"


def test_score_refuses_a_quotable_verdict_when_the_seat_map_is_partial(tmp_path):
    seats = _write(tmp_path, "seats.csv", "seat,symbol,tick_size\n1,NQ,0.25\n")
    dump = _write(tmp_path, "dump.log", _partly_mapped_dump())
    out = subprocess.run([sys.executable, TOOL, "score", dump, "--seat-instrument", seats,
                          "--draws", "10", "--json"], capture_output=True, text=True)
    assert out.returncode == 2, "a partial population must not exit 0 (or 1) with a verdict"
    assert "refusing truncated population" in out.stderr
    assert out.stdout == "", "nothing quotable may reach stdout on a refusal"


def test_score_refuses_when_a_measured_instrument_is_missing_from_the_scale(tmp_path):
    """A partial --scale silently narrows the strictness ratio this issue quotes as 23x."""
    seats = _write(tmp_path, "seats.csv", """
        seat,symbol,tick_size
        1,NQ,0.25
        2,ES,0.25
    """)
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\n")
    lines = [f"PAIR seat={seat} sess=2026-08-01 tier=T1 dir=L basis=0 bt_e=100 lv_e=100.25 "
             f"d_e=+1.0000 d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0"
             for seat in (1, 2) for _ in range(20)]
    dump = _write(tmp_path, "dump.log", "\n".join(lines) + "\n")
    args = [sys.executable, TOOL, "score", dump, "--seat-instrument", seats, "--draws", "10",
            "--json"]
    out = subprocess.run(args + ["--scale", scale], capture_output=True, text=True)
    assert out.returncode == 2
    assert "ES" in out.stderr

    # Omitting --scale entirely is NOT truncation: no strictness claim is made, so no refusal.
    clean = subprocess.run(args, capture_output=True, text=True, check=True)
    assert json.loads(clean.stdout)["strictness"]["ratio"] is None


def test_corpus_refuses_when_labeled_rows_cannot_be_mapped_or_scaled(tmp_path):
    """#1246's guardrail is the gate a threshold flip must clear — it may not score a subset."""
    rows = [_row(1, "GENUINE_SLIPPAGE", -60.0), _row(999, "GENUINE_SLIPPAGE", -60.0)]
    corpus = _corpus(tmp_path, rows)
    seats = _write(tmp_path, "seats.csv", "seat,symbol,tick_size\n1,NQ,0.25\n")
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\n")
    args = [sys.executable, TOOL, "corpus", corpus, "--seat-instrument", seats,
            "--scale", scale, "--multiple", "1.5", "--json"]

    out = subprocess.run(args, capture_output=True, text=True)
    assert out.returncode == 2
    assert "1 with no seat mapping" in out.stderr
    assert out.stdout == ""

    ack = subprocess.run(args + ["--allow-unmapped"], capture_output=True, text=True, check=True)
    report = json.loads(ack.stdout)
    assert report["rows_loaded"] == 2 and report["rows_scored"] == 1
    assert report["unmapped_acknowledged"] is True
    # The lost-detection count the operator would quote is on 1 of 2 rows, and says so.
    assert report["labels"]["GENUINE_SLIPPAGE"]["newly_passing"] == 1


def test_corpus_refusal_distinguishes_an_unmapped_seat_from_an_unscaled_symbol(tmp_path):
    """The two truncations are fixed differently — a wider seat CSV vs a wider measure-scale."""
    corpus = _corpus(tmp_path, [_row(1, "GENUINE_SLIPPAGE", -60.0),
                                _row(2, "GENUINE_SLIPPAGE", -60.0),
                                _row(999, "FRAME_OFFSET", -60.0)])
    seats = _write(tmp_path, "seats.csv", """
        seat,symbol,tick_size
        1,NQ,0.25
        2,ES,0.25
    """)
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\n")
    out = subprocess.run([sys.executable, TOOL, "corpus", corpus, "--seat-instrument", seats,
                          "--scale", scale], capture_output=True, text=True)
    assert out.returncode == 2
    assert "1 with no seat mapping" in out.stderr
    assert "1 whose symbol has no ticks-per-minute" in out.stderr


def test_corpus_coverage_agrees_with_the_per_label_unscored_counts(tmp_path):
    """The gate and the report must not be able to disagree about what was scored."""
    rows = [_row(1, "GENUINE_SLIPPAGE", -60.0), _row(2, "FRAME_OFFSET", -60.0),
            _row(999, "BRACKET_FLIP", -60.0)]
    loaded = mod.load_corpus_rows(_corpus(tmp_path, rows))
    seat_instrument, scale = {"1": "NQ", "2": "ES"}, {"NQ": 46.0}
    coverage = mod.corpus_coverage(loaded, seat_instrument, scale)
    report = mod.score_corpus(loaded, seat_instrument, scale, 32.0, multiple=1.0)
    assert coverage == {"loaded": 3, "scored": 1,
                        "unmapped_seat_rows": 1, "unscaled_symbol_rows": 1}
    assert sum(c["unscored"] for c in report.values()) == coverage["loaded"] - coverage["scored"]


def test_a_complete_run_is_untouched_by_the_gate(tmp_path):
    """Inertness: with nothing truncated the gate must not alter a single published number."""
    seats = _write(tmp_path, "seats.csv", """
        seat,symbol,tick_size
        1,NQ,0.25
        2,ES,0.25
    """)
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\nES,6\n")
    lines = [f"PAIR seat={seat} sess=2026-08-01 tier=T1 dir=L basis=0 bt_e=100 lv_e=100.25 "
             f"d_e=+1.0000 d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0"
             for seat in (1, 2) for _ in range(20)]
    dump = _write(tmp_path, "dump.log", "\n".join(lines) + "\n")
    out = subprocess.run(
        [sys.executable, TOOL, "score", dump, "--seat-instrument", seats, "--scale", scale,
         "--draws", "50", "--json"], capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)
    assert report["unmapped_pairs"] == 0
    assert report["unscaled_measured_instruments"] == []
    assert report["unmapped_acknowledged"] is False
    assert report["strictness"]["ratio"] == pytest.approx(46.0 / 6.0)


def test_seat_map_entries_with_no_pairs_cannot_change_the_verdict(tmp_path):
    """Widening the seat map to cover a whole corpus must not perturb a dump-side result.

    This is what makes the documented reproduction's one-map fix safe: the null, the stats and
    the strictness all iterate over the seats the DUMP produced, never over the CSV.
    """
    scale = _write(tmp_path, "scale.csv", "symbol,ticks_per_minute\nNQ,46\nES,6\n")
    lines = [f"PAIR seat={seat} sess=2026-08-01 tier=T1 dir=L basis=0 bt_e=100 lv_e=100.25 "
             f"d_e=+1.0000 d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0"
             for seat in (1, 2) for _ in range(20)]
    dump = _write(tmp_path, "dump.log", "\n".join(lines) + "\n")

    def run(name, csv_text):
        path = _write(tmp_path, name, csv_text)
        out = subprocess.run(
            [sys.executable, TOOL, "score", dump, "--seat-instrument", path, "--scale", scale,
             "--draws", "50", "--json"], capture_output=True, text=True, check=True)
        return out.stdout

    narrow = run("narrow.csv", "seat,symbol,tick_size\n1,NQ,0.25\n2,ES,0.25\n")
    wide = run("wide.csv", "seat,symbol,tick_size\n1,NQ,0.25\n2,ES,0.25\n"
                           "301,NQ,0.25\n302,GC,0.1\n303,NG,0.001\n")
    assert narrow == wide, "extra unused seat rows changed the verdict"


def test_score_mode_exits_non_zero_when_nothing_maps(tmp_path):
    seats = _write(tmp_path, "seats.csv", "seat,symbol,tick_size\n1,NQ,0.25\n")
    dump = _write(tmp_path, "dump.log",
                  "PAIR seat=77 sess=2026-08-01 tier=T2 dir=L basis=0 bt_e=100 lv_e=110 "
                  "d_e=+40.0000 d_x=+0.0000 bt_t=1 lv_t=2 dt_s=1.0\n")
    out = subprocess.run([sys.executable, TOOL, "score", dump, "--seat-instrument", seats,
                          "--draws", "10"], capture_output=True, text=True)
    assert out.returncode == 2
    assert "no mapped PAIR rows" in out.stderr
