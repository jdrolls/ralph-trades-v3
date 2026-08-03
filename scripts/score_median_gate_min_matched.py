#!/usr/bin/env python3
"""Reproduce #1393's median fill-delta sample-noise calibration offline.

The scorer reads a labeled fidelity-corpus JSONL supplied by the caller.  It does not
connect to a database or import the production execution scorer: this keeps threshold
re-derivation deterministic, read-only, and usable on a fresh corpus vintage.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, DefaultDict, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_BAND_TICKS = 8.0
DEFAULT_TRIALS = 4000
DEFAULT_SEED = 1393
DEFAULT_MATCHED_GRID = (6, 8, 10, 12, 15, 20, 25, 30, 40)
DEFAULT_MIN_SEAT_PAIRS = 10
TAIL_THRESHOLDS = (8, 16, 32, 50, 100)
TAIL_LABEL_ORDER = ("MIS_PAIRED", "FRAME_OFFSET", "BRACKET_FLIP", "GENUINE_SLIPPAGE")


def _finite_number(value: Any) -> Optional[float]:
    """Return a finite numeric value, excluding bool, or None for unusable evidence."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _gate_delta(row: Dict[str, Any], leg: str) -> Optional[float]:
    gate = row.get("gate")
    if not isinstance(gate, dict):
        return None
    return _finite_number(gate.get("d_e_gate" if leg == "entry" else "d_x_gate"))


def load_corpus(path: str) -> List[Dict[str, Any]]:
    """Load JSONL and fail loudly on malformed JSON, preserving valid incomplete rows."""
    rows: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError as exc:
                raise RuntimeError("%s:%d is not valid JSON: %s" % (path, line_no, exc)) from exc
            if not isinstance(row, dict):
                raise RuntimeError("%s:%d must be a JSON object" % (path, line_no))
            rows.append(row)
    if not rows:
        raise RuntimeError("%s contains no JSONL rows" % path)
    return rows


def _nearest_quantile(values: Sequence[float], probability: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(probability * (len(ordered) - 1)))))
    return ordered[index]


def _distribution_row(values: Sequence[float]) -> Dict[str, Any]:
    if not values:
        return {"n": 0, "median": None, "p25": None, "p75": None,
                "p95_abs": None, "min": None, "max": None}
    return {
        "n": len(values),
        "median": statistics.median(values),
        "p25": _nearest_quantile(values, 0.25),
        "p75": _nearest_quantile(values, 0.75),
        "p95_abs": _nearest_quantile([abs(value) for value in values], 0.95),
        "min": min(values),
        "max": max(values),
    }


