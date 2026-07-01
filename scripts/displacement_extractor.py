#!/usr/bin/env python3
"""Read-only live execution forensics for bench seats.

The previous extractor was fundamentally broken because it tried to replicate
`execution_verify`'s `classify_trade_tier` by pairing live round-trips against
`runs.raw_results->'trades'`. That source holds the discovery backtest from
2023-2025, while live fills are in 2026. There is no date overlap, so the
time-nearest pairing matched no real trades and every tier or displacement
number from that path was meaningless.

The real `execution_verify` does not read stored backtest trades. It reruns the
backtester over the live window and records verdict fields on `live_strategies`.
That is a state-changing job path. A read-only forensics tool cannot faithfully
reproduce that counterfactual, so this module does honest live-side analysis
only and cross-references the already recorded #736 verdict fields verbatim.

All database access is via a guarded `ssh ralph-live ... psql ... -c "<select>"`
transport. No ORM session is opened and no write-path verifier is imported.
"""
from __future__ import annotations

import argparse
import json
import math
import shlex
import subprocess
import sys
import types
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional

FIELD_SEP = "\x1f"
NULL_TOKEN = "\x1e"
LIVE_FLOOR_DATE = "2026-03-25"

# #580 coverage signature: if this much of the reconstructed live population
# only has one usable side, coverage/reconstruction is the dominant problem.
COVERAGE_GAP_SINGLE_LEG_FRACTION = 0.40

# A genuine two-leg round-trip with per-contract P&L at or below this default
# is counted as large adverse live execution. Override with --adverse-threshold.
DEFAULT_ADVERSE_THRESHOLD = -50.0

# Secondary label bars. The large-adverse count is the primary signal; these
# catch broad but less spiky live slippage distributions.
MATERIAL_ADVERSE_P50 = -10.0
MATERIAL_ADVERSE_P90 = -25.0

DEFAULT_WORST_N = 5

if __name__ not in sys.modules:
    sys.modules[__name__] = types.ModuleType(__name__)


@dataclass(frozen=True)
class SeatInfo:
    id: int
    winner_id: Optional[str]
    run_id: Optional[str]
    strategy_type_id: Optional[str]
    instrument_id: Optional[str]
    tick_size: Optional[float]
    contract_size: Optional[float]
    recorded_matched_trades: int
    recorded_t0_count: int
    recorded_t1_count: int
    recorded_t2_count: int
    recorded_pnl_gap: Optional[float]
    recorded_execution_status: Optional[str]


@dataclass(frozen=True)
class LiveFillRow:
    position_id: str
    position_quantity: Any
    opened_at: Optional[datetime]
    closed_at: Optional[datetime]
    nt_time: Optional[datetime]
    side: Optional[str]
    price: Any
    fill_quantity: Any


@dataclass(frozen=True)
class RoundTrip:
    position_id: str
    classification: str
    opened_at: Optional[datetime]
    closed_at: Optional[datetime]
    action: Optional[str]
    size: Optional[float]
    entry_side: Optional[str]
    exit_side: Optional[str]
    entry_price: Optional[float]
    exit_price: Optional[float]
    entry_quantity: float
    exit_quantity: float
    usable_fill_count: int
    pnl: Optional[float]
    pnl_per_contract: Optional[float]
    ticks_moved: Optional[float]


@dataclass(frozen=True)
class WorstRoundTrip:
    position_id: str
    opened_at: Optional[datetime]
    action: Optional[str]
    size: Optional[float]
    entry_price: float
    exit_price: float
    ticks_moved: Optional[float]
    pnl: float
    pnl_per_contract: float


@dataclass(frozen=True)
class SeatReport:
    seat_id: int
    label: str
    reason: str
    winner_id: Optional[str]
    run_id: Optional[str]
    strategy_type_id: Optional[str]
    instrument_id: Optional[str]
    tick_size: Optional[float]
    live_roundtrips: int
    genuine_two_leg_count: int
    single_leg_count: int
    zero_fill_count: int
    single_leg_fraction: float
    pnl_per_contract_stats: dict[str, Optional[float]]
    large_adverse_count: int
    adverse_threshold: float
    recorded_matched_trades: int
    recorded_t0_count: int
    recorded_t1_count: int
    recorded_t2_count: int
    recorded_pnl_gap: Optional[float]
    recorded_execution_status: Optional[str]
    worst_roundtrips: list[WorstRoundTrip]
    notes: list[str]


