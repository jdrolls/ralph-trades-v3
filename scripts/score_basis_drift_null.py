#!/usr/bin/env python3
"""Epic #1095: does the price-frame offset DRIFT within a session, or is that a free fit?

The open lever
--------------
Six runs on this epic have chipped at one unexplained blocker: the scored `exec_failed` fleet
fails on entry fill-delta **p95** — 56 / 71 / 107 / 135 / 139 / 147 / 156 / 230 / 237 ticks
against a 32-tick threshold — while its entry MEDIANS sit at -0.00 .. -5.84 t. #1524 removed the
exit leg, #1526 the direction mixture, #1543 the centre confound, #1552 the instrument. Each
comment ended by naming the same remaining structure:

    the within-session drift of the price-frame offset — on seat 253 the session basis walks
    -33.6 -> -24.3 across three weeks with a 3-8 point residual spread INSIDE each session,
    which a single per-session median cannot track.

`execution_verify.accumulate_window` recovers exactly one frame offset per (seat, session): the
median of `live_entry - bt_entry` over that session's pairs. If the true offset moves during the
session, every pair is measured against a stale centre and the residual lands in the tail — the
exact shape the fleet shows.

Why this tool exists rather than a patch
----------------------------------------
Because that story is also what a *time-structured basis model with more free parameters* looks
like when it is fitted to noise. #1526 established the standing rule for this epic:

    fitting MORE basis parameters to a session shrinks the residuals no matter what the extra
    parameters mean, because they spend degrees of freedom on the same data.

`score_basis_split_null.py` is that control for basis *partitions* (direction, session half).
This is its sibling for basis models that read the clock: a rolling local median, contiguous
time blocks, and a robust linear trend. The null differs from the candidate in **exactly one
respect** — whether time means anything:

  * same sessions, same pairs, same raw entry diffs;
  * same model, same window/floor, same fail-closed fallback to the session-wide median;
  * same number of fitted parameters;
  * the same scored population, selected on session SIZE alone so the permutation cannot
    change which sessions enter the comparison;
  * the pairs' positions IN TIME are permuted within the session.

A drift model that cannot beat that null has not shown the frame moves. It has shown that
fitting a curve to 12 numbers reduces their spread.

Read-only. Consumes an `execution_verify.py --dump-pairs` capture; never touches a database,
never changes a verdict, and nothing here is wired into the scorer. Per #1246 a fill-delta gate
change is judged by FP/FN against #1256's labeled corpus (`corpus` mode), never by how many
seats graduate — and it is an operator decision either way.

Modes
-----
    # 1. score a production dump against the time-shuffle null
    engine/.venv/bin/python3 scripts/execution_verify.py \
        --include-failed --cross-seat-fills --dry-run --dump-pairs > pairs.txt
    scripts/score_basis_drift_null.py score pairs.txt --candidate local --draws 2000

    # 2. #1246's guardrail: what the model does to #1256's labeled corpus
    scripts/score_basis_drift_null.py corpus \
        scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl --candidate local

Population adequacy (#1574)
---------------------------
A pair with no usable `bt_t` cannot be scored by any arm of a time model, so it is dropped.
Every mode reported that count from the start — and then emitted a fully quotable verdict
anyway. Visibility was the design intent; enforcement was not, and both halves of this tool
could be walked through the gap:

  * `corpus` is #1246's guardrail, and it exits 0 when the collateral ratio falls below 1.0 —
    the "this basis model is safe to enable" signal. On the 43-seat fixture `linear` scores
    ratio 3.94 and is rejected. With `timing` absent from the GENUINE_SLIPPAGE and BRACKET_FLIP
    rows, the same model scores ratio 0.20 and exits 0: the undated rows are exactly the
    detections it would have been charged for, so losing them buys the model a pass on the one
    gate standing between this epic and a slippage-laundering basis change.
  * `score` amplifies rather than merely weakens. A capture with 480 of 504 pairs undated
    printed "BEATS the time-shuffled null" at p = 0.0005 with a candidate p95 of 0.00t, against
    5.68t on the same population fully dated.

So every mode now REFUSES a truncated population (exit 2) unless `--allow-undated` says out
loud that the numbers are not the fleet, and the acknowledgement is stamped into the JSON
(`undated_acknowledged`) so a quoted artifact carries it rather than a terminal the operator
may not have read. The gate is inert on the published runs — every reproduction in
`docs/forward-testing/1574-basis-drift-null.md` had 0 undated, and all three candidates score
bit-identically before and after.

Exit status
-----------
0  `score`: the candidate beat the null at --alpha on at least one reported statistic.
   `corpus`: the model's collateral ratio is below 1.0.
1  the candidate did not beat the null / churned more labeled pairs than it fixed.
2  usage or input error — including a refused truncated population (see above). Deliberately
   NOT 0 or 1: a refusal must not be confusable with either verdict.

Refs #1095, #1574, #1552, #1526, #1525, #1543, #1524, #1246, #1256, #835, #1174.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
from collections import defaultdict
from typing import Any, Callable, Iterable, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Reuse the dump parser, the tick-size recovery and the labeled-corpus loader rather than
# re-deriving them. `enrich` recovers each pair's tick size from the identity the dump itself
# satisfies and repairs the near-zero-`d_e` rows that cannot invert it; duplicating that would
# be a second place for it to drift.
from score_basis_split_null import (  # noqa: E402
    _median,
    _p95,
    enrich,
    load_corpus,
    parse_pair_lines,
)

#: The deployed absolute p95 tail threshold in ticks: `band_ticks` (8) x `fill_delta_tail_mult`
#: (4.0). The tail rate against it is the statistic this epic's blocker is actually stated in.
DEFAULT_TAIL_TICKS = 32.0

#: Neighbours (EXCLUDING the pair itself) that a rolling local basis reads.
DEFAULT_LOCAL_WINDOW = 4

#: Pairs a contiguous time block needs before it may carry its own basis.
DEFAULT_BLOCK_SIZE = 5

#: Pairs a session needs before a linear trend may be fitted to it.
DEFAULT_LINEAR_MIN_PAIRS = 5

#: Hard floor on the local window. A window of 1 makes the basis the single neighbour's own
#: diff; a window of 0 would make it the PAIR's own diff, scoring a delta of exactly 0.0 and
#: passing the band unconditionally. That is a fail-open hole in a fidelity gate, so the floor
#: is a safety property, not a tuning knob — see the same clamp on #1525's per-direction floor.
MIN_LOCAL_WINDOW = 2

#: Same reasoning for a self-inclusive block: a block of 1 sets the band centre to its own
#: member's diff.
MIN_BLOCK_SIZE = 3

#: Fitted sessions a seat needs before the `drift` report prints a p95 of its drift magnitudes.
MIN_SESSIONS_FOR_P95 = 5


# --------------------------------------------------------------------------------------
# time
# --------------------------------------------------------------------------------------

def pair_time(row: dict[str, Any]) -> Optional[float]:
    """The pair's backtest entry timestamp, or None when the dump did not carry one.

    The BACKTEST clock is the right axis: it is the one the basis is a correction TO, it is
    present for every pair the scorer accepted, and it cannot be moved by the live-side
    lateness the frame offset is partly made of.
    """
    raw = row.get("bt_t")
    if raw in (None, "", "None"):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def order_session(pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Session pairs in backtest-entry order. Ties keep their dump order (stable sort)."""
    return sorted(pairs, key=lambda p: p["_t"])


