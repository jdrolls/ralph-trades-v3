#!/usr/bin/env python3
"""30-day signal-parity backfill for issue #312.

Read-only by default: scans the existing signal_parity.jsonl sidecar log
(written by scripts/post_market_audit.py) for the last 30 days and emits
a Markdown report at
~/.pai/MEMORY/REPORTS/post-market/backfill_signal_parity_30d.md.

Idempotent: re-running over the same window produces the same report
(modulo new audit rows landing in the sidecar). No DB writes, no audit
re-runs, no live engine pokes.

Goal (ISC-15, ISC-16):
  - identify any historical V4.1.24-class silent suppression we missed
    (any non-bench strategy day where `expected_but_not_emitted > 0`)
  - surface any persistent emission-but-no-execution gaps that have been
    hidden in the per-day audit noise

Loud-on-empty:
  - if no audit JSONL rows exist for the window → exit 0 but the report
    explicitly says SO IN THE FIRST LINE; no silent zero counts.
  - if the sidecar file is missing entirely → exit 2, stderr explains.

Usage:
    python3 scripts/audit_signal_parity_30d.py
    python3 scripts/audit_signal_parity_30d.py --days 14
    python3 scripts/audit_signal_parity_30d.py --jsonl-path /custom/path.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_JSONL = os.path.expanduser(
    "~/live/ralph-trades-v3/logs/signal_parity.jsonl"
)
DEFAULT_REPORT = os.path.expanduser(
    "~/.pai/MEMORY/REPORTS/post-market/backfill_signal_parity_30d.md"
)


def load_jsonl_rows(path: str) -> list[dict[str, Any]]:
    """Read every JSONL line from path. Raise FileNotFoundError loudly if
    the file does not exist — caller decides whether that's an error.
    Skips malformed lines BUT records the count so the report surfaces
    corruption rather than silently shrinking the dataset.
    """
    rows: list[dict[str, Any]] = []
    malformed = 0
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                rows.append(json.loads(stripped))
            except json.JSONDecodeError as exc:
                malformed += 1
                print(
                    f"audit_signal_parity_30d: malformed JSON at {path}:{lineno}: {exc}",
                    file=sys.stderr,
                )
    if malformed:
        # Attach a synthetic warning record so the report can report it.
        rows.append({"__malformed_count__": malformed})
    return rows


def _strict_int(
    row: dict[str, Any],
    field: str,
    malformed_counter: list[int],
) -> int | None:
    """Return `int(row[field])` or None on missing/malformed.

    Increments `malformed_counter[0]` (list-of-int wrapper for mutability
    across closures) so the report can surface JSONL corruption rather
    than silently zeroing it. See feedback_sql_grep_verification_insufficient.md
    + gotcha #81 — the `${VAR:-0}` family of patterns hides real bugs.

    Distinguishes two failure modes:
      - field truly absent (row has no such key)        → None + counter++
      - field present but not int-coercible             → None + counter++
    Caller decides whether None means "no contribution" or "skip the row".
    """
    val = row.get(field)
    if val is None:
        # Field absent. Counts as malformed if the row clearly should have
        # had this field (the caller threading the counter has the
        # context to decide whether that's expected — e.g. backtest_signals_today
        # is legitimately None in log-based mode, so callers can either
        # special-case it OR accept the malformed bump as a freshness signal).
        malformed_counter[0] += 1
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        malformed_counter[0] += 1
        return None


def filter_window(
    rows: list[dict[str, Any]], start: date, end: date
) -> list[dict[str, Any]]:
    """Keep audit_date in [start, end] inclusive. Drop the synthetic
    __malformed_count__ marker before returning (preserved separately).
    """
    out: list[dict[str, Any]] = []
    for r in rows:
        if "__malformed_count__" in r:
            continue
        d_str = r.get("audit_date")
        if not d_str:
            continue
        try:
            d = date.fromisoformat(d_str)
        except ValueError:
            continue
        if start <= d <= end:
            out.append(r)
    return out


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Roll the windowed rows up by strategy_id and by audit_date.

    Returns:
      {
        "by_strategy": {sid: {sum_emitted, sum_executed, sum_bt,
                              sum_emit_gap, sum_expect_gap, days_seen,
                              is_bench, top_gates: {name: count}}, ...},
        "by_date":     {date_str: {sum_emit_gap, sum_expect_gap,
                                   findings_count}, ...},
        "total_findings": int,
        "audit_days_seen": int,
        "audit_dates_seen": set[str],
        "malformed_rows": int,  # rows where a numeric field was missing/
                                # uncoerceable — surfaced loudly in report.
      }
    """
    malformed_counter = [0]

    by_strategy: dict[int, dict[str, Any]] = defaultdict(
        lambda: {
            "sum_emitted": 0,
            "sum_executed": 0,
            "sum_bt_known": 0,
            "sum_bt": 0,
            "sum_emit_gap": 0,
            "sum_expect_gap": 0,
            "days_seen": 0,
            "is_bench": False,
            "top_gates": defaultdict(int),
        }
    )
    by_date: dict[str, dict[str, int]] = defaultdict(
        lambda: {"sum_emit_gap": 0, "sum_expect_gap": 0, "findings_count": 0}
    )
    audit_dates_seen: set[str] = set()
    total_findings = 0

    for r in rows:
        d_str = r.get("audit_date")
        if d_str:
            audit_dates_seen.add(d_str)
        parity = r.get("signal_parity") or []
        gates_by_sid = r.get("suppression_gates_fired") or {}
        findings = r.get("category_i_findings") or []
        total_findings += len(findings)
        if d_str:
            by_date[d_str]["findings_count"] += len(findings)
            for f in findings:
                cnt = _strict_int(f, "count", malformed_counter)
                if cnt is None:
                    continue
                if f.get("subkind") == "emitted_but_not_executed":
                    by_date[d_str]["sum_emit_gap"] += cnt
                elif f.get("subkind") == "expected_but_not_emitted":
                    by_date[d_str]["sum_expect_gap"] += cnt
        for p in parity:
            sid = int(p["strategy_id"])
            agg = by_strategy[sid]
            agg["days_seen"] += 1
            agg["is_bench"] = agg["is_bench"] or bool(p.get("is_bench"))
            emitted = _strict_int(p, "signals_emitted_today", malformed_counter)
            executed = _strict_int(p, "signals_executed_today", malformed_counter)
            if emitted is not None:
                agg["sum_emitted"] += emitted
            if executed is not None:
                agg["sum_executed"] += executed
            # backtest_signals_today is LEGITIMATELY None in log-based mode;
            # treat None as expected, not malformed.
            bt = p.get("backtest_signals_today")
            if isinstance(bt, int):
                agg["sum_bt"] += bt
                agg["sum_bt_known"] += 1
            elif bt is not None:
                # Non-int, non-None → corruption.
                malformed_counter[0] += 1
            emit_gap = _strict_int(p, "emitted_but_not_executed", malformed_counter)
            expect_gap = _strict_int(p, "expected_but_not_emitted", malformed_counter)
            if emit_gap is not None:
                agg["sum_emit_gap"] += emit_gap
            if expect_gap is not None:
                agg["sum_expect_gap"] += expect_gap
            sid_gates = gates_by_sid.get(str(sid), {})
            for gate_name, count in sid_gates.items():
                gc = _strict_int({"_v": count}, "_v", malformed_counter)
                if gc is not None:
                    agg["top_gates"][gate_name] += gc

    return {
        "by_strategy": by_strategy,
        "by_date": by_date,
        "total_findings": total_findings,
        "audit_days_seen": len(audit_dates_seen),
        "audit_dates_seen": audit_dates_seen,
        "malformed_rows": malformed_counter[0],
    }


