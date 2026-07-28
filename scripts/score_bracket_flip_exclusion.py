#!/usr/bin/env python3
"""Score the flip-ONLY exclusion counterfactual against #1256's labeled corpus (#1248).

`execution_verify.py --bracket-flip-exclusion` removes ONLY `BRACKET_FLIP` pairs from the
fill-delta arrays. `calibrate_fidelity_gate.py`'s default `EXPLANATORY_LABELS` counterfactual
removes `BRACKET_FLIP`, `FRAME_OFFSET`, AND `MIS_PAIRED` together (#1257's FP definition).
Those are different questions -- a seat's `FRAME_OFFSET`/`MIS_PAIRED` pairs stay IN the
population under a flip-only exclusion and can re-weight its p95 tail differently than the
combined removal does. Turning `--bracket-flip-exclusion` on by default is a claim about the
flip-only counterfactual specifically; scoring only the combined one does not support it.

This is the "score that counterfactual before setting a threshold here or turning the
exclusion on" prerequisite `execution_verify.py` names inline at the asymmetry gate (#1248).
Also reports the flip-direction asymmetry distribution the same labeled corpus carries, since
`DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX` needs the same evidence standard (#1248 AC3: "justified
from the labeled set rather than invented").

The corpus checked in at `scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl`
predates the MIS_PAIRED label (#1285) -- it was frozen by #1256/#1257 and is left untouched
here (other tests assert its exact byte-for-byte counts). This script reclassifies every row
in memory with the CURRENT classifier before scoring, using `label_fidelity_pairs`'s own
`--relabel-corpus` code path (not a re-derivation) so it can never silently drift from what
`--relabel-corpus` would produce on disk.

Read-only. Writes only the report file it is told to write. No DB, no persistence.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from calibrate_fidelity_gate import (  # noqa: E402
    BRACKET_FLIP,
    EXPLANATORY_LABELS,
    DEFAULT_MAX_FP,
    DEFAULT_MAX_FN,
    DEFAULT_MIN_COHORT_SEATS,
    DEFAULT_MAX_FILL_DELTA_TICKS,
    DEFAULT_FILL_DELTA_TAIL_MULT,
    DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
    calibrate,
    load_corpus,
    load_actual_verdicts,
)
from label_fidelity_pairs import (  # noqa: E402
    DEFAULT_BAND_TICKS,
    DEFAULT_LEG_TOLERANCE_TICKS,
    DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
    _relabel_corpus_row,
)

SCHEMA_VERSION = "bracket-flip-exclusion-counterfactual/v1"

#: The flip-only counterfactual: what `--bracket-flip-exclusion` actually removes in production.
FLIP_ONLY_LABELS = (BRACKET_FLIP,)

#: execution_verify.py's own default -- a flip count below this floor means the asymmetry
#: ratio for that seat is not evidence (a 2-flip seat split 2-0 is not a signal).
DEFAULT_ASYMMETRY_MIN_FLIPS = 10


def relabel_with_current_classifier(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reclassify every corpus row with the classifier module as it exists TODAY.

    Delegates to `label_fidelity_pairs._relabel_corpus_row` -- the exact function
    `--relabel-corpus` calls per row -- so this can never re-derive the label differently
    than the on-disk relabeling tool would.
    """
    out = []
    for line_no, row in enumerate(rows, start=1):
        relabeled, _missing = _relabel_corpus_row(
            row, line_no, DEFAULT_BAND_TICKS, DEFAULT_LEG_TOLERANCE_TICKS,
            DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
        )
        out.append(relabeled)
    return out