# --------------------------------------------------------------------------------------
# candidate basis models
# --------------------------------------------------------------------------------------
#
# Every model has the same signature and the same contract: given ONE session's pairs already
# ordered in time, return one basis per pair, in that same order. A model that cannot fit
# (too few pairs) returns the session-wide median for every pair — the deployed behaviour —
# so the candidate can never be scored on a session the deployed scorer would treat
# differently from the null arm.

def basis_session_wide(ordered: list[dict[str, Any]], **_: Any) -> list[float]:
    """The deployed model: one median per (seat, session)."""
    session_basis = _median([p["raw_diff"] for p in ordered])
    return [session_basis] * len(ordered)


def basis_local(ordered: list[dict[str, Any]], window: int = DEFAULT_LOCAL_WINDOW,
                **_: Any) -> list[float]:
    """Rolling LEAVE-ONE-OUT median of the `window` nearest-in-time neighbours.

    Leave-one-out is not a refinement, it is the safety property. A self-inclusive local window
    lets a pair pull the band centre toward its own fill, and at window 1 it sets the centre TO
    its own fill: delta 0.0, band passed unconditionally, gate fail-open. Excluding the pair
    makes the basis an estimate of the frame AROUND it, which is the only thing the deployed
    session median is trying to be.
    """
    window = max(MIN_LOCAL_WINDOW, int(window))
    count = len(ordered)
    if count <= window:
        return basis_session_wide(ordered)
    diffs = [p["raw_diff"] for p in ordered]
    out: list[float] = []
    for index in range(count):
        # `window` nearest neighbours in index space, self excluded. Near a session edge the
        # window is one-sided, which is what "nearest in time" means there.
        low = index - window // 2
        high = low + window + 1
        if low < 0:
            low, high = 0, window + 1
        if high > count:
            low, high = count - window - 1, count
        neighbours = [diffs[j] for j in range(low, high) if j != index]
        out.append(_median(neighbours))
    return out