def render_markdown(
    *,
    start: date,
    end: date,
    expected_days: int,
    summary: dict[str, Any],
    malformed_count: int,
    source_path: str,
) -> str:
    """Render the 30-day backfill summary. Loud-on-empty: explicit
    "no audit rows" line at the top when the window is empty.
    """
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    lines: list[str] = []
    lines.append("# Signal-Parity Backfill — last 30 days")
    lines.append("")
    lines.append(f"- generated_at: {now}")
    lines.append(f"- window: {start.isoformat()} → {end.isoformat()} "
                 f"({expected_days} calendar days)")
    lines.append(f"- source: `{source_path}`")
    lines.append(f"- audit_days_seen: {summary['audit_days_seen']}")
    lines.append(f"- audit_days_missing: "
                 f"{expected_days - summary['audit_days_seen']} "
                 "(weekends + days the audit never ran)")
    lines.append(f"- total_category_i_findings: {summary['total_findings']}")
    if malformed_count:
        lines.append(f"- ⚠ malformed_jsonl_lines: {malformed_count}")
    # `malformed_rows` is a different corruption signal than
    # `malformed_jsonl_lines`. The latter means a whole line failed to
    # JSON-decode (very rare — process-crash mid-write). The former means
    # a JSON line parsed but a numeric field was missing or non-coerceable
    # (much more common — silent JSONL schema drift). Surface BOTH loudly
    # so the operator never trusts a zero-finding window without checking
    # whether the rows themselves were healthy.
    if summary.get("malformed_rows", 0):
        lines.append(
            f"- ⚠ malformed_field_count: {summary['malformed_rows']} "
            "(missing or non-numeric values in signal_parity / "
            "category_i_findings — was silently zeroed before #315)"
        )
    lines.append("")

    if summary["audit_days_seen"] == 0:
        lines.append("**No audit rows were found in this window.**")
        lines.append("")
        lines.append(
            "This means either (a) the audit never ran in the last "
            f"{expected_days} days — investigate the post-market cron — "
            "or (b) the signal-parity sidecar was wired in mid-window. "
            "Re-run the audit (`python3 scripts/post_market_audit.py "
            "--date YYYY-MM-DD`) for each missing day to backfill."
        )
        return "\n".join(lines) + "\n"

    # Per-strategy roll-up — exclude bench cohort from the headline table.
    bench_rows: list[tuple[int, dict[str, Any]]] = []
    live_rows: list[tuple[int, dict[str, Any]]] = []
    for sid, agg in summary["by_strategy"].items():
        (bench_rows if agg["is_bench"] else live_rows).append((sid, agg))

    # Headline: any non-bench strategy with sum_expect_gap > 0 is a
    # historical V4.1.24-class silent suppression we missed.
    historical_misses = [
        (sid, agg) for sid, agg in live_rows
        if agg["sum_expect_gap"] > 0
    ]
    lines.append(
        f"## Headline: {len(historical_misses)} non-bench strategies "
        "with `expected_but_not_emitted > 0` across the window"
    )
    lines.append("")
    if historical_misses:
        lines.append(
            "These are candidate V4.1.24-class silent suppressions — "
            "review each one against the executor log for the affected "
            "date to confirm the gate firing was intentional."
        )
        lines.append("")
        lines.append(
            "| strategy_id | days_seen | sum_emit | sum_exec | "
            "sum_bt(known/total) | sum_emit_gap | **sum_expect_gap** | "
            "top_gate(count) |"
        )
        lines.append(
            "|---:|---:|---:|---:|---|---:|---:|---|"
        )
        for sid, agg in sorted(
            historical_misses,
            key=lambda kv: kv[1]["sum_expect_gap"],
            reverse=True,
        ):
            top_gate = max(
                agg["top_gates"].items(), key=lambda kv: kv[1], default=None
            )
            top_gate_cell = (
                f"`{top_gate[0]}={top_gate[1]}`" if top_gate else "—"
            )
            lines.append(
                f"| {sid} | {agg['days_seen']} | {agg['sum_emitted']} | "
                f"{agg['sum_executed']} | "
                f"{agg['sum_bt']} ({agg['sum_bt_known']}/{agg['days_seen']}) "
                f"| {agg['sum_emit_gap']} | **{agg['sum_expect_gap']}** | "
                f"{top_gate_cell} |"
            )
    else:
        lines.append(
            "✓ No historical V4.1.24-class silent suppressions detected "
            "in this window. Either every backtest signal made it to "
            "emission, or no audit ran with `--run-backtests` (the only "
            "mode that populates the BT column)."
        )
    lines.append("")

    # Emit-gap roll-up (Category I, non-HARD): emitted but not executed.
    emit_gap_rows = [
        (sid, agg) for sid, agg in live_rows
        if agg["sum_emit_gap"] > 0
    ]
    lines.append(
        f"## Emit-gap roll-up: {len(emit_gap_rows)} non-bench strategies "
        "with `emitted_but_not_executed > 0`"
    )
    lines.append("")
    if emit_gap_rows:
        lines.append(
            "These are signals the engine emitted that never reached the "
            "broker. Confirm each gate is firing intentionally — V4.1.24 "
            "(sl_bar_overlap) was the canonical hidden offender."
        )
        lines.append("")
        lines.append(
            "| strategy_id | days_seen | sum_emit_gap | top_gate(count) | "
            "all_gates |"
        )
        lines.append(
            "|---:|---:|---:|---|---|"
        )
        for sid, agg in sorted(
            emit_gap_rows,
            key=lambda kv: kv[1]["sum_emit_gap"],
            reverse=True,
        ):
            top_gate = max(
                agg["top_gates"].items(), key=lambda kv: kv[1], default=None
            )
            top_gate_cell = (
                f"`{top_gate[0]}={top_gate[1]}`" if top_gate else "—"
            )
            all_gates = ", ".join(
                f"`{n}={c}`" for n, c in sorted(
                    agg["top_gates"].items(),
                    key=lambda kv: kv[1],
                    reverse=True,
                )
            ) or "—"
            lines.append(
                f"| {sid} | {agg['days_seen']} | {agg['sum_emit_gap']} | "
                f"{top_gate_cell} | {all_gates} |"
            )
    else:
        lines.append("✓ No emit-gaps detected in this window.")
    lines.append("")

    # Per-day timeline — show only days with non-zero findings.
    busy_days = [
        (d, agg) for d, agg in summary["by_date"].items()
        if agg["findings_count"] > 0
        or agg["sum_emit_gap"] > 0
        or agg["sum_expect_gap"] > 0
    ]
    if busy_days:
        lines.append("## Per-day findings (non-zero only)")
        lines.append("")
        lines.append("| date | findings | sum_emit_gap | sum_expect_gap |")
        lines.append("|---|---:|---:|---:|")
        for d, agg in sorted(busy_days, key=lambda kv: kv[0]):
            lines.append(
                f"| {d} | {agg['findings_count']} | "
                f"{agg['sum_emit_gap']} | {agg['sum_expect_gap']} |"
            )
        lines.append("")

    # Bench cohort — separately reported, never in findings.
    if bench_rows:
        lines.append(
            f"## Bench cohort ({len(bench_rows)} strategies) — "
            "excluded from findings, reported for visibility only"
        )
        lines.append("")
        lines.append(
            "| strategy_id | days_seen | sum_emit | sum_exec | "
            "sum_emit_gap | sum_expect_gap |"
        )
        lines.append("|---:|---:|---:|---:|---:|---:|")
        for sid, agg in sorted(bench_rows, key=lambda kv: kv[0]):
            lines.append(
                f"| {sid} | {agg['days_seen']} | {agg['sum_emitted']} | "
                f"{agg['sum_executed']} | {agg['sum_emit_gap']} | "
                f"{agg['sum_expect_gap']} |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="30-day signal-parity backfill report (issue #312)."
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Window size in days (default: 30).",
    )
    parser.add_argument(
        "--jsonl-path",
        type=str,
        default=DEFAULT_JSONL,
        help=f"Path to signal_parity.jsonl (default: {DEFAULT_JSONL}).",
    )
    parser.add_argument(
        "--report-path",
        type=str,
        default=DEFAULT_REPORT,
        help=f"Path to write Markdown report (default: {DEFAULT_REPORT}).",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="End date YYYY-MM-DD (default: today MT-local).",
    )
    args = parser.parse_args()

    if args.days <= 0:
        print("audit_signal_parity_30d: --days must be positive",
              file=sys.stderr)
        return 2

    end = (
        date.fromisoformat(args.end_date)
        if args.end_date else date.today()
    )
    start = end - timedelta(days=args.days - 1)

    if not os.path.exists(args.jsonl_path):
        print(
            f"audit_signal_parity_30d: sidecar not found at "
            f"{args.jsonl_path} — has the audit run since the #312 wire-up?",
            file=sys.stderr,
        )
        return 2

    rows = load_jsonl_rows(args.jsonl_path)
    malformed_count = next(
        (r["__malformed_count__"] for r in rows if "__malformed_count__" in r),
        0,
    )
    windowed = filter_window(rows, start, end)
    summary = aggregate(windowed)

    report = render_markdown(
        start=start,
        end=end,
        expected_days=args.days,
        summary=summary,
        malformed_count=malformed_count,
        source_path=args.jsonl_path,
    )

    report_path = Path(os.path.expanduser(args.report_path))
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"audit_signal_parity_30d: cannot mkdir "
            f"{report_path.parent}: {exc}",
            file=sys.stderr,
        )
        return 2

    try:
        report_path.write_text(report, encoding="utf-8")
    except OSError as exc:
        print(
            f"audit_signal_parity_30d: write failed at {report_path}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(f"audit_signal_parity_30d: report written to {report_path}")
    print(
        f"  window={start.isoformat()}..{end.isoformat()} "
        f"audit_days_seen={summary['audit_days_seen']} "
        f"total_findings={summary['total_findings']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
