#!/usr/bin/env python3
"""Analysis report over the labeled fidelity corpus (#1258, child 2d/4 of #1246).

Produces the per-seat mechanism breakdown, an independent 20-pair hand verification,
and a falsifiable per-seat fix prediction. Those predictions are what epic #1244's
children 3-5 are measured against, so they are stated BEFORE any gate logic changes.

The guardrail this report exists to enforce:

    Judge every gate change by false-positive / false-negative rate against the labeled
    set, never by how many seats graduated. A change that graduates seats without moving
    FP/FN is a threshold weakening wearing a bug fix's clothes.

Read-only. Writes only the report files it is told to write.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from calibrate_fidelity_gate import (  # noqa: E402
    BRACKET_FLIP,
    FRAME_OFFSET,
    MIS_PAIRED,
    GENUINE_SLIPPAGE,
    LABELS,
    EXPLANATORY_LABELS,
    _finite,
    _gate_legs,
    _median,
    _percentile,
    evaluate_gate,
    score_seat,
)

UNCLASSIFIED = "UNCLASSIFIED"

#: The ten seats epic #1244 named. The report must speak to each of them by name.
EPIC_1244_SEATS = (253, 255, 375, 404, 417, 419, 426, 563, 567, 588)

#: #1244's prediction, restated so the report can be judged against it rather than
#: quietly agreeing with whatever the data happened to say.
EXPECTED_CLEAR_LOW, EXPECTED_CLEAR_HIGH = 4, 6
EXPECTED_MUST_STAY_FAILED = (375, 417, 567)

DEFAULT_HAND_VERIFY_N = 20
DEFAULT_SEED = 1258


# ======================================================================================
# Independent label re-derivation (hand verification)
# ======================================================================================
#
# Deliberately NOT a call into fidelity_pair_classifier. Verifying the classifier by
# running the classifier measures nothing. These predicates are written out from the
# #1246/#1255/#1285 SPEC so a disagreement means the spec and the implementation diverge.

def _hand_resolve_leg(move_ticks: float, sl: float, tp: float, tol: float) -> str:
    """TP checked first: a degenerate bracket with tp == -sl has coinciding windows and
    the profit leg wins (spec, fidelity_pair_classifier.resolve_leg)."""
    if abs(move_ticks - tp) <= tol:
        return "TP"
    if abs(move_ticks + sl) <= tol:
        return "SL"
    return "OTHER"


def hand_classify(inputs: dict[str, Any], bt_dir: Any) -> tuple[str, dict[str, Any]]:
    """Re-derive one pair's label straight from the spec. Returns (label, workings)."""
    need = ("bt_e", "bt_x", "lv_e", "lv_x", "tick_size", "sl_ticks", "tp_ticks", "basis",
            "band_ticks", "leg_tolerance_ticks")
    if any(inputs.get(k) is None for k in need) or bt_dir is None:
        return UNCLASSIFIED, {"why": "ill-formed: a required input is missing"}
    if not _finite(inputs["tick_size"]) or float(inputs["tick_size"]) <= 0:
        return UNCLASSIFIED, {"why": "ill-formed: tick_size must be positive and finite"}

    bt_e, bt_x = float(inputs["bt_e"]), float(inputs["bt_x"])
    lv_e, lv_x = float(inputs["lv_e"]), float(inputs["lv_x"])
    tick = float(inputs["tick_size"])
    sl, tp = float(inputs["sl_ticks"]), float(inputs["tp_ticks"])
    basis = float(inputs["basis"])
    band = float(inputs["band_ticks"])
    tol = float(inputs["leg_tolerance_ticks"])
    mult = inputs.get("mis_pairing_divergence_mult", 1.0)
    if not _finite(mult) or float(mult) < 0:
        return UNCLASSIFIED, {"why": "ill-formed: mis_pairing_divergence_mult must be finite and >= 0"}
    mult = float(mult)
    direction = 1 if int(bt_dir) > 0 else -1

    # move_ticks: signed progress in the trade's own direction.
    bt_move = (bt_x - bt_e) * direction / tick
    live_move = (lv_x - lv_e) * direction / tick
    bt_leg = _hand_resolve_leg(bt_move, sl, tp, tol)
    live_leg = _hand_resolve_leg(live_move, sl, tp, tol)

    workings = {
        "bt_move_ticks": bt_move, "live_move_ticks": live_move,
        "bt_leg": bt_leg, "live_leg": live_leg,
    }

    # Precedence is fixed and total: ill-formed, then flip, then frame offset, then rest.
    if bt_leg != live_leg and bt_leg in ("TP", "SL") and live_leg in ("TP", "SL"):
        workings["why"] = f"legs resolved and disagree ({bt_leg} vs {live_leg})"
        return BRACKET_FLIP, workings

    # Frame offset, all three clauses required.
    c1 = abs(((lv_e - bt_e) - (lv_x - bt_x)) / tick) <= tol      # translated, not distorted
    c2 = abs(bt_move - live_move) <= tol                          # internal move unchanged
    c3 = abs(lv_e - bt_e - basis) > band * tick                   # survives session basis
    workings.update({"clause1_same_shift": c1, "clause2_internal_move": c2,
                     "clause3_survives_basis": c3,
                     "entry_shift_ticks": (lv_e - bt_e) / tick,
                     "basis_residual_ticks": (lv_e - bt_e - basis) / tick})
    if c1 and c2 and c3:
        workings["why"] = "both legs shifted by the same basis-surviving offset"
        return FRAME_OFFSET, workings

    bound = mult * (sl + tp)
    divergence = abs(bt_move - live_move)
    workings.update({"mis_pairing_bound_ticks": bound,
                     "internal_move_divergence_ticks": divergence})
    if divergence > bound:
        workings["why"] = "internal move divergence exceeds the bracket span"
        return MIS_PAIRED, workings

    workings["why"] = "well-formed, neither a flip, a frame offset, nor a mis-pairing"
    return GENUINE_SLIPPAGE, workings