def basis_blocks(ordered: list[dict[str, Any]], block_size: int = DEFAULT_BLOCK_SIZE,
                 **_: Any) -> list[float]:
    """Contiguous equal-size time blocks, each carrying its own median.

    The coarse, self-inclusive form of the same claim, and the one directly comparable to
    #1525's per-direction split: a partition of the session into `n / block_size` groups. A
    trailing block short of `block_size` falls back to the session-wide basis rather than
    fitting a centre to two points.
    """
    block_size = max(MIN_BLOCK_SIZE, int(block_size))
    count = len(ordered)
    if count < block_size:
        return basis_session_wide(ordered)
    session_basis = _median([p["raw_diff"] for p in ordered])
    out: list[float] = []
    for start in range(0, count, block_size):
        members = ordered[start:start + block_size]
        block_basis = (_median([p["raw_diff"] for p in members])
                       if len(members) >= block_size else session_basis)
        out.extend([block_basis] * len(members))
    return out


def _theil_sen(times: list[float], values: list[float]) -> tuple[float, float]:
    """Robust (median-of-pairwise-slopes) line fit. Returns (slope, intercept)."""
    slopes = []
    count = len(times)
    for i in range(count):
        for j in range(i + 1, count):
            dt = times[j] - times[i]
            if dt:
                slopes.append((values[j] - values[i]) / dt)
    if not slopes:
        return 0.0, _median(values)
    slope = statistics.median(slopes)
    intercept = statistics.median([v - slope * t for t, v in zip(times, values)])
    return slope, intercept


def basis_linear(ordered: list[dict[str, Any]], min_pairs: int = DEFAULT_LINEAR_MIN_PAIRS,
                 **_: Any) -> list[float]:
    """A robust linear trend in time — the literal reading of "the basis walks".

    Theil-Sen rather than least squares: the residual this epic is chasing is a heavy tail, and
    a least-squares line is steered by exactly the outliers under investigation.
    """
    min_pairs = max(3, int(min_pairs))
    if len(ordered) < min_pairs:
        return basis_session_wide(ordered)
    times = [p["_t"] for p in ordered]
    values = [p["raw_diff"] for p in ordered]
    if len(set(times)) < 2:
        return basis_session_wide(ordered)
    slope, intercept = _theil_sen(times, values)
    return [intercept + slope * t for t in times]


MODELS: dict[str, Callable[..., list[float]]] = {
    "local": basis_local,
    "blocks": basis_blocks,
    "linear": basis_linear,
}


# --------------------------------------------------------------------------------------
# scoring
# --------------------------------------------------------------------------------------

def _delta_ticks(pair: dict[str, Any], basis: float) -> float:
    return abs(pair["bt_dir"] * ((float(pair["lv_e"]) - basis) - float(pair["bt_e"]))
               / pair["tick_size"])


def score_model(sessions: dict[Any, list[dict[str, Any]]],
                model: Callable[..., list[float]],
                params: dict[str, Any],
                tail_ticks: float,
                shuffle_seed: Optional[int] = None) -> dict[str, float]:
    """|entry delta| median, p95 and tail rate under one basis model.

    `shuffle_seed` is the null: it permutes the session's TIMESTAMPS across its pairs, so the
    model spends the identical number of parameters on the identical numbers and only the
    temporal relationship is destroyed. The candidate arm and every null draw run through this
    one function, so no rule can be applied to one and not the other.

    Permuting the timestamps is not the same as permuting the list — and the difference is
    load-bearing. `basis_local` and `basis_blocks` read POSITION, so shuffling the list is
    enough to blind them; `basis_linear` reads each pair's own `_t`, which travels WITH the
    pair, so a list shuffle leaves its fit bit-identical and it scores p = 1.0000 on every
    statistic by construction — a null that can never reject. Reassigning the timestamps blinds
    every model in the family, whichever axis it reads.
    """
    rng = random.Random(shuffle_seed) if shuffle_seed is not None else None
    deltas: list[float] = []
    for pairs in sessions.values():
        if rng is not None:
            stamps = [p["_t"] for p in pairs]
            rng.shuffle(stamps)
            pairs = [dict(pair, _t=stamp) for pair, stamp in zip(pairs, stamps)]
        ordered = order_session(pairs)
        bases = model(ordered, **params)
        for pair, basis in zip(ordered, bases):
            deltas.append(_delta_ticks(pair, basis))
    tail = (sum(1 for d in deltas if d > tail_ticks) / len(deltas)) if deltas else 0.0
    return {"median": _median(deltas), "p95": _p95(deltas), "tail_rate": tail}