def dispersion_attribution(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    by_label: DefaultDict[str, List[float]] = defaultdict(list)
    observations: List[Tuple[str, float]] = []
    skipped_observations = 0
    for row in rows:
        label = row.get("label")
        if not isinstance(label, str) or not label:
            skipped_observations += 2
            continue
        for leg in ("entry", "exit"):
            value = _gate_delta(row, leg)
            if value is None:
                skipped_observations += 1
                continue
            by_label[label].append(value)
            observations.append((label, value))

    labels = sorted(by_label, key=lambda label: (-len(by_label[label]), label))
    distributions = {label: _distribution_row(by_label[label]) for label in labels}
    all_values = [value for _, value in observations]
    tails: List[Dict[str, Any]] = []
    for threshold in TAIL_THRESHOLDS:
        counts: DefaultDict[str, int] = defaultdict(int)
        for label, value in observations:
            if abs(value) > threshold:
                counts[label] += 1
        n_tail = sum(counts.values())
        labels_for_tail = list(TAIL_LABEL_ORDER)
        labels_for_tail.extend(label for label in sorted(counts) if label not in TAIL_LABEL_ORDER)
        tails.append({
            "threshold_ticks": threshold,
            "n_tail": n_tail,
            "by_label": {
                label: {
                    "n": counts.get(label, 0),
                    "share": (counts.get(label, 0) / n_tail) if n_tail else 0.0,
                }
                for label in labels_for_tail
            },
        })
    return {
        "by_label": distributions,
        "all": _distribution_row(all_values),
        "tail_attribution": tails,
        "skipped_leg_observations": skipped_observations,
    }


def _seat_entry_populations(rows: Iterable[Dict[str, Any]], min_pairs: int) -> Dict[int, List[float]]:
    populations: DefaultDict[int, List[float]] = defaultdict(list)
    for row in rows:
        seat = row.get("seat_id")
        value = _gate_delta(row, "entry")
        if value is None or isinstance(seat, bool):
            continue
        try:
            seat_id = int(seat)
        except (TypeError, ValueError):
            continue
        populations[seat_id].append(value)
    return {seat_id: values for seat_id, values in populations.items() if len(values) >= min_pairs}


def _fire_point(sample: Sequence[float], band_ticks: float) -> bool:
    return abs(statistics.median(sample)) > band_ticks


def _binom_cdf(k: int, n: int, probability: float = 0.5) -> float:
    return sum(math.comb(n, i) * probability ** i * (1 - probability) ** (n - i)
                 for i in range(k + 1))


def _ci_rank(n: int, alpha: float = 0.05) -> Optional[int]:
    best: Optional[int] = None
    for rank in range(1, n // 2 + 1):
        if _binom_cdf(rank - 1, n) <= alpha / 2:
            best = rank
        else:
            break
    return best


def _fire_ci(sample: Sequence[float], band_ticks: float) -> bool:
    rank = _ci_rank(len(sample))
    if rank is None:
        return False
    ordered = sorted(sample)
    return ordered[rank - 1] > band_ticks or ordered[len(sample) - rank] < -band_ticks


def _rate(population: Sequence[float], matched: int, trials: int, rng: random.Random,
          predicate, band_ticks: float) -> float:
    hits = 0
    for _ in range(trials):
        sample = [rng.choice(population) for _ in range(matched)]
        if predicate(sample, band_ticks):
            hits += 1
    return hits / trials


def bootstrap_noise(rows: Iterable[Dict[str, Any]], *, band_ticks: float, trials: int,
                    seed: int, matched_grid: Sequence[int], min_seat_pairs: int,
                    include_ci: bool) -> Dict[str, Any]:
    populations = _seat_entry_populations(rows, min_seat_pairs)
    inside = sorted(seat_id for seat_id, values in populations.items()
                    if abs(statistics.median(values)) <= band_ticks)
    outside = sorted(seat_id for seat_id, values in populations.items()
                     if abs(statistics.median(values)) > band_ticks)
    rng = random.Random(seed)
    grid: List[Dict[str, Any]] = []
    for matched in matched_grid:
        # Preserve the #1393 reference draw order exactly: point FP, CI FP, point power,
        # CI power for each N. A fixed seed is only reproducible when this order is stable.
        point_fp = [_rate(populations[seat_id], matched, trials, rng, _fire_point, band_ticks)
                    for seat_id in inside]
        ci_fp = ([_rate(populations[seat_id], matched, trials, rng, _fire_ci, band_ticks)
                  for seat_id in inside] if include_ci else [])
        point_power = [_rate(populations[seat_id], matched, trials, rng, _fire_point, band_ticks)
                       for seat_id in outside]
        ci_power = ([_rate(populations[seat_id], matched, trials, rng, _fire_ci, band_ticks)
                     for seat_id in outside] if include_ci else [])
        item: Dict[str, Any] = {
            "matched": matched,
            "false_positive_point": statistics.mean(point_fp) if point_fp else None,
            "power_point": statistics.mean(point_power) if point_power else None,
            "truth_pass_seats": len(point_fp),
            "truth_fail_seats": len(point_power),
        }
        if include_ci:
            item["false_positive_ci"] = statistics.mean(ci_fp) if ci_fp else None
            item["power_ci"] = statistics.mean(ci_power) if ci_power else None
        grid.append(item)
    return {
        "truth_pass_seats": inside,
        "truth_fail_seats": outside,
        "grid": grid,
        "ci_rank_by_matched": {str(matched): _ci_rank(matched) for matched in matched_grid}
        if include_ci else {},
    }


def score(rows: List[Dict[str, Any]], *, band_ticks: float, trials: int, seed: int,
          matched_grid: Sequence[int], min_seat_pairs: int, include_ci: bool) -> Dict[str, Any]:
    return {
        "schema_version": "median-gate-min-matched/v1",
        "config": {
            "band_ticks": band_ticks,
            "trials": trials,
            "seed": seed,
            "matched_grid": list(matched_grid),
            "min_seat_pairs": min_seat_pairs,
            "ci_counterfactual": include_ci,
        },
        "corpus": {"rows": len(rows)},
        "dispersion_attribution": dispersion_attribution(rows),
        "median_gate_noise": bootstrap_noise(
            rows, band_ticks=band_ticks, trials=trials, seed=seed,
            matched_grid=matched_grid, min_seat_pairs=min_seat_pairs, include_ci=include_ci),
    }


def _format_distribution(label: str, values: Dict[str, Any]) -> str:
    return ("%-18s %6d %9.2f %9.2f %9.2f %9.2f %9.2f %9.2f" % (
        label, values["n"], values["median"], values["p25"], values["p75"],
        values["p95_abs"], values["min"], values["max"]))


def _format_percent(value: Optional[float], width: int) -> str:
    return "n/a".rjust(width) if value is None else ("%.2f%%" % (100 * value)).rjust(width)


def print_report(report: Dict[str, Any]) -> None:
    dispersion = report["dispersion_attribution"]
    print("=" * 78)
    print("1. DISPERSION ATTRIBUTION — |gate delta| by label (entry leg + exit leg pooled)")
    print("%-18s %6s %9s %9s %9s %9s %9s %9s" %
          ("label", "n", "median", "p25", "p75", "p95|x|", "min", "max"))
    for label, values in dispersion["by_label"].items():
        print(_format_distribution(label, values))
    print(_format_distribution("ALL", dispersion["all"]))
    print("\n   share of the TAIL owned by each label:")
    print("%12s %7s %18s %18s %18s %18s" %
          ("threshold", "n_tail", "MIS_PAIRED", "FRAME_OFFSET", "BRACKET_FLIP", "GENUINE_SLIPPAGE"))
    for row in dispersion["tail_attribution"]:
        cells = []
        for label in TAIL_LABEL_ORDER:
            cell = row["by_label"][label]
            cells.append("%5d (%5.1f%%)" % (cell["n"], 100 * cell["share"]))
        print("%12s %7d %18s %18s %18s %18s" %
              (">%dt" % row["threshold_ticks"], row["n_tail"], *cells))

    noise = report["median_gate_noise"]
    print("\n" + "=" * 78)
    print("2. MEDIAN-GATE NOISE — bootstrap point-median false-fire and power")
    print("%4s %15s %12s" % ("N", "FP point", "POWER point"))
    for row in noise["grid"]:
        print("%4d %s %s" %
              (row["matched"], _format_percent(row["false_positive_point"], 14),
               _format_percent(row["power_point"], 11)))
    if report["config"]["ci_counterfactual"]:
        print("\n" + "=" * 78)
        print("3. REFUTED COUNTERFACTUAL — distribution-free median CI rule")
        print("%4s | %15s %12s | %12s %14s" %
              ("N", "FP point (now)", "FP CI-rule", "POWER point", "POWER CI-rule"))
        for row in noise["grid"]:
            print("%4d | %s %s | %s %s" % (
                row["matched"], _format_percent(row["false_positive_point"], 14),
                _format_percent(row["false_positive_ci"], 11),
                _format_percent(row["power_point"], 11), _format_percent(row["power_ci"], 13)))


def _parse_grid(value: str) -> Tuple[int, ...]:
    try:
        grid = tuple(int(part.strip()) for part in value.split(",") if part.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--matched-grid must be comma-separated integers") from exc
    if not grid or any(item < 1 for item in grid):
        raise argparse.ArgumentTypeError("--matched-grid must contain positive integers")
    return grid


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", help="labeled fidelity corpus JSONL")
    parser.add_argument("--band-ticks", type=float, default=DEFAULT_BAND_TICKS)
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--matched-grid", type=_parse_grid,
                        default=DEFAULT_MATCHED_GRID, metavar="N,N,...")
    parser.add_argument("--min-seat-pairs", type=int, default=DEFAULT_MIN_SEAT_PAIRS)
    parser.add_argument("--report-json", metavar="PATH")
    ci_group = parser.add_mutually_exclusive_group()
    ci_group.add_argument("--ci-counterfactual", dest="ci_counterfactual", action="store_true",
                          help="include the distribution-free median-CI counterfactual (default)")
    ci_group.add_argument("--no-ci-counterfactual", dest="ci_counterfactual", action="store_false",
                          help="omit the distribution-free median-CI counterfactual")
    parser.set_defaults(ci_counterfactual=True)
    args = parser.parse_args(argv)
    if not math.isfinite(args.band_ticks) or args.band_ticks <= 0:
        parser.error("--band-ticks must be finite and > 0")
    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.min_seat_pairs < 1:
        parser.error("--min-seat-pairs must be >= 1")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        rows = load_corpus(args.corpus)
        report = score(rows, band_ticks=args.band_ticks, trials=args.trials, seed=args.seed,
                       matched_grid=args.matched_grid, min_seat_pairs=args.min_seat_pairs,
                       include_ci=args.ci_counterfactual)
        print_report(report)
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as handle:
                json.dump(report, handle, sort_keys=True, indent=2, allow_nan=False)
                handle.write("\n")
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
