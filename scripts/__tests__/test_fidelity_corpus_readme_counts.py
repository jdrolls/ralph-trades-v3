"""Regression coverage for the #1256 fidelity-corpus README counts."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
_CORPUS_DIR = _ROOT / "scripts" / "__fixtures__" / "fidelity_corpus"
_CALIBRATION_DIR = _ROOT / "scripts" / "__fixtures__" / "fidelity_calibration"
_CORPUS_PATH = _CORPUS_DIR / "corpus_2026-07-27_43seat.jsonl"
_SUMMARY_PATH = _CORPUS_DIR / "summary_2026-07-27_43seat.json"
_CALIBRATION_PATH = _CALIBRATION_DIR / "calibration_analysis_2026-07-27_43seat.json"
_README_PATH = _CORPUS_DIR / "README.md"


def _readme_match(pattern: str, readme: str, description: str) -> re.Match[str]:
    match = re.search(pattern, readme, re.MULTILINE)
    assert match is not None, f"README is missing {description}"
    return match


def test_readme_counts_match_43seat_evidence_artifacts():
    corpus_lines = _CORPUS_PATH.read_text(encoding="utf-8").splitlines()
    corpus_rows = [json.loads(line) for line in corpus_lines]
    summary = json.loads(_SUMMARY_PATH.read_text(encoding="utf-8"))
    calibration = json.loads(_CALIBRATION_PATH.read_text(encoding="utf-8"))
    readme = _README_PATH.read_text(encoding="utf-8")

    total_pairs = len(corpus_lines)
    corpus_seats = {row["seat_id"] for row in corpus_rows}
    per_seat = calibration["per_seat"]
    verdict_totals: dict[str, dict[str, int]] = {}
    for seat in per_seat.values():
        verdict = seat["actual_verdict"]
        totals = verdict_totals.setdefault(verdict, {"seats": 0, "pairs": 0})
        totals["seats"] += 1
        totals["pairs"] += seat["pairs"]

    assert set(verdict_totals) == {"exec_failed", "execution_verified", "verifying"}
    assert sum(totals["seats"] for totals in verdict_totals.values()) == len(corpus_seats)
    assert sum(totals["pairs"] for totals in verdict_totals.values()) == total_pairs
    assert summary["rows_emitted"] == total_pairs
    assert sum(summary["label_counts"].values()) == total_pairs
    assert "UNCLASSIFIED" in summary["label_counts"]

    headline = _readme_match(
        r"^`corpus_2026-07-27_43seat\.jsonl` — (?P<pairs>\d+) labeled "
        r"backtest/live pairs across (?P<seats>\d+) seats\.$",
        readme,
        "the corpus headline count",
    )
    assert int(headline["pairs"]) == total_pairs
    assert int(headline["seats"]) == len(corpus_seats)

    row_patterns = {
        "exec_failed": (
            r"^\| `exec_failed` \(the error direction #1244 names\) \| "
            r"(?P<seats>\d+) \| (?P<pairs>\d+) \|$"
        ),
        "execution_verified": (
            r"^\| `execution_verified` \(the false-negative direction\) \| "
            r"(?P<seats>\d+) \| (?P<pairs>\d+) \|$"
        ),
        "verifying": (
            r"^\| `verifying` \(deferred upstream — neither direction\) \| "
            r"(?P<seats>\d+) \| (?P<pairs>\d+) \|$"
        ),
    }
    for verdict, pattern in row_patterns.items():
        row = _readme_match(pattern, readme, f"the {verdict} table row")
        assert int(row["seats"]) == verdict_totals[verdict]["seats"]
        assert int(row["pairs"]) == verdict_totals[verdict]["pairs"]

    total_row = _readme_match(
        r"^\| \*\*total\*\* \| \*\*(?P<seats>\d+)\*\* \| "
        r"\*\*(?P<pairs>\d+)\*\* \|$",
        readme,
        "the total table row",
    )
    assert int(total_row["seats"]) == len(corpus_seats)
    assert int(total_row["pairs"]) == total_pairs

    false_negative = _readme_match(
        r"^false-negative direction is measurable — (?P<verified_pairs>\d+) of the "
        r"(?P<total_pairs>\d+) pairs come from seats the gate\n"
        r"currently calls verified, and (?P<genuine_pairs>\d+) of seat "
        r"(?P<seat>\d+)'s (?P<seat_pairs>\d+) pairs label `GENUINE_SLIPPAGE`\.$",
        readme,
        "the false-negative count sentence",
    )
    assert int(false_negative["verified_pairs"]) == verdict_totals["execution_verified"]["pairs"]
    assert int(false_negative["total_pairs"]) == total_pairs

    exemplar_seat = int(false_negative["seat"])
    assert exemplar_seat == 400
    exemplar_rows = [row for row in corpus_rows if row["seat_id"] == exemplar_seat]
    exemplar_labels = Counter(row["label"] for row in exemplar_rows)
    assert len(exemplar_rows) == int(false_negative["seat_pairs"])
    assert exemplar_labels["GENUINE_SLIPPAGE"] == int(false_negative["genuine_pairs"])

    labels = _readme_match(
        r"^Labels: `GENUINE_SLIPPAGE` (?P<genuine>\d+) · `FRAME_OFFSET` "
        r"(?P<frame>\d+) · `BRACKET_FLIP` (?P<bracket>\d+) · `UNCLASSIFIED` "
        r"(?P<unclassified>\d+)\.$",
        readme,
        "the label histogram",
    )
    assert {
        "GENUINE_SLIPPAGE": int(labels["genuine"]),
        "FRAME_OFFSET": int(labels["frame"]),
        "BRACKET_FLIP": int(labels["bracket"]),
        "UNCLASSIFIED": int(labels["unclassified"]),
    } == summary["label_counts"]

    assert "449" not in readme
    assert {253, 255, 375, 404, 417, 419, 426, 563, 567, 588} <= corpus_seats