def load_dump(path: str) -> tuple[list[dict[str, Any]], int]:
    """Enriched, time-stamped pairs from a --dump-pairs capture, plus the undated count.

    #1552's method note, generalised: a partial mapping does not merely weaken a measurement,
    it can manufacture significance. Pairs with no usable timestamp cannot be scored by ANY
    arm of a time model, so they are dropped from the candidate, the null AND the deployed
    baseline together — and the count is reported on every run so a caller can see whether the
    scored population is the fleet.
    """
    stream = sys.stdin if path == "-" else open(path, encoding="utf-8")
    with stream:
        rows = enrich(parse_pair_lines(stream))
    dated, undated = [], 0
    for row in rows:
        stamp = pair_time(row)
        if stamp is None:
            undated += 1
            continue
        row["_t"] = stamp
        dated.append(row)
    return dated, undated


def group_sessions(rows: Iterable[dict[str, Any]]) -> dict[Any, list[dict[str, Any]]]:
    """One group per (seat, session) — the exact unit `accumulate_window` derives a basis for."""
    sessions: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        sessions[(row.get("seat"), row.get("sess"))].append(row)
    return dict(sessions)


def _eligible(candidate: str, pairs: list[dict[str, Any]], params: dict[str, Any]) -> bool:
    """Can this model fit more than one centre to this session — on SIZE alone?

    Eligibility must be **arrangement-independent**: it decides which sessions enter the
    comparison, and the timestamp permutation must not be able to change that set. Asking
    "does the fitted output differ from the session median?" is the obvious test and the wrong
    one — it consults the observed time structure, so the candidate arm would be selected on
    the very thing under test while the null arm inherits a population chosen for it. Every
    predicate below reads only counts and the number of distinct timestamps, both of which a
    permutation preserves exactly.
    """
    count = len(pairs)
    if candidate == "local":
        return count > max(MIN_LOCAL_WINDOW, int(params.get("window", DEFAULT_LOCAL_WINDOW)))
    if candidate == "blocks":
        # Two full blocks, or the partition IS the session and both arms score it identically.
        return count >= 2 * max(MIN_BLOCK_SIZE, int(params.get("block_size",
                                                               DEFAULT_BLOCK_SIZE)))
    if candidate == "linear":
        return (count >= max(3, int(params.get("min_pairs", DEFAULT_LINEAR_MIN_PAIRS)))
                and len({p["_t"] for p in pairs}) >= 2)
    return True


def fitted_sessions(sessions: dict[Any, list[dict[str, Any]]],
                    candidate: str,
                    params: dict[str, Any]) -> dict[Any, list[dict[str, Any]]]:
    """Only the sessions the model can fit more than one centre to.

    A session the model leaves whole is scored identically by both arms and only dilutes the
    comparison toward "no difference". Selection happens ONCE, before any draw, so candidate,
    null and deployed baseline all score one population — and by `_eligible` it is a population
    the permutation cannot change.
    """
    return {key: pairs for key, pairs in sessions.items()
            if _eligible(candidate, pairs, params)}


def session_drift_ticks(ordered: list[dict[str, Any]]) -> Optional[float]:
    """How far the frame offset moves across ONE session, in ticks, or None if unfittable.

    The Theil-Sen slope times the session's own time span: the magnitude the deployed
    single-median basis is unable to follow. Sign discarded — the question is displacement,
    not direction.
    """
    if len(ordered) < 3:
        return None
    times = [p["_t"] for p in ordered]
    if len(set(times)) < 2:
        return None
    slope, _ = _theil_sen(times, [p["raw_diff"] for p in ordered])
    tick = _median([p["tick_size"] for p in ordered]) or 1.0
    return abs(slope * (max(times) - min(times))) / tick


