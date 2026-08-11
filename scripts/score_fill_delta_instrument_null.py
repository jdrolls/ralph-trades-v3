#!/usr/bin/env python3
"""#1552 (epic #1095): is the entry fill-delta tail a property of the SEAT, or of the INSTRUMENT?

`execution_verify`'s fill-delta gates are stated in ABSOLUTE ticks — an 8-tick band and a
32-tick p95 tail threshold — and applied identically to every instrument on the bench. A tick
is not a unit of execution quality, though; it is a unit of price. The same physical execution
(the same milliseconds between signal and fill) buys a different number of ticks on NQ than it
does on ZB, because the two instruments do not move at the same number of ticks per unit time.

If that is what the fleet's fill-delta tail is made of, then the gate's strictness varies by
instrument for reasons that have nothing to do with whether a seat's fills are faithful, and
the epic's archetype coverage is bounded by which instrument an archetype happens to name.

This tool measures that claim and — following the standing rule this epic adopted in #1526 —
puts a NULL CONTROL on it before anyone is allowed to believe it. The control matters here for
a specific reason: instrument is nested inside seat. Every NQ pair on the bench comes from a
handful of NQ seats, so "NQ is worse than ES" and "these four seats are worse than that one
seat" are the same observation until something separates them. The SEAT-LEVEL permutation null
below separates them: it reassigns whole seats to instrument-sized buckets at random, keeping
each seat's own pairs together, and asks whether the observed between-instrument spread is
larger than random bucketing of the same seats produces. A candidate that cannot beat that null
is a statement about seats, not about instruments.

Read-only. Consumes an `execution_verify.py --dump-pairs` capture; never touches a database and
never changes a verdict. Nothing here is wired into the scorer — per #1246, a fill-delta gate
change is judged by FP/FN against #1256's labeled corpus (`--corpus`), never by how many seats
graduate, and that is an operator decision.

Modes
-----
    # 1. derive each instrument's realized tick-velocity from the bar cache (needs pandas)
    score_fill_delta_instrument_null.py measure-scale --cache <dir> --seat-instrument seats.csv \
        > scale.csv

    # 2. score a dump against it
    score_fill_delta_instrument_null.py score dump.log --seat-instrument seats.csv \
        --scale scale.csv --draws 2000

    # 3. #1246's guardrail: what a normalized threshold does to #1256's labeled corpus
    score_fill_delta_instrument_null.py corpus corpus.jsonl --seat-instrument seats.csv \
        --scale scale.csv

Population adequacy
-------------------
This tool's own founding method note reads: *a partial mapping does not merely weaken the
measurement — it manufactured significance*. The first `score` run of this analysis used a
seat map truncated to 80 rows, silently dropped 483 of 1,003 pairs, and reported p = 0.0020
on a statistic that scores 0.157 on the full population. The tool counted and printed
`unmapped=` from the start, and then emitted a fully quotable verdict and exit 0 anyway:
visibility was the design intent, enforcement was never added.

Both scored modes could be walked through that gap, and `corpus` — #1246's guardrail, the one
gate standing between a fill-delta threshold change and a slippage-laundering flip — was
being walked through it by this tool's own documented reproduction. A `role='bench'` seat map
does not cover a corpus captured weeks earlier, so 173 of #1256's 1,160 labeled rows (147 of
them GENUINE_SLIPPAGE) went unscored, and the published `k=2.0` collateral count of 40 lost
detections was really 48. Truncation understated the harm of the change under test.

So both modes now REFUSE a truncated population (exit 2) unless `--allow-unmapped` says out
loud that the numbers are not the fleet, and the acknowledgement is stamped into the JSON
(`unmapped_acknowledged`) so a quoted artifact carries it rather than a terminal the operator
may not have read. `score` refuses on unmapped dump pairs and — when a `--scale` is supplied
at all — on a measured instrument missing from it, because that silently narrows the
strictness ratio this issue's headline quotes. Omitting `--scale` entirely is not truncation:
no strictness claim is made.

Exit status
-----------
0  the report was produced.
2  usage or input error — including a refused truncated population (see above).

Refs #1095, #1552, #1574, #1246, #1256, #835, #1174.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import statistics
import sys
from collections import defaultdict
from typing import Any, Iterable, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Reuse the dump parser and the tick-size recovery rather than re-deriving them: `enrich`
# recovers each pair's tick size from the identity the dump itself satisfies, and repairs the
# near-zero-`d_e` rows that cannot invert it. Duplicating that logic here would be a second
# place for it to drift.
from score_basis_split_null import enrich, parse_pair_lines  # noqa: E402

#: The deployed absolute p95 tail threshold, in ticks: `band_ticks` (8) x `fill_delta_tail_mult`
#: (4.0). Overridable so a caller can score a counterfactual threshold without editing this.
DEFAULT_THRESHOLD_TICKS = 32.0

#: Minimum pairs before an instrument's own distribution is reported as measured rather than
#: listed for completeness. A 1-pair instrument has a p95 equal to its single value and a tail
#: rate of 0% or 100%; neither is a measurement.
DEFAULT_MIN_PAIRS = 15


# --------------------------------------------------------------------------------------
# inputs
# --------------------------------------------------------------------------------------

def load_seat_instruments(path: str) -> dict[str, str]:
    """`seat,symbol[,tick_size]` CSV -> {seat_id_as_str: symbol}.

    Seat ids are kept as STRINGS because that is what the dump carries; converting to int here
    and comparing against the dump's string would silently match nothing.
    """
    mapping: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for row in csv.reader(handle):
            if len(row) < 2:
                continue
            seat, symbol = row[0].strip(), row[1].strip()
            if not seat or not symbol or seat.lower() == "seat":
                continue
            mapping[seat] = symbol
    return mapping


def load_scale(path: str) -> dict[str, float]:
    """`symbol,ticks_per_minute` CSV -> {symbol: ticks}. Non-positive scales are dropped.

    A zero or negative scale would divide the strictness ratio by zero or flip its sign, so it
    is refused at the door rather than propagated into a reported number.
    """
    scale: dict[str, float] = {}
    with open(path, encoding="utf-8") as handle:
        for row in csv.reader(handle):
            if len(row) < 2:
                continue
            symbol = row[0].strip()
            if not symbol or symbol.lower() == "symbol":
                continue
            try:
                value = float(row[1])
            except ValueError:
                continue
            if value > 0:
                scale[symbol] = value
    return scale


def measure_scale(cache_dir: str, symbols: Iterable[str],
                  tick_sizes: dict[str, float], lookback_bars: int) -> dict[str, float]:
    """Median non-zero 1-minute high-low range, in TICKS, per instrument, from the bar cache.

    This is the yardstick the whole tool rests on: "how many ticks does this instrument move in
    a minute of ordinary trading". The MEDIAN (not the mean) is deliberate — a mean 1m range is
    dominated by the handful of news minutes in any 90-day window, which is precisely the
    population a fidelity gate should NOT be calibrated to.

    pandas is imported lazily so that every other mode of this tool — and its whole test suite —
    runs on a stdlib-only interpreter with no bar cache present.
    """
    import pandas as pd  # noqa: PLC0415 - lazy on purpose; see docstring

    out: dict[str, float] = {}
    for symbol in sorted(set(symbols)):
        tick = tick_sizes.get(symbol)
        if not tick or tick <= 0:
            continue
        path = os.path.join(cache_dir, f"{symbol}_stitched.parquet")
        if not os.path.exists(path):
            continue
        frame = pd.read_parquet(path, columns=["High", "Low"]).tail(lookback_bars)
        ranges = (frame["High"] - frame["Low"]).abs()
        ranges = ranges[ranges > 0]
        if ranges.empty:
            continue
        out[symbol] = float(ranges.median()) / float(tick)
    return out


# --------------------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------------------

def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[int(0.95 * (len(ordered) - 1))]


def group_stats(groups: dict[str, list[float]], threshold_ticks: float) -> dict[str, dict[str, Any]]:
    """Per-group |entry delta| distribution and the share breaching the absolute threshold."""
    stats: dict[str, dict[str, Any]] = {}
    for name, deltas in groups.items():
        if not deltas:
            continue
        stats[name] = {
            "n": len(deltas),
            "median": statistics.median(deltas),
            "p95": _p95(deltas),
            "tail_rate": sum(1 for d in deltas if d > threshold_ticks) / len(deltas),
        }
    return stats


def spread_statistic(stats: dict[str, dict[str, Any]], key: str, min_pairs: int) -> float:
    """The observed between-group spread: max minus min of `key` over adequately-sized groups.

    Groups below `min_pairs` are excluded from the statistic itself (not merely from the printed
    table). Including them would let a 1-pair group set the max or the min and make the spread a
    statement about sampling noise. The null below applies the identical filter, so both arms
    are measured the same way.
    """
    values = [s[key] for s in stats.values() if s["n"] >= min_pairs]
    return (max(values) - min(values)) if len(values) >= 2 else 0.0


def seat_permutation_null(seat_deltas: dict[str, list[float]],
                          seat_instrument: dict[str, str],
                          threshold_ticks: float,
                          key: str,
                          min_pairs: int,
                          draws: int,
                          seed: int) -> dict[str, Any]:
    """Permute whole SEATS across instrument-sized buckets; is the real spread bigger?

    The permutation moves seats, never individual pairs. That is the entire point: a pair-level
    shuffle would destroy the seat clustering along with the instrument labels and would declare
    almost any grouping significant, because real seats differ from each other. Holding each
    seat's pairs together and permuting only which BUCKET a seat lands in asks the one question
    that matters — given these seats and these bucket sizes, is naming the buckets after
    instruments better than naming them at random?

    Buckets preserve the number of SEATS per instrument, which in turn leaves the pair counts
    close but not identical to the observed ones. That is unavoidable when the unit of exchange
    is a whole seat, and it is the conservative direction: the null arm gets the same freedom to
    land a big seat in a small bucket that the observed labeling had.
    """
    rng = random.Random(seed)
    seats = sorted(seat_deltas)
    sizes: dict[str, int] = defaultdict(int)
    for seat in seats:
        sizes[seat_instrument[seat]] += 1

    observed_groups: dict[str, list[float]] = defaultdict(list)
    for seat in seats:
        observed_groups[seat_instrument[seat]].extend(seat_deltas[seat])
    observed = spread_statistic(group_stats(observed_groups, threshold_ticks), key, min_pairs)

    names = sorted(sizes)
    at_least = 0
    null_values: list[float] = []
    for _ in range(draws):
        shuffled = list(seats)
        rng.shuffle(shuffled)
        cursor = 0
        groups: dict[str, list[float]] = defaultdict(list)
        for name in names:
            for seat in shuffled[cursor:cursor + sizes[name]]:
                groups[name].extend(seat_deltas[seat])
            cursor += sizes[name]
        value = spread_statistic(group_stats(groups, threshold_ticks), key, min_pairs)
        null_values.append(value)
        if value >= observed:
            at_least += 1

    # (hits + 1) / (draws + 1) — the standard finite-sample correction. A permutation p of
    # exactly 0.0 is not attainable from a finite number of draws and reporting one would
    # overstate what was measured.
    return {
        "statistic": key,
        "observed": observed,
        "null_median": statistics.median(null_values) if null_values else 0.0,
        "null_p95": _p95(null_values),
        "draws": draws,
        "p": (at_least + 1) / (draws + 1),
    }


def strictness(stats: dict[str, dict[str, Any]], scale: dict[str, float],
               threshold_ticks: float, min_pairs: int) -> dict[str, Any]:
    """The fixed tick threshold expressed in each instrument's OWN minute of movement.

    `threshold_ticks / ticks_per_minute` is how much ordinary price movement the gate tolerates
    on that instrument. A ratio far below 1 means the gate demands the fill land inside a
    fraction of one minute's range; far above 1 means it tolerates many minutes of drift. The
    max/min of that quantity across the fleet is how unequal one absolute threshold actually is.
    """
    per: dict[str, float] = {}
    for name, row in stats.items():
        if row["n"] < min_pairs or name not in scale:
            continue
        per[name] = threshold_ticks / scale[name]
    if len(per) < 2:
        return {"per_instrument": per, "ratio": None}
    return {
        "per_instrument": per,
        "strictest": min(per, key=per.get),
        "loosest": max(per, key=per.get),
        "ratio": max(per.values()) / min(per.values()),
    }


# --------------------------------------------------------------------------------------
# corpus (#1246's guardrail)
# --------------------------------------------------------------------------------------

def load_corpus_rows(path: str) -> list[dict[str, Any]]:
    """#1256's labeled corpus, projected onto what a threshold change touches."""
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                rows.append({
                    "seat": str(row["seat_id"]),
                    "label": row["label"] if "label" in row
                             else row["classification"]["label"],
                    "d_e": abs(float(row["deltas"]["d_e"])),
                })
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
    return rows