def _norm_side(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in {"buy", "b", "long"}:
        return "buy"
    if raw in {"sell", "s", "short"}:
        return "sell"
    return None


def _epoch_seconds(value: Any) -> Optional[float]:
    if not isinstance(value, datetime):
        return None
    dt = value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_finite_number(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def _median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    vals = sorted(values)
    mid = len(vals) // 2
    if len(vals) % 2 == 1:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def _parse_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if not _is_finite_number(value):
        return None
    return float(value)


def _parse_positive_float(value: Any) -> Optional[float]:
    parsed = _parse_float(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value

    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        try:
            parsed = datetime.strptime(raw.split(".")[0], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def _quote_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _sid_literal(value: int) -> str:
    sid = _parse_int(value)
    if sid is None or sid < 0:
        raise ValueError(f"invalid strategy id: {value!r}")
    return str(sid)


def _run_select(sql: str) -> list[list[Optional[str]]]:
    stripped = sql.strip()
    if not (stripped.upper().startswith("SELECT ") or stripped.upper().startswith("WITH ")):
        raise ValueError("database command must start with SELECT or WITH")

    remote = (
        "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph "
        f"-At -F {shlex.quote(FIELD_SEP)} -P null={shlex.quote(NULL_TOKEN)} "
        f"-c {shlex.quote(stripped)}"
    )
    proc = subprocess.run(
        ["ssh", "dora", remote],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        raise RuntimeError(stderr or f"psql exited {proc.returncode}")

    rows: list[list[Optional[str]]] = []
    # Split on "\n" only — NOT str.splitlines(), which also breaks on the ASCII
    # FS/GS/RS control chars (\x1c-\x1e) we use as the psql NULL/field tokens. With
    # splitlines() any row containing a NULL field (e.g. pnl_gap=NULL) is torn into
    # fragments, fails downstream field-count checks, and is silently dropped.
    for line in proc.stdout.split("\n"):
        line = line.rstrip("\r")
        if line == "":
            continue
        rows.append([None if part == NULL_TOKEN else part for part in line.split(FIELD_SEP)])
    return rows


def _load_seats(strategy_id: Optional[int]) -> list[SeatInfo]:
    base_select = (
        "SELECT ls.id::text, ls.winner_id::text, w.run_id::text, "
        "w.strategy_type_id::text, w.instrument_id::text, i.tick_size::text, "
        "ls.contract_size::text, COALESCE(ls.matched_trades, 0)::text, "
        "COALESCE(ls.t0_count, 0)::text, COALESCE(ls.t1_count, 0)::text, "
        "COALESCE(ls.t2_count, 0)::text, ls.pnl_gap::text, "
        "ls.execution_status::text "
        "FROM live_strategies ls "
        "LEFT JOIN winners w ON ls.winner_id = w.id "
        "LEFT JOIN instruments i ON w.instrument_id = i.id "
    )
    if strategy_id is None:
        sql = (
            base_select
            + "WHERE ls.role = 'bench' AND COALESCE(ls.matched_trades, 0) > 0 "
            "ORDER BY ls.id"
        )
    else:
        sql = base_select + f"WHERE ls.id = {_sid_literal(strategy_id)} ORDER BY ls.id"

    seats: list[SeatInfo] = []
    for row in _run_select(sql):
        if len(row) < 13:
            continue
        sid = _parse_int(row[0])
        if sid is None:
            continue
        seats.append(
            SeatInfo(
                id=sid,
                winner_id=row[1],
                run_id=row[2],
                strategy_type_id=row[3],
                instrument_id=row[4],
                tick_size=_parse_float(row[5]),
                contract_size=_parse_float(row[6]),
                recorded_matched_trades=_parse_int(row[7]) or 0,
                recorded_t0_count=_parse_int(row[8]) or 0,
                recorded_t1_count=_parse_int(row[9]) or 0,
                recorded_t2_count=_parse_int(row[10]) or 0,
                recorded_pnl_gap=_parse_float(row[11]),
                recorded_execution_status=row[12],
            )
        )
    return seats


def _load_live_fill_rows(strategy_id: int) -> list[LiveFillRow]:
    sql = (
        "SELECT lp.id::text AS position_id, lp.quantity::text AS position_quantity, "
        "lp.opened_at::text AS opened_at, lp.closed_at::text AS closed_at, "
        "ne.nt_time::text AS nt_time, ne.side::text AS side, ne.price::text AS price, "
        "ne.quantity::text AS fill_quantity "
        "FROM nt_executions ne "
        "JOIN live_positions lp ON ne.matched_position_id = lp.id "
        f"WHERE lp.live_strategy_id = {_sid_literal(strategy_id)} "
        f"AND lp.opened_at >= {_quote_sql_literal(LIVE_FLOOR_DATE)} "
        "ORDER BY lp.id, ne.nt_time"
    )
    rows: list[LiveFillRow] = []
    for row in _run_select(sql):
        if len(row) < 8 or row[0] is None:
            continue
        rows.append(
            LiveFillRow(
                position_id=str(row[0]),
                position_quantity=row[1],
                opened_at=_parse_datetime(row[2]),
                closed_at=_parse_datetime(row[3]),
                nt_time=_parse_datetime(row[4]),
                side=row[5],
                price=row[6],
                fill_quantity=row[7],
            )
        )
    return rows


def _side_weighted_price(
    fills: list[LiveFillRow],
    side: str,
) -> tuple[Optional[float], float, int]:
    total_quantity = 0.0
    total_price_quantity = 0.0
    usable_count = 0

    for fill in fills:
        if _norm_side(fill.side) != side:
            continue
        price = _parse_float(fill.price)
        quantity = _parse_positive_float(fill.fill_quantity)
        if price is None or quantity is None:
            continue
        total_quantity += quantity
        total_price_quantity += price * quantity
        usable_count += 1

    if total_quantity <= 0:
        return None, 0.0, usable_count
    return total_price_quantity / total_quantity, total_quantity, usable_count


def _position_action_and_size(value: Any) -> tuple[Optional[str], Optional[float]]:
    quantity = _parse_float(value)
    if quantity is None or quantity == 0:
        return None, None
    if quantity > 0:
        return "long", abs(quantity)
    return "short", abs(quantity)


def _tick_move(entry_price: Optional[float], exit_price: Optional[float], tick_size: Optional[float]) -> Optional[float]:
    if entry_price is None or exit_price is None:
        return None
    finite_tick = _parse_positive_float(tick_size)
    if finite_tick is None:
        return None
    return (exit_price - entry_price) / finite_tick


def _roundtrip_pnl(
    action: Optional[str],
    size: Optional[float],
    entry_price: Optional[float],
    exit_price: Optional[float],
) -> tuple[Optional[float], Optional[float]]:
    if action not in {"long", "short"} or size is None or size <= 0:
        return None, None
    if entry_price is None or exit_price is None:
        return None, None
    sign = 1.0 if action == "long" else -1.0
    pnl = (exit_price - entry_price) * sign * size
    return pnl, pnl / size


def reconstruct_live_roundtrips(rows: list[LiveFillRow], tick_size: Optional[float] = None) -> list[RoundTrip]:
    grouped: dict[str, list[LiveFillRow]] = {}
    for row in rows:
        if not row.position_id:
            continue
        grouped.setdefault(str(row.position_id), []).append(row)

    roundtrips: list[RoundTrip] = []
    for position_id, fills in grouped.items():
        ordered = sorted(
            fills,
            key=lambda row: (
                _epoch_seconds(row.nt_time) if _epoch_seconds(row.nt_time) is not None else float("inf"),
                row.position_id,
            ),
        )
        first = ordered[0]
        action, size = _position_action_and_size(first.position_quantity)

        if action == "long":
            entry_side = "buy"
            exit_side = "sell"
        elif action == "short":
            entry_side = "sell"
            exit_side = "buy"
        else:
            entry_side = None
            exit_side = None

        usable_fill_count = 0
        for fill in ordered:
            if _norm_side(fill.side) is not None and _parse_float(fill.price) is not None:
                if _parse_positive_float(fill.fill_quantity) is not None:
                    usable_fill_count += 1

        if entry_side is None or exit_side is None:
            entry_price = None
            exit_price = None
            entry_quantity = 0.0
            exit_quantity = 0.0
            classification = "zero_fill" if usable_fill_count == 0 else "single_leg"
        else:
            entry_price, entry_quantity, entry_count = _side_weighted_price(ordered, entry_side)
            exit_price, exit_quantity, exit_count = _side_weighted_price(ordered, exit_side)
            if entry_count > 0 and exit_count > 0 and entry_price is not None and exit_price is not None:
                classification = "genuine_two_leg"
            elif usable_fill_count == 0:
                classification = "zero_fill"
            else:
                classification = "single_leg"

        pnl, pnl_per_contract = _roundtrip_pnl(action, size, entry_price, exit_price)
        roundtrips.append(
            RoundTrip(
                position_id=position_id,
                classification=classification,
                opened_at=first.opened_at,
                closed_at=first.closed_at,
                action=action,
                size=size,
                entry_side=entry_side,
                exit_side=exit_side,
                entry_price=entry_price,
                exit_price=exit_price,
                entry_quantity=entry_quantity,
                exit_quantity=exit_quantity,
                usable_fill_count=usable_fill_count,
                pnl=pnl,
                pnl_per_contract=pnl_per_contract,
                ticks_moved=_tick_move(entry_price, exit_price, tick_size),
            )
        )

    return sorted(
        roundtrips,
        key=lambda rt: (
            _epoch_seconds(rt.opened_at) if _epoch_seconds(rt.opened_at) is not None else float("inf"),
            rt.position_id,
        ),
    )


def _percentile(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    if q < 0 or q > 1:
        raise ValueError(f"percentile q must be between 0 and 1: {q!r}")
    vals = sorted(values)
    if len(vals) == 1:
        return vals[0]
    index = q * (len(vals) - 1)
    low = int(math.floor(index))
    high = min(low + 1, len(vals) - 1)
    return vals[low] + (vals[high] - vals[low]) * (index - low)


def pnl_per_contract_stats(roundtrips: list[RoundTrip]) -> dict[str, Optional[float]]:
    values = [
        rt.pnl_per_contract
        for rt in roundtrips
        if rt.classification == "genuine_two_leg" and rt.pnl_per_contract is not None
    ]
    if not values:
        return {"count": 0.0, "p50": None, "p90": None, "min": None, "max": None}
    return {
        "count": float(len(values)),
        "p50": _median(values),
        "p90": _percentile(values, 0.90),
        "min": min(values),
        "max": max(values),
    }


def worst_roundtrips(roundtrips: list[RoundTrip], worst_n: int) -> list[WorstRoundTrip]:
    if worst_n <= 0:
        return []
    eligible = [
        rt
        for rt in roundtrips
        if (
            rt.classification == "genuine_two_leg"
            and rt.entry_price is not None
            and rt.exit_price is not None
            and rt.pnl is not None
            and rt.pnl_per_contract is not None
        )
    ]
    ordered = sorted(eligible, key=lambda rt: (rt.pnl_per_contract or 0.0, rt.position_id))
    return [
        WorstRoundTrip(
            position_id=rt.position_id,
            opened_at=rt.opened_at,
            action=rt.action,
            size=rt.size,
            entry_price=float(rt.entry_price),
            exit_price=float(rt.exit_price),
            ticks_moved=rt.ticks_moved,
            pnl=float(rt.pnl),
            pnl_per_contract=float(rt.pnl_per_contract),
        )
        for rt in ordered[:worst_n]
    ]


def label_forensics(
    *,
    total_roundtrips: int,
    single_leg_fraction: float,
    large_adverse_count: int,
    stats: dict[str, Optional[float]],
) -> tuple[str, str]:
    if total_roundtrips == 0:
        return "no-live-rts", "no reconstructed live round-trips from matched fill rows"
    if single_leg_fraction >= COVERAGE_GAP_SINGLE_LEG_FRACTION:
        return (
            "coverage-gap",
            f"single-leg fraction {single_leg_fraction:.1%} >= {COVERAGE_GAP_SINGLE_LEG_FRACTION:.0%}",
        )

    p50 = stats.get("p50")
    p90 = stats.get("p90")
    if large_adverse_count > 0:
        return "adverse-real", f"{large_adverse_count} genuine round-trip(s) crossed the adverse threshold"
    if p50 is not None and p50 <= MATERIAL_ADVERSE_P50:
        return "adverse-real", f"median per-contract P&L {p50:.2f} <= {MATERIAL_ADVERSE_P50:.2f}"
    if p90 is not None and p90 <= MATERIAL_ADVERSE_P90:
        return "adverse-real", f"p90 per-contract P&L {p90:.2f} <= {MATERIAL_ADVERSE_P90:.2f}"
    return "clean", "low single-leg fraction and no material adverse live P&L magnitude"


def build_seat_report(
    seat: SeatInfo,
    roundtrips: list[RoundTrip],
    *,
    adverse_threshold: float = DEFAULT_ADVERSE_THRESHOLD,
    worst_n: int = DEFAULT_WORST_N,
) -> SeatReport:
    total = len(roundtrips)
    genuine = [rt for rt in roundtrips if rt.classification == "genuine_two_leg"]
    single_leg_count = sum(1 for rt in roundtrips if rt.classification == "single_leg")
    zero_fill_count = sum(1 for rt in roundtrips if rt.classification == "zero_fill")
    single_leg_fraction = (single_leg_count / total) if total else 0.0
    stats = pnl_per_contract_stats(roundtrips)
    large_adverse_count = sum(
        1
        for rt in genuine
        if rt.pnl_per_contract is not None and rt.pnl_per_contract <= adverse_threshold
    )
    label, reason = label_forensics(
        total_roundtrips=total,
        single_leg_fraction=single_leg_fraction,
        large_adverse_count=large_adverse_count,
        stats=stats,
    )

    notes: list[str] = []
    if zero_fill_count:
        notes.append(f"{zero_fill_count} position group(s) had no usable fill rows")
    if seat.tick_size is None or seat.tick_size <= 0:
        notes.append("missing finite positive tick_size; ticks_moved is absent")

    return SeatReport(
        seat_id=seat.id,
        label=label,
        reason=reason,
        winner_id=seat.winner_id,
        run_id=seat.run_id,
        strategy_type_id=seat.strategy_type_id,
        instrument_id=seat.instrument_id,
        tick_size=seat.tick_size,
        live_roundtrips=total,
        genuine_two_leg_count=len(genuine),
        single_leg_count=single_leg_count,
        zero_fill_count=zero_fill_count,
        single_leg_fraction=single_leg_fraction,
        pnl_per_contract_stats=stats,
        large_adverse_count=large_adverse_count,
        adverse_threshold=adverse_threshold,
        recorded_matched_trades=seat.recorded_matched_trades,
        recorded_t0_count=seat.recorded_t0_count,
        recorded_t1_count=seat.recorded_t1_count,
        recorded_t2_count=seat.recorded_t2_count,
        recorded_pnl_gap=seat.recorded_pnl_gap,
        recorded_execution_status=seat.recorded_execution_status,
        worst_roundtrips=worst_roundtrips(roundtrips, worst_n),
        notes=notes,
    )


def analyze_seat(
    seat: SeatInfo,
    *,
    adverse_threshold: float = DEFAULT_ADVERSE_THRESHOLD,
    worst_n: int = DEFAULT_WORST_N,
) -> SeatReport:
    rows = _load_live_fill_rows(seat.id)
    roundtrips = reconstruct_live_roundtrips(rows, seat.tick_size)
    return build_seat_report(
        seat,
        roundtrips,
        adverse_threshold=adverse_threshold,
        worst_n=worst_n,
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (SeatReport, WorstRoundTrip, RoundTrip, SeatInfo)):
        return asdict(value)
    return str(value)


def _fmt_float(value: Optional[float], digits: int = 2) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}"


def render_human(reports: list[SeatReport]) -> str:
    lines: list[str] = []
    lines.append("LIVE EXECUTION FORENSICS")
    lines.append("=" * 78)
    if not reports:
        lines.append("No matching bench seats found.")
        return "\n".join(lines)

    split: dict[str, int] = {}
    for report in reports:
        split[report.label] = split.get(report.label, 0) + 1
    lines.append(
        "Label split: "
        + " | ".join(
            f"{label} {count}/{len(reports)} ({count / len(reports):.1%})"
            for label, count in sorted(split.items())
        )
    )
    lines.append("")
    lines.append(
        "seat  label          single_leg  genuine  live_p50  matched  t0/t1/t2  "
        "pnl_gap   status"
    )
    lines.append("-" * 108)
    for report in reports:
        stats = report.pnl_per_contract_stats
        lines.append(
            f"{report.seat_id:<5} {report.label:<14} "
            f"{report.single_leg_fraction:>9.1%} "
            f"{report.genuine_two_leg_count:>8} "
            f"{_fmt_float(stats.get('p50'), 2):>8} "
            f"{report.recorded_matched_trades:>7} "
            f"{report.recorded_t0_count}/{report.recorded_t1_count}/{report.recorded_t2_count:<5} "
            f"{_fmt_float(report.recorded_pnl_gap, 2):>8} "
            f"{report.recorded_execution_status or '-'}"
        )

    lines.append("")
    for report in reports:
        lines.append(f"Seat {report.seat_id}: {report.reason}")
        lines.append(
            f"  coverage: genuine={report.genuine_two_leg_count}, "
            f"single_leg={report.single_leg_count}, zero_fill={report.zero_fill_count}, "
            f"total={report.live_roundtrips}"
        )
        stats = report.pnl_per_contract_stats
        lines.append(
            "  live per-contract pnl: "
            f"count={int(stats.get('count') or 0)}, "
            f"p50={_fmt_float(stats.get('p50'), 2)}, "
            f"p90={_fmt_float(stats.get('p90'), 2)}, "
            f"min={_fmt_float(stats.get('min'), 2)}, "
            f"max={_fmt_float(stats.get('max'), 2)}, "
            f"large_adverse={report.large_adverse_count} <= {report.adverse_threshold:.2f}"
        )
        lines.append(
            "  recorded #736: "
            f"matched={report.recorded_matched_trades}, "
            f"t0={report.recorded_t0_count}, t1={report.recorded_t1_count}, "
            f"t2={report.recorded_t2_count}, "
            f"pnl_gap={_fmt_float(report.recorded_pnl_gap, 2)}, "
            f"status={report.recorded_execution_status or '-'}"
        )
        if report.worst_roundtrips:
            lines.append("  worst round-trips:")
            for rt in report.worst_roundtrips:
                lines.append(
                    f"    {rt.position_id}: entry={rt.entry_price:.4f}, "
                    f"exit={rt.exit_price:.4f}, ticks={_fmt_float(rt.ticks_moved, 2)}, "
                    f"pnl={rt.pnl:.2f}, per_contract={rt.pnl_per_contract:.2f}"
                )
        if report.notes:
            for note in report.notes:
                lines.append(f"  note: {note}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only live-fill forensics for bench/live_strategy seats.",
    )
    parser.add_argument("--strategy-id", type=int, help="single live_strategies.id to inspect")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--adverse-threshold",
        type=float,
        default=DEFAULT_ADVERSE_THRESHOLD,
        help=(
            "per-contract P&L threshold for counting large adverse genuine round-trips "
            f"(default: {DEFAULT_ADVERSE_THRESHOLD})"
        ),
    )
    parser.add_argument(
        "--worst-n",
        type=int,
        default=DEFAULT_WORST_N,
        help=f"number of worst genuine round-trips to show (default: {DEFAULT_WORST_N})",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    adverse_threshold = _parse_float(args.adverse_threshold)
    if adverse_threshold is None:
        raise ValueError(f"invalid adverse threshold: {args.adverse_threshold!r}")
    worst_n = _parse_int(args.worst_n)
    if worst_n is None or worst_n < 0:
        raise ValueError(f"invalid worst-n: {args.worst_n!r}")

    seats = _load_seats(args.strategy_id)
    if args.strategy_id is not None and not seats:
        payload = {"reports": [], "notes": [f"strategy_id {args.strategy_id} not found"]}
        if args.json:
            print(json.dumps(payload, indent=2, default=_json_default))
        else:
            print(render_human([]))
            print(f"strategy_id {args.strategy_id} not found")
        return 0

    reports = [
        analyze_seat(seat, adverse_threshold=adverse_threshold, worst_n=worst_n)
        for seat in seats
    ]
    if args.json:
        print(json.dumps({"reports": reports}, indent=2, default=_json_default))
    else:
        print(render_human(reports))
    return 0


if __name__ == "__main__":
    sys.exit(main())