def drift_report(sessions: dict[Any, list[dict[str, Any]]],
                 tail_ticks: float) -> list[dict[str, Any]]:
    """Per-seat drift magnitude alongside the deployed tail, worst drift first.

    DESCRIPTIVE ONLY. This is the measurement the `score` mode's null exists to discipline: a
    seat-level table of "drift" against "tail" is exactly the confounded shape #1552 showed can
    manufacture significance, because both columns are properties of the same seats. It is
    reported so an operator can see the sizes involved, and it must not be quoted as evidence
    that drift causes the tail — `score` is what tests that.
    """
    per_seat: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"sessions": 0, "pairs": 0, "drifts": [], "deltas": []})
    for (seat, _sess), pairs in sessions.items():
        ordered = order_session(pairs)
        row = per_seat[str(seat)]
        row["sessions"] += 1
        row["pairs"] += len(ordered)
        drift = session_drift_ticks(ordered)
        if drift is not None:
            row["drifts"].append(drift)
        for pair, basis in zip(ordered, basis_session_wide(ordered)):
            row["deltas"].append(_delta_ticks(pair, basis))

    out = []
    for seat, row in per_seat.items():
        deltas = row["deltas"]
        out.append({
            "seat": seat,
            "sessions": row["sessions"],
            "pairs": row["pairs"],
            "median_session_drift_ticks": _median(row["drifts"]) if row["drifts"] else None,
            # `_p95` is an order statistic with no interpolation: on two values it returns the
            # SMALLER one, which prints as a p95 below the median and reads as a data error.
            # Withhold it rather than print a number that is not a tail.
            "p95_session_drift_ticks": (_p95(row["drifts"])
                                        if len(row["drifts"]) >= MIN_SESSIONS_FOR_P95 else None),
            "deployed_median_ticks": _median(deltas),
            "deployed_p95_ticks": _p95(deltas),
            "deployed_tail_rate": (sum(1 for d in deltas if d > tail_ticks) / len(deltas)
                                   if deltas else 0.0),
        })
    out.sort(key=lambda r: (r["median_session_drift_ticks"] is None,
                            -(r["median_session_drift_ticks"] or 0.0)))
    return out


# --------------------------------------------------------------------------------------
# #1246's labeled-corpus guardrail
# --------------------------------------------------------------------------------------

def score_corpus(rows: list[dict[str, Any]],
                 model: Callable[..., list[float]],
                 params: dict[str, Any]) -> dict[str, Any]:
    """Per-label band crossings when the basis is re-derived by a time model.

    #1246's standing rule: judge a gate change by FP/FN against the labeled set, never by how
    many seats graduated.

      FRAME_OFFSET     breach->pass  = the INTENDED correction (the frame really was unrecovered)
      GENUINE_SLIPPAGE breach->pass  = a FALSE NEGATIVE: real slippage the gate used to catch
      GENUINE_SLIPPAGE pass->breach  = a FALSE POSITIVE: a clean fill newly flagged

    A model worth enabling moves the first bucket and leaves the other two near zero.
    """
    sessions: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    undated = 0
    for row in rows:
        stamp = pair_time(row)
        if stamp is None:
            undated += 1
            continue
        row = dict(row, _t=stamp)
        sessions[(row["seat"], row["sess"])].append(row)

    crossings: dict[str, dict[str, int]] = defaultdict(lambda: {"breach_to_pass": 0,
                                                                "pass_to_breach": 0})
    per_label: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for pairs in sessions.values():
        ordered = order_session(pairs)
        session_bases = basis_session_wide(ordered)
        model_bases = model(ordered, **params)
        for pair, session_basis, basis in zip(ordered, session_bases, model_bases):
            before = _delta_ticks(pair, session_basis)
            after = _delta_ticks(pair, basis)
            per_label[pair["label"]].append((before, after))
            band = pair["band_ticks"]
            if before > band >= after:
                crossings[pair["label"]]["breach_to_pass"] += 1
            elif after > band >= before:
                crossings[pair["label"]]["pass_to_breach"] += 1

    summary = {}
    for label, deltas in sorted(per_label.items()):
        before = [d[0] for d in deltas]
        after = [d[1] for d in deltas]
        summary[label] = {
            "n": len(deltas),
            "median_before_ticks": _median(before),
            "median_after_ticks": _median(after),
            "p95_before_ticks": _p95(before),
            "p95_after_ticks": _p95(after),
            **crossings[label],
        }
    intended = summary.get("FRAME_OFFSET", {}).get("breach_to_pass", 0)
    # Every crossing that is not the intended correction counts against the model, INCLUDING
    # `FRAME_OFFSET pass->breach`. The sibling `score_basis_split_null.score_corpus` omits that
    # term; omitting it lets a model manufacture new frame-offset breaches, land one intended
    # fix and report a collateral ratio of 0.0. This tool is deliberately stricter — a
    # divergence in the fail-closed direction only.
    collateral = sum(summary.get(label, {}).get(direction, 0)
                     for label in ("GENUINE_SLIPPAGE", "BRACKET_FLIP")
                     for direction in ("breach_to_pass", "pass_to_breach"))
    collateral += summary.get("FRAME_OFFSET", {}).get("pass_to_breach", 0)
    return {
        "labels": summary,
        "undated_rows": undated,
        "intended_frame_offset_fixes": intended,
        "collateral_label_crossings": collateral,
        # The whole verdict in one number. Above 1.0 the model moves more pairs it must not
        # touch than pairs it exists to fix.
        "collateral_ratio": (collateral / intended) if intended else None,
    }


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def _model_params(args: argparse.Namespace) -> dict[str, Any]:
    return {"window": args.window, "block_size": args.block_size,
            "min_pairs": args.linear_min_pairs}