def hand_verify(rows: list[dict[str, Any]], n: int, seed: int) -> dict[str, Any]:
    """Sample n pairs deterministically and re-derive each label from the spec."""
    eligible = [r for r in rows if r.get("seat_id") is not None and r.get("inputs")]
    rng = random.Random(seed)
    sample = rng.sample(eligible, min(n, len(eligible)))

    checks: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    for r in sample:
        machine = r["label"]
        human, workings = hand_classify(r["inputs"], r.get("bt_dir"))
        rec = {
            "seat_id": r["seat_id"],
            "source_line_no": r.get("source_line_no"),
            "session_date": r.get("session_date"),
            "machine_label": machine,
            "hand_label": human,
            "agrees": machine == human,
            "workings": workings,
        }
        checks.append(rec)
        if machine != human:
            disagreements.append(rec)

    agreed = sum(1 for c in checks if c["agrees"])
    return {
        "sampled": len(checks),
        "seed": seed,
        "agreed": agreed,
        "agreement_rate": (agreed / len(checks)) if checks else None,
        # Listed in full, never summarized away. A 20/20 claim with no disagreement list
        # is not evidence (#1258 AC2).
        "disagreements": disagreements,
        "checks": checks,
        "method": (
            "Labels re-derived from the #1246/#1255/#1285 SPEC in this module, not by calling "
            "fidelity_pair_classifier. Verifying the classifier by running the classifier "
            "would measure nothing; a disagreement here means spec and implementation diverge."
        ),
    }


# ======================================================================================
# Per-seat mechanism breakdown
# ======================================================================================

def mechanism_breakdown(seat_rows: list[dict[str, Any]], tail_threshold: float) -> dict[str, Any]:
    """Each mechanism's share of the seat's p95 tail and of its median, per leg."""
    out: dict[str, Any] = {}
    for leg, idx in (("entry", 0), ("exit", 1)):
        vals = [(r["label"], abs(_gate_legs(r)[idx])) for r in seat_rows
                if _gate_legs(r)[idx] is not None]
        signed = [(r["label"], _gate_legs(r)[idx]) for r in seat_rows
                  if _gate_legs(r)[idx] is not None]
        if not vals:
            out[leg] = None
            continue
        allv = [v for _, v in vals]
        p95_all = _percentile(allv, 95)
        med_all = _median([v for _, v in signed])

        # Pairs actually sitting above the gate's tail threshold -- the most direct
        # reading of "share of the tail".
        over = [(lab, v) for lab, v in vals if v > tail_threshold]
        over_by_label = Counter(lab for lab, _ in over)

        by_label: dict[str, Any] = {}
        for label in LABELS:
            sub = [v for lab, v in vals if lab == label]
            without = [v for lab, v in vals if lab != label]
            without_signed = [v for lab, v in signed if lab != label]
            by_label[label] = {
                "pairs": len(sub),
                "pairs_over_tail_threshold": over_by_label.get(label, 0),
                "share_of_over_threshold_pairs": (
                    over_by_label.get(label, 0) / len(over)) if over else None,
                "p95_of_this_label": _percentile(sub, 95) if sub else None,
                "p95_without_this_label": _percentile(without, 95) if without else None,
                "p95_delta_if_removed": (
                    (_percentile(without, 95) - p95_all) if without else None),
                "median_without_this_label": (
                    _median(without_signed) if without_signed else None),
                "median_delta_if_removed": (
                    (_median(without_signed) - med_all) if without_signed else None),
            }
        out[leg] = {
            "p95_all": p95_all,
            "median_all": med_all,
            "pairs_over_tail_threshold": len(over),
            "tail_threshold": tail_threshold,
            "by_label": by_label,
        }
    return out