def flip_direction_stats(
    rows: list[dict[str, Any]], *, min_flips: int = DEFAULT_ASYMMETRY_MIN_FLIPS,
) -> dict[str, Any]:
    """Fleet and per-seat BRACKET_FLIP direction split, straight from the corpus.

    A pair's `classification.bt_leg`/`live_leg` records which bracket end each side
    resolved to (#1255) -- this is the same signature `execution_verify.py`'s
    `bracket_flip_bt_tp_live_sl` / `bracket_flip_bt_sl_live_tp` counters accumulate at
    runtime, read here from the frozen corpus instead of a live re-score.
    """
    fleet: Counter[str] = Counter()
    per_seat: dict[int, Counter[str]] = defaultdict(Counter)
    for row in rows:
        if row.get("label") != BRACKET_FLIP:
            continue
        classification = row.get("classification") or {}
        bt_leg, live_leg = classification.get("bt_leg"), classification.get("live_leg")
        key = f"{bt_leg}->{live_leg}"
        fleet[key] += 1
        seat = row.get("seat_id")
        if seat is not None:
            per_seat[int(seat)][key] += 1

    def _skew(counter: Counter[str]) -> dict[str, Any]:
        tp_sl = counter.get("TP->SL", 0)
        sl_tp = counter.get("SL->TP", 0)
        other = sum(v for k, v in counter.items() if k not in ("TP->SL", "SL->TP"))
        total = tp_sl + sl_tp
        return {
            "bt_tp_live_sl": tp_sl,
            "bt_sl_live_tp": sl_tp,
            "other_direction_pairs": other,
            "flips": tp_sl + sl_tp + other,
            "skew": (max(tp_sl, sl_tp) / total) if total else None,
        }

    per_seat_out = {str(seat): _skew(counter) for seat, counter in sorted(per_seat.items())}
    clears_min_flips = {
        seat: stats for seat, stats in per_seat_out.items() if stats["flips"] >= min_flips
    }

    return {
        "min_flips_floor": min_flips,
        "fleet": _skew(fleet),
        "per_seat": per_seat_out,
        "seats_clearing_min_flips_floor": clears_min_flips,
    }


def _run_calibration(
    rows: list[dict[str, Any]], verdicts: dict[int, str], *, explanatory_labels: tuple[str, ...],
    corpus_id: str, model_id: str | None, max_fp: float, max_fn: float, min_cohort_seats: int,
    max_fill_delta_ticks: float, tail_mult: float, tail_min_matched: int,
) -> dict[str, Any]:
    return calibrate(
        rows, verdicts, max_fill_delta_ticks=max_fill_delta_ticks, tail_mult=tail_mult,
        tail_min_matched=tail_min_matched, max_fp=max_fp, max_fn=max_fn,
        min_cohort_seats=min_cohort_seats, model_id=model_id, corpus_id=corpus_id,
        explanatory_labels=explanatory_labels,
    )