def _add_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--candidate", choices=sorted(MODELS), default="local",
                        help="which time-structured basis model to score. Default: local.")
    parser.add_argument("--window", type=int, default=DEFAULT_LOCAL_WINDOW,
                        help=f"'local': leave-one-out neighbours read per pair. Clamped to "
                             f">= {MIN_LOCAL_WINDOW}. Default {DEFAULT_LOCAL_WINDOW}.")
    parser.add_argument("--block-size", type=int, default=DEFAULT_BLOCK_SIZE,
                        help=f"'blocks': pairs per contiguous time block. Clamped to >= "
                             f"{MIN_BLOCK_SIZE}. Default {DEFAULT_BLOCK_SIZE}.")
    parser.add_argument("--linear-min-pairs", type=int, default=DEFAULT_LINEAR_MIN_PAIRS,
                        help=f"'linear': pairs a session needs before a trend is fitted. "
                             f"Default {DEFAULT_LINEAR_MIN_PAIRS}.")


def _add_undated_arg(parser: argparse.ArgumentParser) -> None:
    # #1574: reporting a partial time population as though it were the fleet let a basis model
    # launder real slippage detections and manufacture a null result. The override is explicit
    # so an operator cannot quote a truncated run without acknowledging that limitation.
    parser.add_argument("--allow-undated", action="store_true",
                        help="proceed even though rows lacking bt_t were dropped, acknowledging "
                             "that the scored population is NOT the fleet and the numbers must "
                             "be quoted with that caveat. Refused by default.")


def _refuse_undated_population(undated: int, dated: int, unit: str) -> int:
    """Refuse a quotable CLI verdict whose time population is incomplete (#1574)."""
    print(f"refusing truncated population: {undated} undated {unit}; {dated} dated {unit} "
          f"would be scored. Pass --allow-undated to acknowledge the truncated population.",
          file=sys.stderr)
    return 2