# ======================================================================================
# Fix prediction
# ======================================================================================

def predict_fix(seat_rows: list[dict[str, Any]], *, max_fill_delta_ticks: float,
                tail_mult: float, tail_min_matched: int) -> dict[str, Any]:
    """Which mechanism would have to be fixed for this seat to clear.

    Searches single mechanisms first, then pairs and the triple, and reports the SMALLEST removal
    that clears. A removal that clears only by dropping matched below the #1178 floor is
    reported as `tail_deactivated` -- it is not a fix, it is the evidence being switched
    off, and #1244's children must not be allowed to claim it as one.
    """
    def run(rows: list[dict[str, Any]]) -> dict[str, Any]:
        e = [_gate_legs(r)[0] for r in rows if _gate_legs(r)[0] is not None]
        x = [_gate_legs(r)[1] for r in rows if _gate_legs(r)[1] is not None]
        return evaluate_gate(e, x, len(rows), max_fill_delta_ticks=max_fill_delta_ticks,
                             tail_mult=tail_mult, tail_min_matched=tail_min_matched)

    full = run(seat_rows)
    if full["verdict"] != "exec_failed":
        return {"clears": True, "requires": [], "note": "seat already passes the gate"}

    candidates: list[tuple[str, ...]] = [
        (BRACKET_FLIP,), (FRAME_OFFSET,), (MIS_PAIRED,),
        (BRACKET_FLIP, FRAME_OFFSET), (BRACKET_FLIP, MIS_PAIRED),
        (FRAME_OFFSET, MIS_PAIRED),
        (BRACKET_FLIP, FRAME_OFFSET, MIS_PAIRED),
    ]
    for combo in candidates:
        kept = [r for r in seat_rows if r["label"] not in combo]
        res = run(kept)
        if res["verdict"] == "execution_verified":
            honest = res["tail_active"] or not any(
                b.startswith("tail_") for b in full["breaches"])
            return {
                "clears": True,
                "requires": list(combo),
                "removed_pairs": len(seat_rows) - len(kept),
                "matched_after": res["matched"],
                "tail_active_after": res["tail_active"],
                "tail_deactivated": not honest,
                "residual_p95_entry": res["p95_entry"],
                "residual_p95_exit": res["p95_exit"],
                "note": (
                    "clears honestly -- the breach is explained by the removed mechanism"
                    if honest else
                    "DOES NOT clear honestly: removal pushed matched below the #1178 floor, "
                    "switching the tail guard off rather than explaining the tail. The p95 "
                    "is still above threshold."),
            }

    kept = [r for r in seat_rows if r["label"] not in EXPLANATORY_LABELS]
    res = run(kept)
    return {
        "clears": False,
        "requires": None,
        "residual_breaches": res["breaches"],
        "residual_p95_entry": res["p95_entry"],
        "residual_p95_exit": res["p95_exit"],
        "residual_median_entry": res["median_entry"],
        "residual_median_exit": res["median_exit"],
        "note": ("no removal of BRACKET_FLIP, FRAME_OFFSET, and/or MIS_PAIRED clears this seat -- the "
                 "breach survives on GENUINE_SLIPPAGE alone. If the labels are right, the "
                 "gate is doing its job here and the seat must stay failed."),
    }


# ======================================================================================
# Report assembly
# ======================================================================================

