#!/usr/bin/env python3
"""Evaluate and optionally persist #1390 trading-day entry eligibility decisions."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VERDICTS = (
    "admitted",
    "rejected_dd_headroom",
    "rejected_profit_regression",
    "rejected_no_cushion",
    "no_effect",
)
_FAILURE_PRECEDENCE = (
    "rejected_no_cushion",
    "rejected_dd_headroom",
    "rejected_profit_regression",
)


def _number(value: Any, field: str) -> float:
    """Return a finite numeric panel field; malformed successful cells are unsafe."""
    if isinstance(value, bool):
        raise ValueError("%s must be numeric, not boolean" % field)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a finite number" % field)
    if not math.isfinite(number):
        raise ValueError("%s must be a finite number" % field)
    return number


def _optional_number(value: Any, field: str) -> Optional[float]:
    if value is None:
        return None
    return _number(value, field)


def _pair_key(cell: Dict[str, Any]) -> Tuple[str, str]:
    instrument = cell.get("instrument")
    strategy = cell.get("strategy")
    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError("cell has no non-empty instrument")
    if not isinstance(strategy, str) or not strategy.strip():
        raise ValueError("cell has no non-empty strategy")
    return instrument, strategy


def evaluate_cell(cell: Dict[str, Any], headroom_budget_pct: float) -> Dict[str, Any]:
    """Evaluate the two gates for one successful parity-panel cell."""
    if not isinstance(cell, dict):
        raise ValueError("cell must be an object")
    if cell.get("status") != "ok":
        raise ValueError("evaluate_cell requires status=ok")
    _pair_key(cell)

    contract_sizes = cell.get("contract_sizes", [])
    if not isinstance(contract_sizes, list):
        raise ValueError("contract_sizes must be a list")
    worst_contract_size = max(
        (_number(value, "contract_sizes") for value in contract_sizes), default=1.0
    )
    if worst_contract_size <= 0:
        raise ValueError("contract_sizes must be positive")

    dd_increase_usd = (
        _number(cell.get("max_dd_new"), "max_dd_new")
        - _number(cell.get("max_dd_old"), "max_dd_old")
    ) * worst_contract_size
    profit_delta = _optional_number(cell.get("net_profit_delta_pct"), "net_profit_delta_pct")

    sessions = cell.get("live_sessions", [])
    if not isinstance(sessions, list):
        raise ValueError("live_sessions must be a list")
    use_cell_cushion = "cushion_usd" in cell
    cushions: List[float] = []
    globex_reachable_seats = 0
    for session in sessions:
        if not isinstance(session, dict):
            raise ValueError("live_sessions entry must be an object")
        if session.get("globex_reachable") is True:
            globex_reachable_seats += 1
        # Older panel JSON has no cell-level value, so preserve its conservative
        # minimum-over-live-sessions behavior only in that compatibility case.
        if not use_cell_cushion:
            cushion = _optional_number(session.get("trailing_drawdown"), "trailing_drawdown")
            # A zero or negative drawdown limit cannot establish available DLL headroom.
            if cushion is not None and cushion > 0:
                cushions.append(cushion)

    if use_cell_cushion:
        resolved_cushion = _optional_number(cell.get("cushion_usd"), "cushion_usd")
        # Presence of a null, zero, or negative authoritative value is missing data;
        # never substitute a live-session value or a fabricated default for it.
        cushion_usd = resolved_cushion if resolved_cushion is not None and resolved_cushion > 0 else None
    else:
        cushion_usd = min(cushions) if cushions else None
    headroom_consumed_pct = (
        dd_increase_usd / cushion_usd * 100.0 if cushion_usd is not None else None
    )

    # Missing cushion outranks every numerical gate, including a drawdown reduction:
    # the policy deliberately refuses to claim an unmeasured account is safe.
    if cushion_usd is None:
        failure = "rejected_no_cushion"
    elif dd_increase_usd > 0 and headroom_consumed_pct > headroom_budget_pct:
        failure = "rejected_dd_headroom"
    elif profit_delta is None or profit_delta < 0:
        failure = "rejected_profit_regression"
    else:
        failure = None

    new_globex_entry_trades = _number(
        cell.get("new_globex_entry_trades"), "new_globex_entry_trades"
    )
    if new_globex_entry_trades < 0 or not new_globex_entry_trades.is_integer():
        raise ValueError("new_globex_entry_trades must be a non-negative integer")

    return {
        "cell_id": cell.get("cell_id"),
        "dd_increase_usd": dd_increase_usd,
        "cushion_usd": cushion_usd,
        "headroom_consumed_pct": headroom_consumed_pct,
        "net_profit_delta_pct": profit_delta,
        "failure": failure,
        "new_globex_entry_trades": int(new_globex_entry_trades),
        "live_seat_count": len(sessions),
        "bench_count": int(_number(cell.get("bench_count", 0), "bench_count")),
        "globex_reachable_seats": globex_reachable_seats,
    }


def evaluate_cells(
    cells: Sequence[Dict[str, Any]], headroom_budget_pct: float = 10.0
) -> List[Dict[str, Any]]:
    """Aggregate successful panel cells into conservative per-pair verdict rows."""
    if not cells:
        raise ValueError("HARD ERROR: panel contains zero cells")
    if not math.isfinite(headroom_budget_pct) or headroom_budget_pct < 0:
        raise ValueError("headroom_budget_pct must be a finite value >= 0")

    grouped: Dict[Tuple[str, str], List[Tuple[Dict[str, Any], Dict[str, Any]]]] = defaultdict(list)
    error_cells = 0
    pairs_with_errors: Dict[Tuple[str, str], int] = defaultdict(int)
    malformed_errors: List[str] = []
    for index, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            raise ValueError("HARD ERROR: panel cell %d is not an object" % index)
        try:
            key = _pair_key(cell)
        except ValueError as exc:
            raise ValueError("HARD ERROR: panel cell %d cannot be paired: %s" % (index, exc))
        if cell.get("status") == "error":
            error_cells += 1
            pairs_with_errors[key] += 1
            print("PANEL CELL ERROR pair=%s/%s cell=%s error=%s" % (
                key[0], key[1], cell.get("cell_id", "<missing>"), cell.get("error", "<unspecified>"),
            ), file=sys.stderr)
            continue
        if cell.get("status") != "ok":
            raise ValueError("HARD ERROR: panel cell %d has unknown status %r" % (index, cell.get("status")))
        try:
            decision = evaluate_cell(cell, headroom_budget_pct)
        except ValueError as exc:
            malformed_errors.append("%s/%s: %s" % (key[0], key[1], exc))
            continue
        grouped[key].append((cell, decision))

    if malformed_errors:
        raise ValueError(
            "HARD ERROR: successful panel cells lack decision evidence: "
            + "; ".join(malformed_errors)
        )
    if error_cells:
        print("PANEL_ERRORS cells=%d" % error_cells, file=sys.stderr)
    if not grouped:
        raise ValueError("HARD ERROR: panel contains zero ok cells")

    unevaluated = sorted(key for key in pairs_with_errors if key not in grouped)
    if unevaluated:
        print(
            "pairs_unevaluated=" + json.dumps(
                [{"instrument": instrument, "strategy": strategy}
                 for instrument, strategy in unevaluated],
                sort_keys=True,
            ),
            file=sys.stderr,
        )

    rows: List[Dict[str, Any]] = []
    for key in sorted(grouped):
        pair_cells = grouped[key]
        evaluated = [decision for _, decision in pair_cells]
        failures = {decision["failure"] for decision in evaluated if decision["failure"]}
        if all(decision["new_globex_entry_trades"] == 0 for decision in evaluated):
            verdict = "no_effect"
        elif not failures:
            verdict = "admitted"
        else:
            verdict = next(reason for reason in _FAILURE_PRECEDENCE if reason in failures)

        headrooms = [decision["headroom_consumed_pct"] for decision in evaluated
                     if decision["headroom_consumed_pct"] is not None]
        profits = [decision["net_profit_delta_pct"] for decision in evaluated
                   if decision["net_profit_delta_pct"] is not None]
        cushions = [decision["cushion_usd"] for decision in evaluated
                    if decision["cushion_usd"] is not None]
        rows.append({
            "instrument": key[0],
            "strategy": key[1],
            "verdict": verdict,
            "cell_count": len(evaluated),
            "live_seat_count": sum(d["live_seat_count"] for d in evaluated),
            "bench_count": sum(d["bench_count"] for d in evaluated),
            "worst_dd_increase_usd": max(d["dd_increase_usd"] for d in evaluated),
            "worst_headroom_consumed_pct": max(headrooms) if headrooms else None,
            "worst_net_profit_delta_pct": min(profits) if profits else None,
            "min_cushion_usd": min(cushions) if cushions else None,
            "headroom_budget_pct": headroom_budget_pct,
            "globex_reachable_seats": sum(d["globex_reachable_seats"] for d in evaluated),
            "evidence": {
                "evaluated_cells": [
                    dict(cell, eligibility=decision) for cell, decision in pair_cells
                ],
                "error_cells_for_pair": pairs_with_errors.get(key, 0),
            },
        })

    if not rows:
        raise ValueError("HARD ERROR: panel produced zero evaluable pairs")
    return rows


def _summary(rows: Sequence[Dict[str, Any]]) -> str:
    counts = Counter(row["verdict"] for row in rows)
    return "VERDICTS " + " ".join(
        "%s=%d" % (verdict, counts[verdict]) for verdict in VERDICTS
    ) + " pairs=%d" % len(rows)


def _cushion_coverage_summary(rows: Sequence[Dict[str, Any]]) -> str:
    """Summarize actual evaluability rather than inferred pair outcomes."""
    resolved = 0
    unresolved = 0
    for row in rows:
        evidence = row["evidence"]
        for evaluated in evidence["evaluated_cells"]:
            cushion = evaluated["eligibility"]["cushion_usd"]
            if cushion is None:
                unresolved += 1
            else:
                resolved += 1
    return "cushion_coverage resolved=%d unresolved=%d cells=%d" % (
        resolved,
        unresolved,
        resolved + unresolved,
    )


def _print_table(rows: Sequence[Dict[str, Any]]) -> None:
    print("instrument strategy verdict cells live bench worst_dd_usd worst_headroom_pct min_profit_delta_pct min_cushion_usd globex_seats")
    for row in rows:
        def value(field: str) -> str:
            item = row[field]
            return "n/a" if item is None else "%.6g" % item
        print("{instrument} {strategy} {verdict} {cell_count} {live_seat_count} {bench_count} "
              "{dd} {headroom} {profit} {cushion} {globex_reachable_seats}".format(
                  dd=value("worst_dd_increase_usd"),
                  headroom=value("worst_headroom_consumed_pct"),
                  profit=value("worst_net_profit_delta_pct"),
                  cushion=value("min_cushion_usd"),
                  **row
              ))


def _write_markdown(path: Path, rows: Sequence[Dict[str, Any]], budget: float) -> None:
    lines = [
        "# Trading-day entry eligibility decision (#1390)",
        "",
        "## Rule",
        "",
        "For each cell, the drawdown increase is `(max_dd_new - max_dd_old)` multiplied "
        "by its largest contract size (or one lot for an empty list). Its cushion is the "
        "exported cell-level cushion; older panels without that field use the minimum non-null "
        "live-session trailing drawdown. A missing cushion fails closed. Gate A passes when "
        "drawdown decreases or consumes no more than the headroom budget; "
        "Gate B requires non-negative net-profit delta. Pair verdicts use every evaluated "
        "cell and failure precedence no-cushion, DLL-headroom, then profit-regression. A pair "
        "is no_effect only when every evaluated cell has zero new Globex entries.",
        "",
        "## Policy constant",
        "",
        "`headroom_budget_pct = %.6g`" % budget,
        "",
        "## Per-pair verdicts",
        "",
        "| Instrument | Strategy | Verdict | Cells | Live seats | Bench | Worst DD increase USD | Worst headroom % | Worst profit delta % | Min cushion USD | Globex-reachable seats |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        def value(field: str) -> str:
            value_ = row[field]
            return "n/a" if value_ is None else "%.6g" % value_
        lines.append(
            "| {instrument} | {strategy} | {verdict} | {cell_count} | {live_seat_count} | "
            "{bench_count} | {dd} | {headroom} | {profit} | {cushion} | {globex_reachable_seats} |".format(
                dd=value("worst_dd_increase_usd"),
                headroom=value("worst_headroom_consumed_pct"),
                profit=value("worst_net_profit_delta_pct"),
                cushion=value("min_cushion_usd"),
                **row
            )
        )
    lines.extend(["", "## Summary", "", _summary(rows), _cushion_coverage_summary(rows), ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def _apply(db: Any, rows: Sequence[Dict[str, Any]], panel_source: str) -> None:
    from sqlalchemy import text

    statement = text(
        "INSERT INTO trading_day_entry_eligibility ("
        "instrument,strategy,verdict,cell_count,live_seat_count,bench_count,"
        "worst_dd_increase_usd,worst_headroom_consumed_pct,worst_net_profit_delta_pct,"
        "min_cushion_usd,headroom_budget_pct,globex_reachable_seats,panel_source,evidence,evaluated_at"
        ") VALUES ("
        ":instrument,:strategy,:verdict,:cell_count,:live_seat_count,:bench_count,"
        ":worst_dd_increase_usd,:worst_headroom_consumed_pct,:worst_net_profit_delta_pct,"
        ":min_cushion_usd,:headroom_budget_pct,:globex_reachable_seats,:panel_source,"
        "CAST(:evidence AS jsonb),now()"
        ") ON CONFLICT (instrument,strategy) DO UPDATE SET "
        "verdict=EXCLUDED.verdict,cell_count=EXCLUDED.cell_count,"
        "live_seat_count=EXCLUDED.live_seat_count,bench_count=EXCLUDED.bench_count,"
        "worst_dd_increase_usd=EXCLUDED.worst_dd_increase_usd,"
        "worst_headroom_consumed_pct=EXCLUDED.worst_headroom_consumed_pct,"
        "worst_net_profit_delta_pct=EXCLUDED.worst_net_profit_delta_pct,"
        "min_cushion_usd=EXCLUDED.min_cushion_usd,headroom_budget_pct=EXCLUDED.headroom_budget_pct,"
        "globex_reachable_seats=EXCLUDED.globex_reachable_seats,panel_source=EXCLUDED.panel_source,"
        "evidence=EXCLUDED.evidence,evaluated_at=EXCLUDED.evaluated_at"
    )
    for row in rows:
        params = dict(row, panel_source=panel_source, evidence=json.dumps(row["evidence"], sort_keys=True))
        db.execute(statement, params)
    db.commit()


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate #1390 trading-day entry eligibility")
    parser.add_argument("--panel", required=True, help="JSON output from session_entry_parity_panel.py --cells-file")
    parser.add_argument("--headroom-budget-pct", type=float, default=10.0)
    parser.add_argument("--dry-run", action="store_true", help="Print decisions without DB writes (default)")
    parser.add_argument("--apply", action="store_true", help="Upsert decisions into trading_day_entry_eligibility")
    parser.add_argument("--markdown", default=None, help="Optional decision-document output path")
    args = parser.parse_args(argv)
    if args.dry_run and args.apply:
        parser.error("--dry-run and --apply are mutually exclusive")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        payload = json.loads(Path(args.panel).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("cells"), list):
            raise ValueError("HARD ERROR: --panel must contain a top-level cells list")
        rows = evaluate_cells(payload["cells"], args.headroom_budget_pct)
        _print_table(rows)
        print(_summary(rows))
        print(_cushion_coverage_summary(rows))
        if args.markdown:
            _write_markdown(Path(args.markdown), rows, args.headroom_budget_pct)

        if args.apply:
            # Match session_entry_pairs_export.py's owned SyncSessionLocal idiom.
            engine_root = Path(__file__).resolve().parents[1] / "engine"
            if str(engine_root) not in sys.path:
                sys.path.insert(0, str(engine_root))
            from sqlalchemy import text
            from src.database.connection import SyncSessionLocal

            db = SyncSessionLocal()
            try:
                target = db.execute(text("SELECT current_database(), inet_server_port()")).one()
                print("DB_TARGET database=%s port=%s" % (target[0], target[1]))
                _apply(db, rows, str(args.panel))
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            print("APPLIED pairs=%d" % len(rows))
        else:
            print("DRY_RUN pairs=%d (no database writes)" % len(rows))
        return 0
    except Exception as exc:
        print("ERROR: trading_day_entry_eligibility failed: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
