"""Offline deterministic coverage for the #1393 median-floor calibration scorer."""
import json
import subprocess
import sys
from pathlib import Path


_SCRIPTS = Path(__file__).resolve().parent.parent
_SCORER = _SCRIPTS / "score_median_gate_min_matched.py"


def _row(seat_id, label, entry, exit_delta):
    return {
        "seat_id": seat_id,
        "label": label,
        "gate": {"d_e_gate": entry, "d_x_gate": exit_delta},
    }


def _write_corpus(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _run(corpus, report, *extra):
    return subprocess.run(
        [sys.executable, str(_SCORER), str(corpus), "--trials", "10", "--seed", "1393",
         "--matched-grid", "2,3", "--min-seat-pairs", "2", "--report-json", str(report), *extra],
        check=True, text=True, capture_output=True,
    )


def test_scorer_emits_all_three_sections_for_a_synthetic_corpus(tmp_path):
    corpus = tmp_path / "corpus.jsonl"
    report = tmp_path / "report.json"
    _write_corpus(corpus, [
        _row(1, "GENUINE_SLIPPAGE", 0.0, 1.0),
        _row(1, "GENUINE_SLIPPAGE", 1.0, 2.0),
        _row(2, "MIS_PAIRED", 20.0, -20.0),
        _row(2, "MIS_PAIRED", 21.0, -21.0),
    ])
    completed = _run(corpus, report)
    assert "1. DISPERSION ATTRIBUTION" in completed.stdout
    assert "2. MEDIAN-GATE NOISE" in completed.stdout
    assert "3. REFUTED COUNTERFACTUAL" in completed.stdout
    assert json.loads(report.read_text(encoding="utf-8"))["corpus"]["rows"] == 4


def test_report_json_is_byte_deterministic_for_the_same_seed_and_corpus(tmp_path):
    corpus = tmp_path / "corpus.jsonl"
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    _write_corpus(corpus, [
        _row(1, "GENUINE_SLIPPAGE", 0.0, 1.0),
        _row(1, "GENUINE_SLIPPAGE", 1.0, 2.0),
        _row(2, "FRAME_OFFSET", -2.0, 3.0),
        _row(2, "FRAME_OFFSET", -3.0, 4.0),
    ])
    _run(corpus, first)
    _run(corpus, second)
    assert first.read_bytes() == second.read_bytes()


def test_tail_attribution_counts_sum_to_each_reported_tail_total(tmp_path):
    corpus = tmp_path / "corpus.jsonl"
    report = tmp_path / "report.json"
    _write_corpus(corpus, [
        _row(1, "GENUINE_SLIPPAGE", 9.0, 17.0),
        _row(1, "MIS_PAIRED", -33.0, -101.0),
    ])
    _run(corpus, report)
    payload = json.loads(report.read_text(encoding="utf-8"))
    for row in payload["dispersion_attribution"]["tail_attribution"]:
        assert sum(cell["n"] for cell in row["by_label"].values()) == row["n_tail"]


def test_missing_or_nonfinite_entry_gate_delta_is_skipped_not_crashed(tmp_path):
    corpus = tmp_path / "corpus.jsonl"
    report = tmp_path / "report.json"
    _write_corpus(corpus, [
        _row(1, "GENUINE_SLIPPAGE", 0.0, 1.0),
        _row(1, "GENUINE_SLIPPAGE", 1.0, 2.0),
        _row(2, "FRAME_OFFSET", None, 3.0),
        _row(3, "MIS_PAIRED", float("nan"), 4.0),
    ])
    completed = _run(corpus, report)
    assert completed.returncode == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["dispersion_attribution"]["skipped_leg_observations"] >= 2