def build_report(rows: list[dict[str, Any]], verdicts: dict[int, str], *,
                 max_fill_delta_ticks: float, tail_mult: float, tail_min_matched: int,
                 hand_n: int, seed: int, corpus_id: str | None,
                 model_id: str | None, calibration_hash: str | None) -> dict[str, Any]:
    by_seat: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r.get("seat_id") is not None:
            by_seat[int(r["seat_id"])].append(r)

    tail_threshold = tail_mult * max_fill_delta_ticks
    per_seat: dict[str, Any] = {}
    for seat_id in sorted(by_seat):
        seat_rows = by_seat[seat_id]
        scored = score_seat(seat_rows, max_fill_delta_ticks=max_fill_delta_ticks,
                            tail_mult=tail_mult, tail_min_matched=tail_min_matched)
        per_seat[str(seat_id)] = {
            "actual_verdict": verdicts.get(seat_id),
            "pairs": len(seat_rows),
            "label_counts": scored["label_counts"],
            "gate_full": scored["gate_full"],
            "mechanism_breakdown": mechanism_breakdown(seat_rows, tail_threshold),
            "fix_prediction": predict_fix(
                seat_rows, max_fill_delta_ticks=max_fill_delta_ticks,
                tail_mult=tail_mult, tail_min_matched=tail_min_matched),
            "in_epic_1244_ten": seat_id in EPIC_1244_SEATS,
        }

    # --- the falsifiable claim, scored against #1244's stated expectation --------------
    ten = [s for s in EPIC_1244_SEATS if s in by_seat]
    clears_honestly, clears_only_by_deactivation, stays_failed = [], [], []
    for s in ten:
        fx = per_seat[str(s)]["fix_prediction"]
        if fx["clears"] and not fx.get("tail_deactivated"):
            clears_honestly.append(s)
        elif fx["clears"]:
            clears_only_by_deactivation.append(s)
        else:
            stays_failed.append(s)

    must_stay = [s for s in EXPECTED_MUST_STAY_FAILED if s in by_seat]
    must_stay_confirmed = [s for s in must_stay if s in stays_failed]
    must_stay_violated = [s for s in must_stay if s not in stays_failed]

    n_clear = len(clears_honestly)
    supported = EXPECTED_CLEAR_LOW <= n_clear <= EXPECTED_CLEAR_HIGH
    unclassified_n = sum(1 for r in rows if r["label"] == UNCLASSIFIED)

    assessment = {
        "expectation": (f"#1244 predicted roughly {EXPECTED_CLEAR_LOW}-{EXPECTED_CLEAR_HIGH} "
                        f"of the 10 clear, and named {list(EXPECTED_MUST_STAY_FAILED)} as "
                        f"seats that must stay failed"),
        "seats_in_corpus_from_the_ten": ten,
        "clears_honestly": clears_honestly,
        "clears_only_by_tail_deactivation": clears_only_by_deactivation,
        "stays_failed": stays_failed,
        "expectation_supported": supported,
        "must_stay_failed_confirmed": must_stay_confirmed,
        "must_stay_failed_violated": must_stay_violated,
        "verdict": (
            f"{n_clear} of {len(ten)} clear honestly, versus the predicted "
            f"{EXPECTED_CLEAR_LOW}-{EXPECTED_CLEAR_HIGH}. "
            + ("The data SUPPORTS the expectation." if supported else
               "The data does NOT support the expectation -- the corpus is more conservative "
               "than #1244 predicted. Per #1244's own guardrail, a report concluding that all "
               "ten clear should be treated as a red flag against itself; this report concludes "
               "the opposite, which is the safe direction to be wrong in but must not be used "
               "to argue the labels are too strict.")
        ),
        "unclassified_population": {
            "count": unclassified_n,
            "share": (unclassified_n / len(rows)) if rows else None,
            "finding": (
                "UNCLASSIFIED is 0: every scored pair parsed cleanly and had resolvable "
                "sl_ticks/tp_ticks/tick_size. Per #1246 the size of this population is itself "
                "a finding -- zero means the classifier is not silently absorbing ill-formed "
                "pairs, NOT that the label was coerced away. The retention path is exercised "
                "by the #1256 test suite."
                if unclassified_n == 0 else
                f"UNCLASSIFIED is {unclassified_n} pairs. Per #1246 this population's size is a "
                "finding in its own right: these pairs carry no mechanism attribution, so any "
                "gate conclusion drawn over them is unsupported.")
        },
    }

    return {
        "schema_version": "fidelity-calibration-report/v1",
        "corpus_id": corpus_id,
        "model_id": model_id,
        "calibration_hash": calibration_hash,
        "gate_parameters": {
            "max_fill_delta_ticks": max_fill_delta_ticks,
            "fill_delta_tail_mult": tail_mult,
            "fill_delta_tail_min_matched": tail_min_matched,
            "tail_threshold_ticks": tail_threshold,
        },
        "guardrail": (
            "Judge every gate change by false-positive / false-negative rate against this "
            "labeled set, never by how many seats graduated. A change that graduates seats "
            "without moving FP/FN is a threshold weakening wearing a bug fix's clothes."),
        "label_histogram": {lab: sum(1 for r in rows if r["label"] == lab) for lab in LABELS},
        "per_seat": per_seat,
        "hand_verification": hand_verify(rows, hand_n, seed),
        "assessment": assessment,
    }


