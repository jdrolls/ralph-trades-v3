#!/usr/bin/env python3
"""Analyze CrossTrade entry-fill detection lag and A/B it across order formats (issue #660, AC-4).

Parent: #654 (event-driven fill detection). PR #659 added the dual-path fill detector, which
emits one `fast_poll_entry_fill_detected` journal line per detected entry fill with:
    detect_lag_s    seconds from CrossTrade `placed_at` to the fill being detected
    detect_method   db | ct_rest   — which detection path won (older lines omit this)
    db_poll_count   number of 200 ms DB polls made (older lines omit this)
    instrument, strategy_id, fill_price, poll_tick, lag_from_placed_s, source

AC-4 asks: does the CrossTrade bracket-order FORMAT (single atomic webhook vs sequential
entry+bracket calls) affect detect_lag_s? Compare the distributions; if the difference is
material, A/B the two formats on a sim seat.

────────────────────────────────────────────────────────────────────────────────────────────
GATE — read this before trusting an "order-format A/B" number
────────────────────────────────────────────────────────────────────────────────────────────
As of 2026-06-21 there is only ONE CrossTrade order format in production: the single atomic
`crosstrade.trading.place_bracket` webhook (entry + TP + SL in one call). No sequential-format
variant is implemented, and the telemetry carries no `order_format=` tag — so there is NO
second distribution to compare. This tool therefore:
  • reports the current single-format detect_lag_s BASELINE (overall + by detect_method + by
    instrument), and
  • runs a real two-sample A/B (Mann-Whitney U) over whatever dimension you pass to
    `--compare-by` — `order_format` the moment it exists, or `detect_method` (db vs ct_rest)
    today as a useful, already-available comparison.
When the chosen dimension has <2 groups (today's `order_format` case) it prints a GATE notice,
never a fabricated A/B result.

To actually run the order-format A/B you must FIRST: (1) implement a sequential order format in
`crosstrade/trading.py`, (2) tag the `fast_poll_entry_fill_detected` line with `order_format=…`,
and (3) run both formats on a sim seat. Then `--compare-by order_format` does the rest.

────────────────────────────────────────────────────────────────────────────────────────────
FETCHING DATA  (detect_lag_s lives only in the ralph-live journal, not the DB)
────────────────────────────────────────────────────────────────────────────────────────────
  ssh ralph-live "journalctl -u ralph-live --no-pager --since '14 days ago' \
            | grep fast_poll_entry_fill_detected" > detect_lag.log
  python3 analyze_detect_lag.py detect_lag.log
  python3 analyze_detect_lag.py detect_lag.log --compare-by detect_method   # db vs ct_rest

Read-only: parses journal text only; never writes the DB, never places an order.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from dataclasses import dataclass
from typing import Optional

_MARKER = "fast_poll_entry_fill_detected:"
_KV_RE = re.compile(r"(\w+)=(\S+)")


@dataclass
class LagRecord:
    detect_lag_s: float
    detect_method: Optional[str]
    instrument: Optional[str]
    strategy_id: Optional[str]
    order_format: Optional[str]
    db_poll_count: Optional[int]


def parse_lines(lines: list[str]) -> tuple[list[LagRecord], int]:
    """Parse `fast_poll_entry_fill_detected` journal lines into LagRecords.

    detect_lag_s is REQUIRED (a line without a parseable one is skipped and counted as
    malformed). detect_method / order_format / db_poll_count are OPTIONAL — older lines
    (pre-PR #659) omit detect_method, and order_format does not exist yet.
    """
    records: list[LagRecord] = []
    malformed = 0
    for raw in lines:
        idx = raw.find(_MARKER)
        if idx < 0:
            continue
        kv = dict(_KV_RE.findall(raw[idx + len(_MARKER):]))
        lag_raw = kv.get("detect_lag_s")
        if lag_raw is None:
            malformed += 1
            continue
        try:
            lag = float(lag_raw)
        except ValueError:
            malformed += 1
            continue
        if not math.isfinite(lag) or lag < 0:
            malformed += 1   # inf/nan/negative would poison the distribution — reject it
            continue
        db_poll = kv.get("db_poll_count")
        records.append(LagRecord(
            detect_lag_s=lag,
            detect_method=kv.get("detect_method"),
            instrument=kv.get("instrument"),
            strategy_id=kv.get("strategy_id"),
            order_format=kv.get("order_format"),
            db_poll_count=int(db_poll) if db_poll and db_poll.isdigit() else None,
        ))
    return records, malformed


# ── statistics (stdlib only) ────────────────────────────────────────────────────────────────
def _pctile(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    idx = q * (len(s) - 1)
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _median(vals: list[float]) -> Optional[float]:
    return _pctile(vals, 0.5)


def distribution(vals: list[float]) -> dict:
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals),
        "p50": _pctile(vals, 0.50),
        "p90": _pctile(vals, 0.90),
        "p99": _pctile(vals, 0.99),
        "max": max(vals),
        "mean": statistics.mean(vals),
        "stdev": statistics.pstdev(vals) if len(vals) > 1 else 0.0,
    }


def _phi(x: float) -> float:
    """Standard-normal CDF via erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def mann_whitney_u(a: list[float], b: list[float]) -> dict:
    """Two-sided Mann-Whitney U with tie-corrected normal approximation + continuity correction.

    Returns {U, z, p, median_a, median_b, median_delta}. p is the two-sided significance that
    the two samples are drawn from distributions with different central tendency. Stdlib only.
    """
    na, nb = len(a), len(b)
    if na == 0 or nb == 0:
        return {"U": None, "z": None, "p": None,
                "median_a": _median(a), "median_b": _median(b), "median_delta": None}

    combined = sorted([(v, 0) for v in a] + [(v, 1) for v in b], key=lambda t: t[0])
    n = na + nb
    ranks = [0.0] * n
    tie_term = 0.0
    i = 0
    while i < n:
        j = i
        while j < n and combined[j][0] == combined[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0  # average of ranks i+1 .. j
        for k in range(i, j):
            ranks[k] = avg_rank
        t = j - i
        tie_term += t ** 3 - t
        i = j

    r1 = sum(ranks[k] for k in range(n) if combined[k][1] == 0)
    u1 = r1 - na * (na + 1) / 2.0
    u2 = na * nb - u1
    u = min(u1, u2)
    mu = na * nb / 2.0
    sigma_sq = (na * nb / 12.0) * ((n + 1) - tie_term / (n * (n - 1))) if n > 1 else 0.0
    if sigma_sq <= 0:
        z, p = 0.0, 1.0
    else:
        z = (abs(u - mu) - 0.5) / math.sqrt(sigma_sq)  # continuity correction
        z = max(z, 0.0)
        p = min(1.0, 2.0 * (1.0 - _phi(z)))
    ma, mb = _median(a), _median(b)
    return {"U": u, "z": z, "p": p, "median_a": ma, "median_b": mb,
            "median_delta": (mb - ma) if (ma is not None and mb is not None) else None}


def _group(records: list[LagRecord], attr: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for r in records:
        key = getattr(r, attr) or "unspecified"
        out.setdefault(key, []).append(r.detect_lag_s)
    return out


def compare(records: list[LagRecord], dimension: str, material_threshold: float) -> dict:
    """A/B the detect_lag_s distribution across the two largest groups of `dimension`."""
    groups = _group(records, dimension)
    populated = {k: v for k, v in groups.items() if k != "unspecified" and v}
    # if the only data is unspecified, treat it as no real groups for this dimension
    real = populated or ({} if dimension == "order_format" else
                         {k: v for k, v in groups.items() if v})
    if len(real) < 2:
        return {"dimension": dimension, "gate": True, "groups": {k: len(v) for k, v in groups.items()},
                "reason": f"<2 populated groups for '{dimension}' — no A/B possible "
                          f"(found: {sorted(real) or 'none'})."}
    top2 = sorted(real.items(), key=lambda kv: len(kv[1]), reverse=True)[:2]
    (name_a, a), (name_b, b) = top2
    mw = mann_whitney_u(a, b)
    significant = mw["p"] is not None and mw["p"] < 0.05
    practical = mw["median_delta"] is not None and abs(mw["median_delta"]) >= material_threshold
    return {
        "dimension": dimension,
        "gate": False,
        "group_a": name_a, "group_b": name_b,
        "dist_a": distribution(a), "dist_b": distribution(b),
        "mann_whitney": mw,
        "material_threshold_s": material_threshold,
        "statistically_significant": significant,
        "practically_significant": practical,
        "material": bool(significant and practical),
    }


def build_report(records: list[LagRecord], malformed: int, compare_by: str,
                 material_threshold: float, top_instruments: int) -> dict:
    vals = [r.detect_lag_s for r in records]
    by_method = {k: distribution(v) for k, v in sorted(_group(records, "detect_method").items())}
    inst_groups = sorted(_group(records, "instrument").items(), key=lambda kv: len(kv[1]), reverse=True)
    by_instrument = {k: distribution(v) for k, v in inst_groups[:top_instruments]}
    return {
        "total_samples": len(records),
        "malformed_lines": malformed,
        "order_format_present": any(r.order_format for r in records),
        "overall": distribution(vals),
        "by_detect_method": by_method,
        "by_instrument_top": by_instrument,
        "ab_comparison": compare(records, compare_by, material_threshold),
    }


def _fmt_dist(d: dict, unit: str = "s") -> str:
    if not d or d.get("n", 0) == 0:
        return "(no data)"
    return (f"n={d['n']:<5} p50={d['p50']:.3f}{unit} p90={d['p90']:.3f}{unit} "
            f"p99={d['p99']:.3f}{unit} max={d['max']:.3f}{unit} mean={d['mean']:.3f}{unit}")


def render_text(report: dict) -> str:
    out: list[str] = []
    out.append("═" * 92)
    out.append("CrossTrade entry-fill detection-lag analysis  (issue #660 AC-4)")
    out.append("═" * 92)
    out.append(f"Total samples : {report['total_samples']}   (malformed lines skipped: {report['malformed_lines']})")
    out.append("")
    out.append("detect_lag_s — overall:")
    out.append("  " + _fmt_dist(report["overall"]))
    out.append("")
    out.append("By detect_method:")
    for method, d in report["by_detect_method"].items():
        out.append(f"  {method:<14} " + _fmt_dist(d))
    out.append("")
    out.append(f"By instrument (top {len(report['by_instrument_top'])}):")
    for inst, d in report["by_instrument_top"].items():
        out.append(f"  {inst:<14} " + _fmt_dist(d))
    out.append("")
    out.append("─" * 92)
    ab = report["ab_comparison"]
    out.append(f"A/B comparison — by {ab['dimension']}:")
    if ab.get("gate"):
        out.append(f"  ⚠ GATE: {ab['reason']}")
        out.append(f"    group sizes: {ab['groups']}")
        if ab["dimension"] == "order_format":
            out.append("    Only ONE order format exists in production (atomic place_bracket). To run the")
            out.append("    order-format A/B, first implement a sequential format + tag the telemetry with")
            out.append("    order_format= (see header). For an available comparison now, try")
            out.append("    --compare-by detect_method.")
    else:
        mw = ab["mann_whitney"]
        out.append(f"  group A = {ab['group_a']:<10} " + _fmt_dist(ab["dist_a"]))
        out.append(f"  group B = {ab['group_b']:<10} " + _fmt_dist(ab["dist_b"]))
        out.append(f"  median delta (B−A) : {mw['median_delta']:+.3f}s")
        out.append(f"  Mann-Whitney U={mw['U']:.0f}  z={mw['z']:.2f}  p={mw['p']:.4f}")
        out.append(f"  statistically significant (p<0.05) : {ab['statistically_significant']}")
        out.append(f"  practically significant (|Δmedian|≥{ab['material_threshold_s']:.2f}s) : "
                   f"{ab['practically_significant']}")
        verdict = "MATERIAL — worth an A/B on a sim seat" if ab["material"] else \
                  "NOT material — difference is not both significant and practically large"
        out.append(f"  ⇒ {verdict}")
    out.append("─" * 92)
    if not report["order_format_present"]:
        out.append("NOTE: telemetry carries no order_format tag — the order-format A/B AC-4 asks for is")
        out.append("blocked on implementing a 2nd CrossTrade order format and tagging the lag line. The")
        out.append("baseline above characterizes the single (atomic) format in production today.")
        out.append("─" * 92)
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Analyze CrossTrade detect_lag_s + order-format A/B (#660).")
    ap.add_argument("journal_files", nargs="*",
                    help="ralph-live journal file(s) with fast_poll_entry_fill_detected lines. "
                         "Reads stdin if none given.")
    ap.add_argument("--compare-by", default="order_format",
                    choices=["order_format", "detect_method", "instrument"],
                    help="Dimension to A/B detect_lag_s across (default order_format).")
    ap.add_argument("--material-threshold", type=float, default=0.25,
                    help="Min |median delta| seconds to call a significant difference material (default 0.25).")
    ap.add_argument("--top-instruments", type=int, default=8,
                    help="How many instruments to break the baseline down by (default 8).")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of the text report.")
    args = ap.parse_args(argv)

    lines: list[str] = []
    if args.journal_files:
        for path in args.journal_files:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    lines.extend(fh.readlines())
            except OSError as e:
                print(f"error: cannot read {path}: {e}", file=sys.stderr)
                return 2
    else:
        lines = sys.stdin.readlines()

    records, malformed = parse_lines(lines)
    report = build_report(records, malformed, args.compare_by,
                          args.material_threshold, args.top_instruments)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
