#!/usr/bin/env python3
"""Score a candidate fill-delta `basis` split against its degrees-of-freedom null (#1525).

Why this exists
---------------
`execution_verify.accumulate_window` recovers one market-frame offset per session — the median
of `live_entry - bt_entry` over that session's pairs — and every fill-delta the fidelity gates
read is measured against it. A recurring class of proposal on epic #1095 is *"split the basis
by X"*: by trade direction (#1525), by contract-roll frame (#1523), by session half. Every such
split makes the measured deltas smaller, and that is not evidence that the split is real:

    fitting TWO medians to a session instead of ONE shrinks the residuals no matter what the
    split means, because it spends an extra degree of freedom on the same data.

#1525 was filed on a measured "-43% on the centre" from splitting by direction. Scored here
against a size-matched RANDOM split of the same sessions, the direction split lands squarely
inside the null (p = 0.92 at the production floor) — the entire centre gain was the extra
degree of freedom, not the direction. The tail is a different story and does survive.

So this is the control every basis-split proposal has to clear before it is believed, in the
same role `score_bracket_flip_exclusion.py` plays for the flip-exclusion lever. The null is
constructed to differ from the candidate in EXACTLY one respect — what the groups MEAN:

  * same sessions,
  * same number of groups per session,
  * same group SIZES per session (the random assignment is size-matched to the candidate's),
  * same small-N floor and same fail-closed fallback to the session-wide basis.

A candidate that cannot beat that null has demonstrated nothing about the market.

Input
-----
A `--dump-pairs` capture from `scripts/execution_verify.py`, e.g.

    engine/.venv/bin/python3 scripts/execution_verify.py \
        --include-failed --cross-seat-fills --dry-run --dump-pairs > pairs.txt

Only the `PAIR ` lines are read; everything else in the capture is ignored.

Exit status
-----------
0  the candidate beat the null at `--alpha` on at least one reported statistic
1  the candidate did not beat the null on any statistic (a degrees-of-freedom artifact)
2  usage / input error

Refs #1095, #1525, #1523, #1246.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from collections import defaultdict
from typing import Any, Callable, Iterable

# Keep this in step with execution_verify's own floor. Imported lazily (this script is run
# straight from a checkout with no package install) and defaulted if the import is unavailable.
try:  # pragma: no cover - trivial import shim
    sys.path.insert(0, __file__.rsplit("/", 1)[0])
    from execution_verify import DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS as _DEFAULT_FLOOR
except Exception:  # pragma: no cover
    _DEFAULT_FLOOR = 3


def parse_pair_lines(lines: Iterable[str]) -> list[dict[str, str]]:
    """Every `PAIR ` line in a --dump-pairs capture, as a flat key->str dict."""
    rows = []
    for line in lines:
        if not line.startswith("PAIR "):
            continue
        rows.append(dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv))
    return rows


def _bt_dir(row: dict[str, str]) -> float:
    """+1 long / -1 short, from the dump's own direction field."""
    return 1.0 if row.get("dir") == "L" else -1.0