def corpus_coverage(rows: list[dict[str, Any]], seat_instrument: dict[str, str],
                    scale: dict[str, float]) -> dict[str, int]:
    """How much of a labeled corpus the normalized threshold can actually be evaluated on.

    Split by cause, because the two truncations are fixed differently: an unmapped seat needs a
    wider seat CSV (a corpus captured weeks ago names seats that are no longer `role='bench'`),
    an unscaled symbol needs a wider `measure-scale` run.
    """
    unmapped = unscaled = 0
    for row in rows:
        symbol = seat_instrument.get(row["seat"])
        if not symbol:
            unmapped += 1
        elif not scale.get(symbol):
            unscaled += 1
    return {"loaded": len(rows), "scored": len(rows) - unmapped - unscaled,
            "unmapped_seat_rows": unmapped, "unscaled_symbol_rows": unscaled}


def score_corpus(rows: list[dict[str, Any]], seat_instrument: dict[str, str],
                 scale: dict[str, float], threshold_ticks: float,
                 multiple: float) -> dict[str, Any]:
    """Per-label breach counts under the absolute threshold vs a normalized one.

    The normalized threshold is `multiple` x the instrument's own ticks-per-minute, so it asks
    for the same amount of ORDINARY MOVEMENT on every instrument instead of the same number of
    ticks. #1246's rule is that a gate change is judged here — by which labels start and stop
    breaching — and never by a graduation count. A row whose seat has no instrument mapping or
    no measured scale is reported as unscored rather than silently defaulted onto the absolute
    threshold, which would hide exactly the rows the change cannot be evaluated on.
    """
    per_label: dict[str, dict[str, int]] = defaultdict(
        lambda: {"n": 0, "abs_breach": 0, "norm_breach": 0, "newly_breaching": 0,
                 "newly_passing": 0, "unscored": 0})
    for row in rows:
        bucket = per_label[row["label"]]
        bucket["n"] += 1
        symbol = seat_instrument.get(row["seat"])
        ticks_per_minute = scale.get(symbol) if symbol else None
        abs_breach = row["d_e"] > threshold_ticks
        if abs_breach:
            bucket["abs_breach"] += 1
        if not ticks_per_minute:
            bucket["unscored"] += 1
            continue
        norm_breach = row["d_e"] > multiple * ticks_per_minute
        if norm_breach:
            bucket["norm_breach"] += 1
        if norm_breach and not abs_breach:
            bucket["newly_breaching"] += 1
        if abs_breach and not norm_breach:
            bucket["newly_passing"] += 1
    return {label: dict(counts) for label, counts in per_label.items()}


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def _refuse_truncated_population(what: str, detail: str) -> int:
    """Refuse a quotable CLI verdict computed on part of the population (#1552).

    Exit 2 is deliberate and matches the sibling tool from #1574: a refusal must not be
    confusable with a report the caller can quote.
    """
    print(f"refusing truncated population: {what}. {detail} "
          f"Pass --allow-unmapped to acknowledge the truncated population.", file=sys.stderr)
    return 2