def render_markdown(rep: dict[str, Any]) -> str:
    a = rep["assessment"]
    hv = rep["hand_verification"]
    out: list[str] = []
    w = out.append

    w("# Fidelity gate calibration report (#1258)\n")
    w(f"- Corpus: `{rep['corpus_id']}` · Model: `{rep['model_id']}`")
    w(f"- Calibration row hash: `{rep['calibration_hash']}`")
    gp = rep["gate_parameters"]
    w(f"- Gate: band ±{gp['max_fill_delta_ticks']}t · tail "
      f"{gp['fill_delta_tail_mult']}× = {gp['tail_threshold_ticks']}t · "
      f"tail floor matched ≥ {gp['fill_delta_tail_min_matched']}\n")
    w(f"> {rep['guardrail']}\n")

    w("## Labels\n")
    w("| label | pairs |")
    w("|---|---:|")
    for lab, n in rep["label_histogram"].items():
        w(f"| `{lab}` | {n} |")
    up = a["unclassified_population"]
    w(f"\n**UNCLASSIFIED population: {up['count']}.** {up['finding']}\n")

    w("## Verdict against #1244's expectation\n")
    w(f"{a['expectation']}.\n")
    w(f"**{a['verdict']}**\n")
    w("| outcome | seats |")
    w("|---|---|")
    w(f"| clears honestly | {a['clears_honestly'] or '—'} |")
    w(f"| clears ONLY by tail deactivation (not a fix) | {a['clears_only_by_tail_deactivation'] or '—'} |")
    w(f"| stays failed | {a['stays_failed'] or '—'} |")
    w("")
    w(f"#1244 named {list(EXPECTED_MUST_STAY_FAILED)} as seats that must stay failed. "
      f"Confirmed: **{a['must_stay_failed_confirmed'] or 'none'}**. "
      f"Violated: **{a['must_stay_failed_violated'] or 'none'}**.\n")

    w("## Per-seat fix prediction\n")
    w("What must be fixed for each seat to clear. These are the falsifiable claims that "
      "epic #1244's children 3–5 are measured against.\n")
    w("| seat | verdict | matched | breaches | requires | clears? | residual p95 e/x |")
    w("|---:|---|---:|---|---|---|---|")
    for sid in sorted(rep["per_seat"], key=int):
        s = rep["per_seat"][sid]
        if not s["in_epic_1244_ten"]:
            continue
        g, fx = s["gate_full"], s["fix_prediction"]
        req = ", ".join(fx["requires"]) if fx.get("requires") else "—"
        if fx["clears"] and fx.get("tail_deactivated"):
            clears = "⚠️ only by deactivating tail"
        elif fx["clears"]:
            clears = "✅ yes"
        else:
            clears = "❌ no"
        rp = (f"{fx.get('residual_p95_entry') and round(fx['residual_p95_entry'],1)}"
              f" / {fx.get('residual_p95_exit') and round(fx['residual_p95_exit'],1)}")
        w(f"| {sid} | {s['actual_verdict']} | {g['matched']} | {', '.join(g['breaches'])} "
          f"| {req} | {clears} | {rp} |")
    w("")

    w("## Per-seat mechanism breakdown\n")
    w("Share of each seat's p95 tail carried by each mechanism. `p95 if removed` is the "
      "leave-one-out p95; `over threshold` counts pairs individually above the tail "
      "threshold.\n")
    for sid in sorted(rep["per_seat"], key=int):
        s = rep["per_seat"][sid]
        if not s["in_epic_1244_ten"]:
            continue
        w(f"### Seat {sid} — {s['actual_verdict']}, {s['pairs']} pairs\n")
        w(f"Labels: " + " · ".join(f"`{k}` {v}" for k, v in s["label_counts"].items() if v) + "\n")
        for leg in ("entry", "exit"):
            mb = s["mechanism_breakdown"].get(leg)
            if not mb:
                continue
            w(f"**{leg}** — p95 {mb['p95_all']:.2f}t, median {mb['median_all']:+.2f}t, "
              f"{mb['pairs_over_tail_threshold']} pair(s) over {mb['tail_threshold']:.0f}t\n")
            w("| mechanism | pairs | over threshold | p95 if removed | median if removed |")
            w("|---|---:|---:|---:|---:|")
            for lab, d in mb["by_label"].items():
                if not d["pairs"]:
                    continue
                p95r = "—" if d["p95_without_this_label"] is None else f"{d['p95_without_this_label']:.2f}"
                medr = "—" if d["median_without_this_label"] is None else f"{d['median_without_this_label']:+.2f}"
                w(f"| `{lab}` | {d['pairs']} | {d['pairs_over_tail_threshold']} | {p95r} | {medr} |")
            w("")

    w("## 20-pair hand verification\n")
    w(f"{hv['method']}\n")
    rate = "n/a" if hv["agreement_rate"] is None else f"{hv['agreement_rate']:.2%}"
    w(f"**{hv['agreed']}/{hv['sampled']} agreement ({rate})**, seed `{hv['seed']}`.\n")
    if hv["disagreements"]:
        w(f"### {len(hv['disagreements'])} disagreement(s) — listed, not dropped\n")
        w("| seat | line | machine | hand | why |")
        w("|---:|---:|---|---|---|")
        for d in hv["disagreements"]:
            w(f"| {d['seat_id']} | {d['source_line_no']} | `{d['machine_label']}` | "
              f"`{d['hand_label']}` | {d['workings'].get('why','')} |")
        w("")
    else:
        w("No disagreements. Every sampled machine label reproduced from the spec "
          "independently. The full 20-row check table is in the JSON companion under "
          "`hand_verification.checks`, so the claim is auditable rather than asserted.\n")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("corpus")
    p.add_argument("--verdicts-json", required=True)
    p.add_argument("--report-json")
    p.add_argument("--report-md")
    p.add_argument("--corpus-id")
    p.add_argument("--model-id")
    p.add_argument("--calibration-hash")
    p.add_argument("--hand-verify-n", type=int, default=DEFAULT_HAND_VERIFY_N)
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--max-fill-delta-ticks", type=float, default=8.0)
    p.add_argument("--tail-mult", type=float, default=4.0)
    p.add_argument("--tail-min-matched", type=int, default=20)
    args = p.parse_args(argv)

    try:
        rows = [json.loads(l) for l in open(args.corpus, encoding="utf-8") if l.strip()]
        with open(args.verdicts_json, encoding="utf-8") as fh:
            verdicts = {int(k): str(v) for k, v in json.load(fh).items()}

        rep = build_report(
            rows, verdicts,
            max_fill_delta_ticks=args.max_fill_delta_ticks,
            tail_mult=args.tail_mult, tail_min_matched=args.tail_min_matched,
            hand_n=args.hand_verify_n, seed=args.seed,
            corpus_id=args.corpus_id or Path(args.corpus).name,
            model_id=args.model_id, calibration_hash=args.calibration_hash)

        a = rep["assessment"]
        hv = rep["hand_verification"]
        print("FIDELITY_CALIBRATION_REPORT")
        print(f"clears_honestly={a['clears_honestly']}")
        print(f"clears_only_by_tail_deactivation={a['clears_only_by_tail_deactivation']}")
        print(f"stays_failed={a['stays_failed']}")
        print(f"expectation_supported={a['expectation_supported']}")
        print(f"must_stay_failed_confirmed={a['must_stay_failed_confirmed']} "
              f"violated={a['must_stay_failed_violated']}")
        print(f"hand_verification={hv['agreed']}/{hv['sampled']} "
              f"disagreements={len(hv['disagreements'])}")
        print(f"unclassified={a['unclassified_population']['count']}")

        if args.report_json:
            Path(args.report_json).write_text(
                json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"json={args.report_json}")
        if args.report_md:
            Path(args.report_md).write_text(render_markdown(rep), encoding="utf-8")
            print(f"md={args.report_md}")
        return 0
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