def enrich(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Attach the per-row tick size, the direction sign, and the raw (basis input) entry diff.

    `tick_size` is not dumped, so it is recovered from the identity the dump itself satisfies:

        d_e = bt_dir * ((lv_e - basis) - bt_e) / tick_size

    A pair whose `d_e` rounded to zero in the dump cannot invert that, and a pair rounded near
    zero recovers a wildly wrong tick size, so both are repaired from the seat's median rather
    than trusted. Every seat trades ONE instrument here, so a seat-level median is exact for
    every well-conditioned row and the right repair for the rest.
    """
    out = []
    for row in rows:
        rec: dict[str, Any] = dict(row)
        try:
            rec["bt_dir"] = _bt_dir(row)
            rec["raw_diff"] = float(row["lv_e"]) - float(row["bt_e"])
            numerator = rec["bt_dir"] * (
                (float(row["lv_e"]) - float(row["basis"])) - float(row["bt_e"]))
            d_e = float(row["d_e"])
            rec["tick_size"] = abs(numerator / d_e) if d_e else None
        except (KeyError, ValueError, ZeroDivisionError):
            continue
        out.append(rec)

    by_seat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in out:
        by_seat[rec.get("seat", "")].append(rec)
    for recs in by_seat.values():
        known = [r["tick_size"] for r in recs if r["tick_size"]]
        seat_ts = statistics.median(known) if known else 1.0
        for rec in recs:
            ts = rec["tick_size"]
            # Reject a recovered tick size that disagrees with its own seat by >5%: it came from
            # a near-zero d_e and is numerically meaningless.
            if not ts or abs(ts - seat_ts) / seat_ts > 0.05:
                rec["tick_size"] = seat_ts
    return out


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[int(0.95 * (len(ordered) - 1))]


def score_split(sessions: dict[Any, list[dict[str, Any]]],
                label_of: Callable[[Any, int], str],
                floor: int) -> tuple[float, float, int]:
    """|entry delta| median and p95 under one grouping. Also returns the groups-used count.

    The floor and the fallback are applied HERE rather than by the caller so the candidate and
    every null draw are scored by identical rules — a floor applied to one and not the other
    would make the comparison meaningless in the candidate's favour.
    """
    deltas: list[float] = []
    groups_used = 0
    for key, pairs in sessions.items():
        session_basis = _median([p["raw_diff"] for p in pairs])
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for index, pair in enumerate(pairs):
            grouped[label_of(key, index)].append(pair)
        for members in grouped.values():
            if len(grouped) > 1 and len(members) >= floor:
                basis = _median([p["raw_diff"] for p in members])
                groups_used += 1
            else:
                basis = session_basis
            for pair in members:
                deltas.append(abs(
                    pair["bt_dir"] * ((float(pair["lv_e"]) - basis) - float(pair["bt_e"]))
                    / pair["tick_size"]))
    return _median(deltas), _p95(deltas), groups_used


def size_matched_null(sessions: dict[Any, list[dict[str, Any]]],
                      candidate: Callable[[Any, int], str],
                      seed: int) -> Callable[[Any, int], str]:
    """A random relabeling that preserves each session's candidate group SIZES exactly."""
    rng = random.Random(seed)
    assignment: dict[tuple[Any, int], str] = {}
    for key, pairs in sessions.items():
        labels = [candidate(key, index) for index in range(len(pairs))]
        shuffled = list(labels)
        rng.shuffle(shuffled)
        for index, label in enumerate(shuffled):
            assignment[(key, index)] = label
    return lambda key, index: assignment[(key, index)]


CANDIDATES: dict[str, Callable[[dict[Any, list[dict[str, Any]]]],
                               Callable[[Any, int], str]]] = {
    # #1525's proposal: split by the backtest direction of the trade.
    "direction": lambda sessions: (lambda key, index: sessions[key][index].get("dir", "?")),
    # #1523's other named candidate contaminant: a frame that shifts partway through a session
    # (a contract roll presents this way). Split at the session's median entry timestamp.
    "session_half": lambda sessions: _session_half_labeler(sessions),
}


def _session_half_labeler(sessions: dict[Any, list[dict[str, Any]]]):
    cut = {}
    for key, pairs in sessions.items():
        stamps = [float(p["bt_t"]) for p in pairs if p.get("bt_t") not in (None, "None")]
        cut[key] = _median(stamps) if stamps else 0.0
    def label(key, index):
        stamp = sessions[key][index].get("bt_t")
        try:
            return "early" if float(stamp) < cut[key] else "late"
        except (TypeError, ValueError):
            return "late"
    return label


def load_corpus(path: str) -> list[dict[str, Any]]:
    """#1256's labeled fidelity corpus, projected onto the fields a basis split touches."""
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            inputs = row.get("inputs") or {}
            timing = row.get("timing") or {}
            try:
                rows.append({
                    "seat": row["seat_id"],
                    "sess": row["session_date"],
                    "label": row["label"],
                    "dir": row["direction"],
                    # Optional on purpose: a basis SPLIT never reads the clock, so a corpus row
                    # with no timing must not be dropped here. `score_basis_drift_null` does
                    # read it, and drops (and counts) the rows that lack it itself.
                    "bt_t": timing.get("bt_t"),
                    "bt_dir": 1.0 if row.get("bt_dir") == 1 else -1.0,
                    "bt_e": float(inputs["bt_e"]),
                    "lv_e": float(inputs["lv_e"]),
                    "raw_diff": float(inputs["lv_e"]) - float(inputs["bt_e"]),
                    "tick_size": float(inputs["tick_size"]),
                    "band_ticks": float(inputs["band_ticks"]),
                })
            except (KeyError, TypeError, ValueError):
                continue
    return rows


def score_corpus(rows: list[dict[str, Any]], floor: int) -> dict[str, Any]:
    """Per-label band-crossings when the basis is re-derived per direction.

    #1246's standing guardrail: judge a gate change by FP/FN against the labeled set, never by
    how many seats graduated. Here that reads directly off the labels —

      FRAME_OFFSET     breach->pass  = the INTENDED correction (the frame really was unrecovered)
      GENUINE_SLIPPAGE breach->pass  = a FALSE NEGATIVE: real slippage the gate used to catch
      GENUINE_SLIPPAGE pass->breach  = a FALSE POSITIVE: a clean fill newly flagged

    A split worth enabling moves the first bucket and leaves the other two near zero.
    """
    sessions: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        sessions[(row["seat"], row["sess"])].append(row)

    crossings: dict[str, dict[str, int]] = defaultdict(lambda: {"breach_to_pass": 0,
                                                                "pass_to_breach": 0})
    per_label: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for pairs in sessions.values():
        session_basis = _median([p["raw_diff"] for p in pairs])
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for pair in pairs:
            grouped[pair["dir"]].append(pair)
        for members in grouped.values():
            if len(grouped) > 1 and len(members) >= floor:
                basis = _median([p["raw_diff"] for p in members])
            else:
                basis = session_basis
            for pair in members:
                before = abs(pair["bt_dir"] * ((pair["lv_e"] - session_basis) - pair["bt_e"])
                             / pair["tick_size"])
                after = abs(pair["bt_dir"] * ((pair["lv_e"] - basis) - pair["bt_e"])
                            / pair["tick_size"])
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
    collateral = sum(summary.get(label, {}).get(direction, 0)
                     for label in ("GENUINE_SLIPPAGE", "BRACKET_FLIP")
                     for direction in ("breach_to_pass", "pass_to_breach"))
    return {
        "floor": floor,
        "labels": summary,
        "intended_frame_offset_fixes": intended,
        "collateral_label_crossings": collateral,
        # The whole verdict in one number. Above 1.0 the split moves more pairs it must not
        # touch than pairs it exists to fix.
        "collateral_ratio": (collateral / intended) if intended else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score a fill-delta basis split against its degrees-of-freedom null (#1525).")
    parser.add_argument("dump", nargs="?",
                        help="path to a --dump-pairs capture ('-' for stdin)")
    parser.add_argument("--corpus",
                        help="score the per-direction basis against #1256's labeled fidelity "
                             "corpus instead of a dump (#1246's FP/FN guardrail): reports, per "
                             "label, how many pairs the split moves across the band. Path to "
                             "scripts/__fixtures__/fidelity_corpus/*.jsonl.")
    parser.add_argument("--candidate", choices=sorted(CANDIDATES), default="direction",
                        help="which split to score. Default: direction (#1525).")
    parser.add_argument("--floor", type=int, default=_DEFAULT_FLOOR,
                        help="min pairs a group needs before it may carry its own basis; below "
                             "it the group falls back to the session-wide basis. Applied "
                             f"identically to candidate and null. Default {_DEFAULT_FLOOR}.")
    parser.add_argument("--draws", type=int, default=2000,
                        help="size-matched random null draws. Default 2000.")
    parser.add_argument("--alpha", type=float, default=0.05,
                        help="permutation p-value below which the candidate beats the null. "
                             "Default 0.05.")
    parser.add_argument("--mixed-only", action="store_true", default=True,
                        help="score only sessions the candidate actually splits (the default; a "
                             "session the candidate leaves whole is scored identically by both "
                             "arms and only dilutes the comparison).")
    parser.add_argument("--all-sessions", dest="mixed_only", action="store_false",
                        help="score every session, split or not.")
    parser.add_argument("--json", action="store_true", help="emit the verdict as JSON.")
    args = parser.parse_args(argv)

    if args.draws < 1:
        print("--draws must be >= 1", file=sys.stderr)
        return 2

    if args.corpus:
        try:
            rows = load_corpus(args.corpus)
        except OSError as exc:
            print(f"cannot read {args.corpus}: {exc}", file=sys.stderr)
            return 2
        if not rows:
            print(f"no usable labeled rows in {args.corpus}", file=sys.stderr)
            return 2
        report = score_corpus(rows, args.floor)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"labeled-corpus FP/FN — floor={args.floor}, {len(rows)} labeled pairs")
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
        # A split that churns more labeled pairs than it fixes has failed #1246's guardrail.
        return 0 if (report["collateral_ratio"] is not None
                     and report["collateral_ratio"] < 1.0) else 1

    if not args.dump:
        print("a dump path (or --corpus) is required", file=sys.stderr)
        return 2
    try:
        stream = sys.stdin if args.dump == "-" else open(args.dump, encoding="utf-8")
        with stream:
            rows = enrich(parse_pair_lines(stream))
    except OSError as exc:
        print(f"cannot read {args.dump}: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print(f"no PAIR lines in {args.dump} — was --dump-pairs passed?", file=sys.stderr)
        return 2

    # A "session" for basis purposes is one seat's own trading session: accumulate_window
    # derives one basis per session per seat, so the grouping key must carry both.
    sessions: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for rec in rows:
        sessions[(rec.get("seat"), rec.get("sess"))].append(rec)
    sessions = dict(sessions)

    candidate = CANDIDATES[args.candidate](sessions)
    if args.mixed_only:
        sessions = {k: v for k, v in sessions.items()
                    if len({candidate(k, i) for i in range(len(v))}) > 1}
        if not sessions:
            print(f"candidate '{args.candidate}' splits no session in this dump", file=sys.stderr)
            return 2
        candidate = CANDIDATES[args.candidate](sessions)

    obs_median, obs_p95, groups_used = score_split(sessions, candidate, args.floor)
    baseline_median, baseline_p95, _ = score_split(sessions, lambda k, i: "all", args.floor)

    null_medians, null_p95s = [], []
    for draw in range(args.draws):
        null_median, null_p95, _ = score_split(
            sessions, size_matched_null(sessions, candidate, draw), args.floor)
        null_medians.append(null_median)
        null_p95s.append(null_p95)

    def pvalue(observed: float, null: list[float]) -> float:
        # One-sided: how often does a MEANINGLESS split do at least as well as the candidate?
        return sum(1 for value in null if value <= observed) / len(null)

    p_median = pvalue(obs_median, null_medians)
    p_p95 = pvalue(obs_p95, null_p95s)
    beats = {"median": p_median < args.alpha, "p95": p_p95 < args.alpha}

    verdict = {
        "candidate": args.candidate,
        "floor": args.floor,
        "draws": args.draws,
        "alpha": args.alpha,
        "sessions_scored": len(sessions),
        "pairs_scored": sum(len(v) for v in sessions.values()),
        "groups_using_own_basis": groups_used,
        "session_wide_median_ticks": baseline_median,
        "session_wide_p95_ticks": baseline_p95,
        "candidate_median_ticks": obs_median,
        "candidate_p95_ticks": obs_p95,
        "null_median_mean_ticks": statistics.mean(null_medians),
        "null_p95_mean_ticks": statistics.mean(null_p95s),
        "p_median": p_median,
        "p_p95": p_p95,
        "beats_null_median": beats["median"],
        "beats_null_p95": beats["p95"],
        "beats_null": any(beats.values()),
    }

    if args.json:
        print(json.dumps(verdict, indent=2, sort_keys=True))
    else:
        print(f"basis-split null model — candidate={args.candidate} floor={args.floor} "
              f"draws={args.draws}")
        print(f"  scored: {verdict['sessions_scored']} sessions / "
              f"{verdict['pairs_scored']} pairs, "
              f"{groups_used} groups carried their own basis")
        print(f"  session-wide (deployed) : median={baseline_median:7.2f}t  p95={baseline_p95:8.2f}t")
        print(f"  candidate split         : median={obs_median:7.2f}t  p95={obs_p95:8.2f}t")
        print(f"  size-matched random null: median={statistics.mean(null_medians):7.2f}t  "
              f"p95={statistics.mean(null_p95s):8.2f}t")
        print(f"  permutation p           : median p={p_median:.4f}  p95 p={p_p95:.4f}  "
              f"(alpha={args.alpha})")
        for stat, won in beats.items():
            print(f"  {stat:>6}: {'BEATS the null — real structure' if won else
                                 'INDISTINGUISHABLE from a random split — degrees-of-freedom artifact'}")
    return 0 if verdict["beats_null"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