def _warn_truncated(what: str) -> None:
    print(f"WARNING: population is truncated by {what}; these numbers are not the fleet.",
          file=sys.stderr)


def _dump_groups(dump_path: str, seat_instrument: dict[str, str]
                 ) -> tuple[dict[str, list[float]], dict[str, float], int]:
    """-> (seat -> [|d_e| ticks]), (symbol -> tick_size), unmapped-pair count."""
    with open(dump_path, encoding="utf-8") as handle:
        rows = enrich(parse_pair_lines(handle))
    seat_deltas: dict[str, list[float]] = defaultdict(list)
    tick_sizes: dict[str, float] = {}
    unmapped = 0
    for row in rows:
        seat = str(row.get("seat", ""))
        symbol = seat_instrument.get(seat)
        if not symbol:
            unmapped += 1
            continue
        try:
            seat_deltas[seat].append(abs(float(row["d_e"])))
        except (KeyError, TypeError, ValueError):
            continue
        if row.get("tick_size"):
            tick_sizes[symbol] = float(row["tick_size"])
    return seat_deltas, tick_sizes, unmapped


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--seat-instrument", required=True,
                        help="CSV `seat,symbol[,tick_size]` mapping every scored seat to its "
                             "instrument. The dump does not carry the symbol.")
    common.add_argument("--threshold-ticks", type=float, default=DEFAULT_THRESHOLD_TICKS,
                        help="absolute p95 tail threshold in ticks (deployed: band 8 x mult 4).")
    common.add_argument("--min-pairs", type=int, default=DEFAULT_MIN_PAIRS,
                        help="minimum pairs before an instrument's distribution is treated as "
                             "measured rather than listed.")
    common.add_argument("--json", action="store_true", help="emit the report as JSON.")

    p_scale = sub.add_parser("measure-scale", parents=[common],
                             help="derive symbol,ticks_per_minute from the bar cache.")
    p_scale.add_argument("--cache", required=True, help="directory holding <SYM>_stitched.parquet")
    p_scale.add_argument("--lookback-bars", type=int, default=90 * 24 * 60,
                         help="trailing 1m bars to measure (default ~90 days).")

    # #1552: reporting a partial population as though it were the fleet is what manufactured
    # this analysis's first p = 0.0020. The override is explicit so a truncated run cannot be
    # quoted without acknowledging the truncation. Only the two SCORED modes carry it —
    # `measure-scale` derives an input, it does not emit a verdict.
    scored = argparse.ArgumentParser(add_help=False)
    scored.add_argument("--allow-unmapped", action="store_true",
                        help="proceed even though part of the population could not be mapped or "
                             "scaled, acknowledging that the scored population is NOT the fleet "
                             "and the numbers must be quoted with that caveat. Refused by "
                             "default.")

    p_score = sub.add_parser("score", parents=[common, scored],
                             help="score a --dump-pairs capture.")
    p_score.add_argument("dump")
    p_score.add_argument("--scale", help="CSV `symbol,ticks_per_minute` from measure-scale.")
    p_score.add_argument("--draws", type=int, default=2000, help="permutation draws.")
    p_score.add_argument("--seed", type=int, default=1095, help="permutation seed.")
    p_score.add_argument("--statistic", default="tail_rate",
                         choices=("tail_rate", "median", "p95"),
                         help="which per-instrument statistic the null tests the spread of.")

    p_corpus = sub.add_parser("corpus", parents=[common, scored],
                              help="#1246 FP/FN read against #1256's labeled corpus.")
    p_corpus.add_argument("corpus")
    p_corpus.add_argument("--scale", required=True)
    p_corpus.add_argument("--multiple", type=float, default=1.0,
                          help="normalized threshold = multiple x the instrument's own "
                               "ticks-per-minute.")

    args = parser.parse_args(argv)
    seat_instrument = load_seat_instruments(args.seat_instrument)
    if not seat_instrument:
        print(f"no usable rows in {args.seat_instrument}", file=sys.stderr)
        return 2

    if args.mode == "measure-scale":
        tick_sizes: dict[str, float] = {}
        with open(args.seat_instrument, encoding="utf-8") as handle:
            for row in csv.reader(handle):
                if len(row) >= 3 and row[1].strip():
                    try:
                        tick_sizes[row[1].strip()] = float(row[2])
                    except ValueError:
                        continue
        if not tick_sizes:
            print("measure-scale needs tick sizes: use a 3-column seat,symbol,tick_size CSV",
                  file=sys.stderr)
            return 2
        scale = measure_scale(args.cache, set(seat_instrument.values()), tick_sizes,
                              args.lookback_bars)
        if args.json:
            print(json.dumps(scale, indent=2, sort_keys=True))
        else:
            print("symbol,ticks_per_minute")
            for symbol in sorted(scale, key=lambda s: -scale[s]):
                print(f"{symbol},{scale[symbol]:.4f}")
        return 0

    scale = load_scale(args.scale) if getattr(args, "scale", None) else {}

    if args.mode == "corpus":
        rows = load_corpus_rows(args.corpus)
        if not rows:
            print(f"no usable labeled rows in {args.corpus}", file=sys.stderr)
            return 2
        coverage = corpus_coverage(rows, seat_instrument, scale)
        truncated = coverage["loaded"] - coverage["scored"]
        if truncated and not args.allow_unmapped:
            return _refuse_truncated_population(
                f"{truncated} of {coverage['loaded']} labeled rows cannot be scored "
                f"({coverage['unmapped_seat_rows']} with no seat mapping, "
                f"{coverage['unscaled_symbol_rows']} whose symbol has no ticks-per-minute)",
                "Every breach->pass and pass->breach count below would be computed on the "
                "remainder, which understates the detections the normalized threshold loses.")
        labels = score_corpus(rows, seat_instrument, scale, args.threshold_ticks, args.multiple)
        if args.json:
            print(json.dumps({"labels": labels,
                              "rows_loaded": coverage["loaded"],
                              "rows_scored": coverage["scored"],
                              "unmapped_seat_rows": coverage["unmapped_seat_rows"],
                              "unscaled_symbol_rows": coverage["unscaled_symbol_rows"],
                              "unmapped_acknowledged": bool(truncated
                                                            and args.allow_unmapped)},
                             indent=2, sort_keys=True))
            return 0
        if truncated:
            _warn_truncated("labeled rows that cannot be mapped or scaled")
        print(f"labeled-corpus FP/FN — absolute {args.threshold_ticks:g}t vs normalized "
              f"{args.multiple:g}x ticks-per-minute, {coverage['loaded']} loaded / "
              f"{coverage['scored']} scored labeled pairs")
        print(f"{'label':<24}{'n':>6}{'abs':>6}{'norm':>6}{'+breach':>9}{'+pass':>7}{'unscored':>10}")
        for label in sorted(labels):
            c = labels[label]
            print(f"{label:<24}{c['n']:>6}{c['abs_breach']:>6}{c['norm_breach']:>6}"
                  f"{c['newly_breaching']:>9}{c['newly_passing']:>7}{c['unscored']:>10}")
        return 0

    seat_deltas, tick_sizes, unmapped = _dump_groups(args.dump, seat_instrument)
    if not seat_deltas:
        print(f"no mapped PAIR rows in {args.dump}", file=sys.stderr)
        return 2
    if unmapped and not args.allow_unmapped:
        return _refuse_truncated_population(
            f"{unmapped} dump pairs have no seat mapping; "
            f"{sum(len(v) for v in seat_deltas.values())} would be scored",
            "A partial seat map does not weaken this null toward no-finding — the run that "
            "dropped 483 of 1,003 pairs reported p = 0.0020 against 0.157 on the full "
            "population.")

    groups: dict[str, list[float]] = defaultdict(list)
    seats_per: dict[str, set[str]] = defaultdict(set)
    for seat, deltas in seat_deltas.items():
        symbol = seat_instrument[seat]
        groups[symbol].extend(deltas)
        seats_per[symbol].add(seat)
    stats = group_stats(groups, args.threshold_ticks)
    # A partial --scale narrows the strictness ratio silently: `strictness` skips any instrument
    # it has no ticks-per-minute for, so the max/min this issue quotes as 23x would be taken over
    # whichever instruments happened to survive the measure-scale run. Omitting --scale entirely
    # is not truncation — no strictness claim is made then.
    unscaled = sorted(name for name, row in stats.items()
                      if row["n"] >= args.min_pairs and name not in scale)
    if scale and unscaled and not args.allow_unmapped:
        return _refuse_truncated_population(
            f"{len(unscaled)} measured instrument(s) have no ticks-per-minute in --scale "
            f"({', '.join(unscaled)})",
            "The strictness ratio would be the spread over the instruments that happen to be "
            "in the scale CSV, not over the fleet.")
    null = seat_permutation_null(seat_deltas, seat_instrument, args.threshold_ticks,
                                 args.statistic, args.min_pairs, args.draws, args.seed)
    strict = strictness(stats, scale, args.threshold_ticks, args.min_pairs)

    report = {
        "pairs": sum(len(v) for v in seat_deltas.values()),
        "unmapped_pairs": unmapped,
        "unscaled_measured_instruments": unscaled,
        "unmapped_acknowledged": bool((unmapped or unscaled) and args.allow_unmapped),
        "threshold_ticks": args.threshold_ticks,
        "min_pairs": args.min_pairs,
        "instruments": {
            name: dict(row, seats=len(seats_per[name]),
                       ticks_per_minute=scale.get(name),
                       measured=row["n"] >= args.min_pairs)
            for name, row in stats.items()
        },
        "null": null,
        "strictness": strict,
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=float))
        return 0

    if unmapped or unscaled:
        _warn_truncated("unmapped pairs or unscaled measured instruments")
    print(f"pairs={report['pairs']} unmapped={unmapped} threshold={args.threshold_ticks:g}t "
          f"min_pairs={args.min_pairs}")
    print(f"{'inst':<6}{'n':>6}{'seats':>6}{'t/min':>9}{'med|de|':>9}{'p95|de|':>9}"
          f"{'tail%':>7}{'gate/min':>10}")
    for name in sorted(stats, key=lambda s: -(scale.get(s) or 0)):
        row = stats[name]
        tpm = scale.get(name)
        flag = "" if row["n"] >= args.min_pairs else "  (under min-pairs)"
        gate = f"{args.threshold_ticks / tpm:>10.2f}" if tpm else f"{'-':>10}"
        print(f"{name:<6}{row['n']:>6}{len(seats_per[name]):>6}"
              f"{(f'{tpm:.2f}' if tpm else '-'):>9}"
              f"{row['median']:>9.1f}{row['p95']:>9.1f}{100 * row['tail_rate']:>6.0f}%{gate}{flag}")
    print(f"\nseat-permutation null on between-instrument spread of {null['statistic']}:")
    print(f"  observed={null['observed']:.4f}  null median={null['null_median']:.4f}  "
          f"null p95={null['null_p95']:.4f}  draws={null['draws']}  p={null['p']:.4f}")
    if strict.get("ratio"):
        print(f"\nstrictness of one absolute {args.threshold_ticks:g}t threshold:")
        print(f"  strictest {strict['strictest']} "
              f"({strict['per_instrument'][strict['strictest']]:.2f} min of movement) .. "
              f"loosest {strict['loosest']} "
              f"({strict['per_instrument'][strict['loosest']]:.2f}) — ratio {strict['ratio']:.1f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