def _run_score(args: argparse.Namespace) -> int:
    try:
        rows, undated = load_dump(args.dump)
    except OSError as exc:
        print(f"cannot read {args.dump}: {exc}", file=sys.stderr)
        return 2
    if undated and not args.allow_undated:
        return _refuse_undated_population(undated, len(rows), "pairs")
    if not rows:
        print(f"no time-stamped PAIR lines in {args.dump} — was --dump-pairs passed?",
              file=sys.stderr)
        return 2

    model = MODELS[args.candidate]
    params = _model_params(args)
    sessions = group_sessions(rows)
    all_sessions = len(sessions)
    if args.fitted_only:
        sessions = fitted_sessions(sessions, args.candidate, params)
        if not sessions:
            print(f"candidate '{args.candidate}' fits no session in this dump", file=sys.stderr)
            return 2

    baseline = score_model(sessions, basis_session_wide, {}, args.tail_ticks)
    observed = score_model(sessions, model, params, args.tail_ticks)

    null: dict[str, list[float]] = {"median": [], "p95": [], "tail_rate": []}
    for draw in range(args.draws):
        drawn = score_model(sessions, model, params, args.tail_ticks, shuffle_seed=draw)
        for stat, value in drawn.items():
            null[stat].append(value)

    # One-sided: how often does a TIME-BLIND fit of the same model do at least as well as the
    # candidate? Lower is better for all three statistics.
    #
    # The +1 in both terms is the standard Monte-Carlo permutation correction (Phipson &
    # Smyth): the observed arrangement is itself one draw from the permutation distribution, so
    # p = 0 is not attainable and reporting it overstates the evidence. It also bounds the
    # smallest reportable p at 1/(draws+1), which is the honest resolution of the run.
    pvalues = {stat: (1 + sum(1 for v in null[stat] if v <= observed[stat])) / (1 + args.draws)
               for stat in null}
    # Three statistics are tested per run, so the per-statistic threshold is Bonferroni-
    # corrected. Without it, "beats the null on ANY of three" inflates the family-wise error
    # rate above the stated alpha — which for a tool whose entire job is to stop this epic
    # believing free wins would be the exact failure it exists to prevent.
    per_stat_alpha = args.alpha / len(pvalues)
    beats = {stat: pvalues[stat] < per_stat_alpha for stat in pvalues}

    verdict = {
        "candidate": args.candidate,
        "params": params,
        "draws": args.draws,
        "alpha": args.alpha,
        "per_statistic_alpha_bonferroni": per_stat_alpha,
        "statistics_tested": sorted(pvalues),
        "tail_ticks": args.tail_ticks,
        "sessions_in_dump": all_sessions,
        "sessions_scored": len(sessions),
        "pairs_scored": sum(len(v) for v in sessions.values()),
        "undated_pairs_excluded": undated,
        "undated_acknowledged": bool(undated and args.allow_undated),
        "deployed": baseline,
        "candidate_stats": observed,
        "null_median_of_draws": {stat: _median(values) for stat, values in null.items()},
        "p": pvalues,
        "beats_null": {stat: beats[stat] for stat in beats},
        "beats_null_any": any(beats.values()),
    }

    if args.json:
        print(json.dumps(verdict, indent=2, sort_keys=True))
    else:
        if undated:
            print("WARNING: population is truncated by undated pairs; these numbers are not "
                  "the fleet.", file=sys.stderr)
        print(f"basis-drift null model — candidate={args.candidate} params={params} "
              f"draws={args.draws}")
        print(f"  scored: {len(sessions)}/{all_sessions} sessions, "
              f"{verdict['pairs_scored']} pairs   undated={undated}"
              + ("   <-- excluded from every arm" if undated else ""))
        header = f"  {'':<26}{'median':>10}{'p95':>12}{'tail>' + str(args.tail_ticks):>14}"
        print(header)
        for name, stats in (("session-wide (deployed)", baseline),
                            ("candidate", observed),
                            ("time-shuffled null (med)", verdict["null_median_of_draws"])):
            print(f"  {name:<26}{stats['median']:>9.2f}t{stats['p95']:>11.2f}t"
                  f"{stats['tail_rate'] * 100:>13.1f}%")
        print(f"  {'permutation p':<26}{pvalues['median']:>10.4f}{pvalues['p95']:>12.4f}"
              f"{pvalues['tail_rate']:>14.4f}   (alpha={args.alpha}, Bonferroni per-statistic "
              f"{per_stat_alpha:.4f} over {len(pvalues)} statistics)")
        for stat in ("median", "p95", "tail_rate"):
            print(f"  {stat:>9}: " + ("BEATS the time-shuffled null — the frame really moves"
                                      if beats[stat] else
                                      "INDISTINGUISHABLE from a time-blind fit of the same "
                                      "model — degrees-of-freedom artifact"))
    return 0 if verdict["beats_null_any"] else 1