def build_report(
    rows: list[dict[str, Any]], verdicts: dict[int, str], *, corpus_id: str,
    model_id: str | None = None, max_fp: float = DEFAULT_MAX_FP, max_fn: float = DEFAULT_MAX_FN,
    min_cohort_seats: int = DEFAULT_MIN_COHORT_SEATS,
    max_fill_delta_ticks: float = DEFAULT_MAX_FILL_DELTA_TICKS,
    tail_mult: float = DEFAULT_FILL_DELTA_TAIL_MULT,
    tail_min_matched: int = DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
    asymmetry_min_flips: int = DEFAULT_ASYMMETRY_MIN_FLIPS,
) -> dict[str, Any]:
    kwargs = dict(
        corpus_id=corpus_id, model_id=model_id, max_fp=max_fp, max_fn=max_fn,
        min_cohort_seats=min_cohort_seats, max_fill_delta_ticks=max_fill_delta_ticks,
        tail_mult=tail_mult, tail_min_matched=tail_min_matched,
    )
    combined = _run_calibration(rows, verdicts, explanatory_labels=EXPLANATORY_LABELS, **kwargs)
    flip_only = _run_calibration(rows, verdicts, explanatory_labels=FLIP_ONLY_LABELS, **kwargs)

    combined_fp = combined["report"]["false_positives"]
    flip_only_fp = flip_only["report"]["false_positives"]
    combined_fp_seats = set(combined_fp["seats"])
    flip_only_fp_seats = set(flip_only_fp["seats"])

    direction = flip_direction_stats(rows, min_flips=asymmetry_min_flips)

    # A corpus carrying NO flips at all yields a flip-only FP rate of 0.0 -- removing zero
    # pairs cannot clear a seat -- which sails through the SLO and would recommend turning a
    # money-path exclusion ON with literally zero evidence about that exclusion. That is a
    # vacuous truth, and it is the exact shape of the failure this epic exists to prevent:
    # "a change that graduates seats without moving FP/FN is a threshold weakening wearing a
    # bug fix's clothes". Require the corpus to actually CONTAIN flips before the rate means
    # anything, the same small-N discipline as the #1178 tail floor and the asymmetry gate's
    # own min-flips floor.
    total_flips = direction["fleet"]["flips"]
    has_flip_evidence = total_flips > 0
    exclusion_supported = (
        has_flip_evidence
        and flip_only_fp["rate"] is not None
        and flip_only_fp["rate"] <= max_fp
        and flip_only["report"]["cohort"]["seats"] >= min_cohort_seats
    )
    if not has_flip_evidence:
        exclusion_reason = (
            "corpus contains ZERO BRACKET_FLIP pairs, so the flip-only false_positive_rate "
            f"({flip_only_fp['rate']}) is vacuous -- removing no pairs cannot clear a seat. "
            "This is an absence of evidence, NOT evidence the exclusion is safe; leave "
            "--bracket-flip-exclusion off by default and re-score against a corpus that "
            "actually contains flips")
    elif not exclusion_supported:
        exclusion_reason = (
            f"flip-only false_positive_rate {flip_only_fp['rate']} exceeds the {max_fp} SLO "
            f"({flip_only_fp['numerator']}/{flip_only_fp['denominator']}) over {total_flips} "
            "labeled flip(s); leave --bracket-flip-exclusion off by default")
    else:
        exclusion_reason = (
            f"flip-only false_positive_rate {flip_only_fp['rate']} is within the {max_fp} SLO "
            f"({flip_only_fp['numerator']}/{flip_only_fp['denominator']}) over {total_flips} "
            "labeled flip(s)")

    seats_clearing_floor = direction["seats_clearing_min_flips_floor"]
    threshold_supported = len(seats_clearing_floor) >= 2 and any(
        stats["skew"] is not None and stats["skew"] >= 0.8 for stats in seats_clearing_floor.values()
    ) and any(
        stats["skew"] is not None and stats["skew"] < 0.8 for stats in seats_clearing_floor.values()
    )
    # NOTE the asymmetry recommendation is deliberately BINARY: "is a threshold calibratable
    # at all?", never a proposed number. Choosing the value needs a decision about how much
    # one-sidedness is tolerable, weighed against the labeled cases -- that is a separate
    # judgement, not an arithmetic consequence of this corpus. So `bracket_flip_asymmetry_max`
    # below stays None in BOTH branches, and the supported-branch reason says so explicitly
    # rather than implying a number was computed and withheld.
    threshold_reason = (
        f"only {len(seats_clearing_floor)} seat(s) clear the "
        f"{asymmetry_min_flips}-flip floor ({sorted(seats_clearing_floor)}); no positive "
        "(one-sided) example exists in the corpus to calibrate a threshold against -- "
        "leave DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX at None"
        if not threshold_supported else
        f"{len(seats_clearing_floor)} seat(s) clear the {asymmetry_min_flips}-flip floor "
        "and span both symmetric and one-sided skew -- a threshold is now CALIBRATABLE. This "
        "script does not pick the value: that requires deciding how much one-sidedness is "
        "tolerable against the labeled cases, which is a judgement call, not arithmetic. "
        "Read per_seat skew in flip_direction and set DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX "
        "deliberately"
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "corpus_id": corpus_id,
        "cohort": combined["report"]["cohort"],
        "combined_counterfactual": {
            "explanatory_labels": list(EXPLANATORY_LABELS),
            "false_positives": combined_fp,
            "false_negatives": combined["report"]["false_negatives"],
            "calibration_state": combined["calibration_state"],
        },
        "flip_only_counterfactual": {
            "explanatory_labels": list(FLIP_ONLY_LABELS),
            "false_positives": flip_only_fp,
            "false_negatives": flip_only["report"]["false_negatives"],
            "calibration_state": flip_only["calibration_state"],
        },
        "counterfactual_disagreement": {
            "cleared_by_combined_only": sorted(combined_fp_seats - flip_only_fp_seats),
            "cleared_by_flip_only_only": sorted(flip_only_fp_seats - combined_fp_seats),
            "cleared_by_both": sorted(combined_fp_seats & flip_only_fp_seats),
            "note": "seats in 'cleared_by_combined_only' still fail once ONLY flip pairs are "
                    "removed -- their FRAME_OFFSET/MIS_PAIRED pairs are load-bearing for the "
                    "breach and --bracket-flip-exclusion alone would not clear them.",
        },
        "flip_direction": direction,
        "recommendation": {
            "bracket_flip_exclusion_default": exclusion_supported,
            "bracket_flip_exclusion_reason": exclusion_reason,
            "bracket_flip_asymmetry_max": None,
            "bracket_flip_asymmetry_reason": threshold_reason,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", help="labeled corpus JSONL from #1256")
    parser.add_argument("--verdicts-json",
                        help="offline map {\"<seat_id>\": \"exec_failed\"|\"execution_verified\"}")
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"),
                        help="read actual verdicts (only used without --verdicts-json)")
    parser.add_argument("--corpus-id", help="identifier for the corpus vintage")
    parser.add_argument("--model-id", help="scorer version, e.g. execution_verify@<sha>")
    parser.add_argument("--report-json", help="write the full report here")
    parser.add_argument("--max-fp", type=float, default=DEFAULT_MAX_FP)
    parser.add_argument("--max-fn", type=float, default=DEFAULT_MAX_FN)
    parser.add_argument("--min-cohort-seats", type=int, default=DEFAULT_MIN_COHORT_SEATS)
    parser.add_argument("--asymmetry-min-flips", type=int, default=DEFAULT_ASYMMETRY_MIN_FLIPS)
    args = parser.parse_args(argv)

    try:
        raw_rows = load_corpus(args.corpus)
        rows = relabel_with_current_classifier(raw_rows)
        seat_ids = sorted({int(r["seat_id"]) for r in rows if r.get("seat_id") is not None})

        if args.verdicts_json:
            with open(args.verdicts_json, encoding="utf-8") as fh:
                verdicts = {int(k): str(v) for k, v in json.load(fh).items()}
        elif args.database_url:
            verdicts = load_actual_verdicts(args.database_url, seat_ids)
        else:
            raise RuntimeError("need --verdicts-json or --database-url to read actual verdicts")

        missing = [s for s in seat_ids if s not in verdicts]
        if missing:
            raise RuntimeError(f"no actual verdict for seat(s) {missing}")

        report = build_report(
            rows, verdicts, corpus_id=args.corpus_id or os.path.basename(args.corpus),
            model_id=args.model_id, max_fp=args.max_fp, max_fn=args.max_fn,
            min_cohort_seats=args.min_cohort_seats, asymmetry_min_flips=args.asymmetry_min_flips,
        )

        print("BRACKET_FLIP_EXCLUSION_COUNTERFACTUAL")
        cfp = report["combined_counterfactual"]["false_positives"]
        ffp = report["flip_only_counterfactual"]["false_positives"]
        print(f"combined_fp_rate={cfp['rate']} ({cfp['numerator']}/{cfp['denominator']}) "
              f"seats={cfp['seats']}")
        print(f"flip_only_fp_rate={ffp['rate']} ({ffp['numerator']}/{ffp['denominator']}) "
              f"seats={ffp['seats']}")
        disagreement = report["counterfactual_disagreement"]
        print(f"disagreement: combined_only={disagreement['cleared_by_combined_only']} "
              f"flip_only_only={disagreement['cleared_by_flip_only_only']}")
        fleet = report["flip_direction"]["fleet"]
        print(f"fleet_flip_direction: TP->SL={fleet['bt_tp_live_sl']} "
              f"SL->TP={fleet['bt_sl_live_tp']} skew={fleet['skew']}")
        print(f"seats_clearing_min_flips_floor="
              f"{sorted(report['flip_direction']['seats_clearing_min_flips_floor'])}")
        rec = report["recommendation"]
        print(f"bracket_flip_exclusion_default={rec['bracket_flip_exclusion_default']}")
        print(f"  reason={rec['bracket_flip_exclusion_reason']}")
        print(f"bracket_flip_asymmetry_max={rec['bracket_flip_asymmetry_max']}")
        print(f"  reason={rec['bracket_flip_asymmetry_reason']}")

        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2, sort_keys=True)
                fh.write("\n")
            print(f"report_written={args.report_json}")

        return 0
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