def _run_corpus(args: argparse.Namespace) -> int:
    try:
        rows = load_corpus(args.corpus)
    except OSError as exc:
        print(f"cannot read {args.corpus}: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print(f"no usable labeled rows in {args.corpus}", file=sys.stderr)
        return 2
    undated = sum(pair_time(row) is None for row in rows)
    if undated and not args.allow_undated:
        return _refuse_undated_population(undated, len(rows) - undated, "labeled rows")
    report = score_corpus(rows, MODELS[args.candidate], _model_params(args))
    report["rows_scored"] = len(rows) - undated
    report["undated_acknowledged"] = bool(undated and args.allow_undated)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        if undated:
            print("WARNING: population is truncated by undated labeled rows; these numbers are "
                  "not the fleet.", file=sys.stderr)
        print(f"labeled-corpus FP/FN — candidate={args.candidate} "
              f"params={_model_params(args)}, {len(rows)} loaded / {report['rows_scored']} "
              f"scored labeled pairs, "
              f"undated={report['undated_rows']}")
        print(f"  {'label':<18} {'n':>5} {'median before->after':>24} "
              f"{'breach->pass':>13} {'pass->breach':>13}")
        for label, stats in report["labels"].items():
            print(f"  {label:<18} {stats['n']:>5} "
                  f"{stats['median_before_ticks']:>10.2f}t ->{stats['median_after_ticks']:>9.2f}t "
                  f"{stats['breach_to_pass']:>13} {stats['pass_to_breach']:>13}")
        ratio = report["collateral_ratio"]
        print(f"  intended FRAME_OFFSET fixes: {report['intended_frame_offset_fixes']}   "
              f"collateral crossings on labels that must not move: "
              f"{report['collateral_label_crossings']}"
              + (f"   ratio {ratio:.2f}" if ratio is not None else ""))
    return 0 if (report["collateral_ratio"] is not None
                 and report["collateral_ratio"] < 1.0) else 1


def _run_drift(args: argparse.Namespace) -> int:
    try:
        rows, undated = load_dump(args.dump)
    except OSError as exc:
        print(f"cannot read {args.dump}: {exc}", file=sys.stderr)
        return 2
    if undated and not args.allow_undated:
        return _refuse_undated_population(undated, len(rows), "pairs")
    if not rows:
        print(f"no time-stamped PAIR lines in {args.dump}", file=sys.stderr)
        return 2
    report = drift_report(group_sessions(rows), args.tail_ticks)
    if args.json:
        print(json.dumps({"undated_pairs_excluded": undated,
                          "undated_acknowledged": bool(undated and args.allow_undated),
                          "seats": report},
                         indent=2, sort_keys=True))
        return 0
    if undated:
        print("WARNING: population is truncated by undated pairs; these numbers are not the "
              "fleet.", file=sys.stderr)
    print(f"per-seat within-session frame drift (DESCRIPTIVE — not a controlled comparison; "
          f"use `score` for that).  undated={undated}")
    print(f"  {'seat':>6} {'sess':>5} {'pairs':>6} {'drift med':>10} {'drift p95':>10} "
          f"{'|d_e| med':>10} {'|d_e| p95':>10} {'tail':>7}")
    for row in report:
        drift = row["median_session_drift_ticks"]
        drift_p95 = row["p95_session_drift_ticks"]
        print(f"  {row['seat']:>6} {row['sessions']:>5} {row['pairs']:>6} "
              f"{'n/a' if drift is None else format(drift, '.1f') + 't':>10} "
              f"{'n/a' if drift_p95 is None else format(drift_p95, '.1f') + 't':>10} "
              f"{row['deployed_median_ticks']:>9.1f}t {row['deployed_p95_ticks']:>9.1f}t "
              f"{row['deployed_tail_rate'] * 100:>6.1f}%")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score a time-structured fill-delta basis model against its time-shuffle "
                    "null (#1095).")
    sub = parser.add_subparsers(dest="mode", required=True)

    score = sub.add_parser("score", help="score a --dump-pairs capture against the null.")
    score.add_argument("dump", help="path to a --dump-pairs capture ('-' for stdin).")
    _add_model_args(score)
    _add_undated_arg(score)
    score.add_argument("--draws", type=int, default=2000,
                       help="time-shuffle null draws. Default 2000.")
    score.add_argument("--alpha", type=float, default=0.05,
                       help="permutation p below which the candidate beats the null. "
                            "Default 0.05.")
    score.add_argument("--tail-ticks", type=float, default=DEFAULT_TAIL_TICKS,
                       help=f"tail-rate threshold in ticks. Default {DEFAULT_TAIL_TICKS} "
                            f"(the deployed band x fill_delta_tail_mult).")
    score.add_argument("--fitted-only", action="store_true", default=True,
                       help="score only the sessions the model actually fits differently from "
                            "the deployed median (the default).")
    score.add_argument("--all-sessions", dest="fitted_only", action="store_false",
                       help="score every session, fitted or not.")
    score.add_argument("--json", action="store_true", help="emit the verdict as JSON.")

    corpus = sub.add_parser("corpus", help="#1246's FP/FN guardrail on #1256's labeled corpus.")
    corpus.add_argument("corpus", help="path to scripts/__fixtures__/fidelity_corpus/*.jsonl")
    _add_model_args(corpus)
    _add_undated_arg(corpus)
    corpus.add_argument("--json", action="store_true", help="emit the verdict as JSON.")

    drift = sub.add_parser("drift", help="descriptive per-seat drift magnitude (no null).")
    drift.add_argument("dump", help="path to a --dump-pairs capture ('-' for stdin).")
    _add_undated_arg(drift)
    drift.add_argument("--tail-ticks", type=float, default=DEFAULT_TAIL_TICKS,
                       help=f"tail-rate threshold in ticks. Default {DEFAULT_TAIL_TICKS}.")
    drift.add_argument("--json", action="store_true", help="emit the report as JSON.")

    args = parser.parse_args(argv)
    if args.mode == "score":
        if args.draws < 1:
            print("--draws must be >= 1", file=sys.stderr)
            return 2
        return _run_score(args)
    if args.mode == "drift":
        return _run_drift(args)
    return _run_corpus(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
