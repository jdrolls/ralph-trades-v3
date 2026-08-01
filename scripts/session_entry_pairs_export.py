#!/usr/bin/env python3
"""Export the live-seat and forward-test-bench parity-panel population (#1390)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Match scripts/execution_verify.py's entrypoint setup and owned DB-session idiom.
ENGINE_ROOT = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.core.apex import ApexPhaseSimulator
from src.core.firm_configs import get_firm_config
from src.strategies import STRATEGY_REGISTRY

# This is the executor-mirror resolver used by execution_verify.  Import only after
# engine is on sys.path, so its lazy ``src.live.session`` import has the same context.
from execution_verify import _resolve_live_session


# prop_farm_accounts.status_check defines blown/closed as terminal. Historical
# blown/closed rows are intentionally excluded: a replacement account on the same sim master
# is normal history, not competing current account authority.
_LIVE_SEAT_QUERY = """
WITH eligible_live_seats AS (
    SELECT ls.id, ls.winner_id, ls.sim_account_id, ls.session_start, ls.session_end,
           ls.trading_days, ls.contract_size
      FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.is_enabled AND sa.is_active
),
live_winner_ids AS (
    SELECT DISTINCT winner_id AS id
      FROM eligible_live_seats
),
active_bench_rows AS (
    SELECT b.id, b.winner_id, b.firm
      FROM forward_test_bench b
     WHERE b.status IN ('testing', 'graduated')
),
bench_winner_ids AS (
    SELECT DISTINCT winner_id AS id
      FROM active_bench_rows
),
bench_details AS (
    SELECT winner_id,
           COUNT(*)::integer AS bench_count,
           jsonb_agg(
               jsonb_build_object('bench_id', id, 'firm', firm)
               ORDER BY id
           ) AS bench_candidates
      FROM active_bench_rows
     GROUP BY winner_id
),
selected_winners AS (
    SELECT id FROM live_winner_ids
    UNION
    SELECT id FROM bench_winner_ids
)
SELECT w.id AS winner_id,
       w.instrument_id,
       w.strategy_type_id,
       w.parameters,
       w.base_timeframe,
       EXISTS (SELECT 1 FROM live_winner_ids lw WHERE lw.id = w.id) AS has_live_seat,
       EXISTS (SELECT 1 FROM bench_winner_ids bw WHERE bw.id = w.id) AS has_ft_bench,
       COALESCE(bd.bench_count, 0) AS bench_count,
       bd.bench_candidates,
       ls.id AS strategy_id,
       ls.session_start,
       ls.session_end,
       ls.trading_days,
       ls.contract_size,
       pfa.candidates AS prop_farm_candidates
  FROM selected_winners sw
  JOIN winners w ON w.id = sw.id
  LEFT JOIN bench_details bd ON bd.winner_id = w.id
  LEFT JOIN eligible_live_seats ls ON ls.winner_id = w.id
  LEFT JOIN LATERAL (
      SELECT jsonb_agg(
                 jsonb_build_object(
                     'pfa_id', pfa.id,
                     'firm', pfa.firm,
                     'account_size', pfa.account_size,
                     'status', pfa.status
                 )
                 ORDER BY pfa.id
             ) AS candidates
        FROM prop_farm_accounts pfa
       WHERE pfa.sim_account_id = ls.sim_account_id
         AND pfa.status NOT IN ('blown', 'closed')
  ) pfa ON TRUE
 ORDER BY w.instrument_id, w.strategy_type_id, w.id, ls.id
"""

# forward_test_config has no account-size column (its schema defines only bench capacity
# controls). The forward-test fleet is configured as 50K accounts in firm_configs.py.
_BENCH_ACCOUNT_SIZE = 50000


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row._mapping.get(key, default)
    except AttributeError:
        pass
    try:
        return row.get(key, default)
    except AttributeError:
        pass
    return getattr(row, key, default)


def _as_params(value: Any) -> Optional[Dict[str, Any]]:
    """Return jsonb parameters without fabricating an empty parameter set."""
    if isinstance(value, dict):
        return value if value else None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) and parsed else None
    return None


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _globex_reachable(session: Any) -> bool:
    """Use SessionConfig.can_enter(), including its wrap and executor semantics.

    Sampling every minute of [18:00, 24:00) across one complete Monday--Sunday
    week asks the SessionConfig itself about both its trading-day and overnight
    semantics.  It deliberately does not reproduce the wrap comparison here.
    """
    week_start = datetime(2024, 1, 1, tzinfo=None)  # Monday; dates are irrelevant.
    for day_offset in range(7):
        day = week_start + timedelta(days=day_offset)
        for minute in range(18 * 60, 24 * 60):
            candidate = day.replace(
                hour=minute // 60, minute=minute % 60, second=0, microsecond=0
            )
            if session.can_enter(candidate):
                return True
    return False


def _resolve_cushion(firm: Any, account_size: Any) -> Tuple[Optional[str], Optional[int], Optional[float], Optional[str]]:
    """Resolve a firm/account-size pair to its authoritative configured cushion."""
    if firm is None or not str(firm).strip():
        return None, None, None, "missing_firm"
    try:
        size = int(account_size)
    except (TypeError, ValueError):
        return None, None, None, "missing_or_invalid_account_size"
    try:
        config = get_firm_config(str(firm), size)
        return str(firm), size, float(config.trailing_drawdown), None
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return None, None, None, "firm_config_unresolved: %s" % exc


def _as_candidate_list(value: Any, label: str) -> List[Dict[str, Any]]:
    """Validate a JSONB candidate list before it informs a money-path cushion."""
    if value is None:
        return []
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise RuntimeError("invalid %s JSONB: %s" % (label, exc))
    if not isinstance(parsed, list):
        raise RuntimeError("invalid %s JSONB: expected array" % label)
    candidates: List[Dict[str, Any]] = []
    for candidate in parsed:
        if not isinstance(candidate, dict):
            raise RuntimeError("invalid %s JSONB: array entry is not an object" % label)
        candidates.append(candidate)
    return candidates


def _resolve_candidate_cushion(
    candidates: Sequence[Dict[str, Any]], source: str, default_account_size: Optional[int] = None,
) -> Tuple[Optional[str], Optional[int], Optional[float], Optional[str]]:
    """Resolve every candidate, choosing the minimum drawdown only when all are known."""
    if not candidates:
        return None, None, None, "no_%s_candidates" % source

    resolved: List[Tuple[str, int, float, Dict[str, Any]]] = []
    failures: List[str] = []
    for candidate in candidates:
        firm, account_size, trailing_drawdown, reason = _resolve_cushion(
            candidate.get("firm"),
            candidate.get("account_size", default_account_size),
        )
        if reason is not None or firm is None or account_size is None or trailing_drawdown is None:
            failures.append("%s=%s" % (candidate.get("pfa_id", candidate.get("bench_id", "unknown")), reason))
        else:
            resolved.append((firm, account_size, trailing_drawdown, candidate))

    # An unknown concurrent account could be tighter than the known one. Do not let
    # a partially resolved fan-out fabricate a permissive cushion.
    if failures:
        return None, None, None, "%s_cushion_unresolved: %s" % (source, "; ".join(failures))
    if not resolved:
        return None, None, None, "no_resolvable_%s_candidates" % source

    firm, account_size, trailing_drawdown, _ = min(
        resolved,
        key=lambda item: (item[2], item[0], item[1], str(item[3].get("pfa_id", item[3].get("bench_id", "")))),
    )
    return firm, account_size, trailing_drawdown, None


def _load_rows() -> List[Any]:
    """Load the complete read-only source population using execution_verify's session idiom."""
    from sqlalchemy import text
    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    try:
        # The exporter must never become a mutation path, including by future query edits.
        db.execute(text("SET TRANSACTION READ ONLY"))
        return db.execute(text(_LIVE_SEAT_QUERY)).fetchall()
    finally:
        db.close()


def _group_rows(rows: Sequence[Any]) -> List[Tuple[str, List[Any]]]:
    grouped: Dict[str, List[Any]] = {}
    for row in rows:
        winner_id = _row_get(row, "winner_id")
        if winner_id is None:
            raise RuntimeError("enumeration returned a row without winners.id")
        grouped.setdefault(str(winner_id), []).append(row)
    return sorted(grouped.items(), key=lambda item: item[0])


def _cell_from_rows(
    winner_id: str,
    rows: Sequence[Any],
    cushion_unresolved: List[Dict[str, Any]],
    seat_cushion_unresolved: List[Dict[str, Any]],
    cushion_ambiguous: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    first = rows[0]
    instrument_id = _row_get(first, "instrument_id")
    strategy = _row_get(first, "strategy_type_id")
    params = _as_params(_row_get(first, "parameters"))
    timeframe = _row_get(first, "base_timeframe")

    if not instrument_id or not str(instrument_id).strip():
        return None, "missing instrument_id"
    instrument = str(instrument_id).split(".", 1)[0].upper()
    if instrument not in ApexPhaseSimulator.INSTRUMENT_CONFIG:
        return None, "no ApexPhaseSimulator.INSTRUMENT_CONFIG entry for %s" % instrument
    if not strategy or str(strategy) not in STRATEGY_REGISTRY:
        return None, "unknown strategy not in registry: %r" % strategy
    if params is None:
        return None, "NULL, empty, or non-object winners.parameters"
    if not timeframe or not str(timeframe).strip():
        return None, "missing winners.base_timeframe"

    has_live = bool(_row_get(first, "has_live_seat"))
    has_bench = bool(_row_get(first, "has_ft_bench"))
    sources = []
    if has_live:
        sources.append("live_seat")
    if has_bench:
        sources.append("ft_bench")
    if not sources:
        return None, "winner was not assigned a live-seat or FT-bench source"

    bench_candidates = _as_candidate_list(_row_get(first, "bench_candidates"), "bench_candidates")
    bench_firms = sorted({
        candidate["firm"].strip()
        for candidate in bench_candidates
        if isinstance(candidate.get("firm"), str) and candidate["firm"].strip()
    })
    rows_by_strategy_id: Dict[Any, List[Any]] = {}
    for row in rows:
        strategy_id = _row_get(row, "strategy_id")
        if strategy_id is not None:
            rows_by_strategy_id.setdefault(strategy_id, []).append(row)

    live_sessions: List[Dict[str, Any]] = []
    cell_seat_cushion_unresolved: List[Dict[str, Any]] = []
    for strategy_id, strategy_rows in rows_by_strategy_id.items():
        strategy_row = strategy_rows[0]
        session = _resolve_live_session({
            "id": strategy_id,
            "session_start": _row_get(strategy_row, "session_start"),
            "session_end": _row_get(strategy_row, "session_end"),
            "trading_days": _row_get(strategy_row, "trading_days"),
        })
        if session is None:
            return None, "unable to resolve executor live session for strategy_id=%s" % strategy_id

        prop_farm_candidates: List[Dict[str, Any]] = []
        for candidate_row in strategy_rows:
            for candidate in _as_candidate_list(
                _row_get(candidate_row, "prop_farm_candidates"), "prop_farm_candidates"
            ):
                if candidate not in prop_farm_candidates:
                    prop_farm_candidates.append(candidate)

        cushion_source: Optional[str] = None
        if prop_farm_candidates:
            # More than one current account is anomalous but not grounds to erase the
            # live seat. Resolve conservatively to the tightest configured drawdown.
            if len(prop_farm_candidates) > 1:
                cushion_ambiguous.append({
                    "strategy_id": strategy_id,
                    "candidate_rows": prop_farm_candidates,
                })
            firm, account_size, trailing_drawdown, cushion_reason = _resolve_candidate_cushion(
                prop_farm_candidates, "prop_farm_account"
            )
            if cushion_reason is None:
                cushion_source = "prop_farm_account"
        elif bench_candidates:
            # forward_test_config's actual schema has no account-size column. Its bench
            # population therefore uses the 50K configured firm account size.
            firm, account_size, trailing_drawdown, cushion_reason = _resolve_candidate_cushion(
                bench_candidates, "ft_bench_firm", _BENCH_ACCOUNT_SIZE
            )
            if cushion_reason is None:
                cushion_source = "ft_bench_firm"
        else:
            firm, account_size, trailing_drawdown = None, None, None
            cushion_reason = "missing_non_terminal_prop_farm_account_or_active_ft_bench"

        if cushion_reason is not None:
            cell_seat_cushion_unresolved.append({"strategy_id": strategy_id, "reason": cushion_reason})
        live_sessions.append({
            "strategy_id": strategy_id,
            "session_start": str(session.start_time),
            "session_end": str(session.end_time),
            "trading_days": ",".join(session.trading_days),
            "contract_size": _as_float(_row_get(strategy_row, "contract_size")),
            "firm": firm,
            "account_size": account_size,
            "trailing_drawdown": trailing_drawdown,
            "cushion_source": cushion_source,
            "globex_reachable": _globex_reachable(session),
        })

    contract_sizes = sorted({
        session["contract_size"] for session in live_sessions
        if session["contract_size"] is not None
    })

    # Resolve the bench tier independently of live seats. A bench-only winner has no
    # live_sessions entry, but is still exposed to its active bench firm's DLL.
    bench_cushion: Optional[float] = None
    bench_cushion_reason: Optional[str] = None
    if bench_candidates:
        _, _, bench_cushion, bench_cushion_reason = _resolve_candidate_cushion(
            bench_candidates, "ft_bench_firm", _BENCH_ACCOUNT_SIZE
        )

    cushion_candidates: List[Tuple[float, str]] = []
    for live_session in live_sessions:
        trailing_drawdown = live_session["trailing_drawdown"]
        source = live_session["cushion_source"]
        if trailing_drawdown is not None and source is not None:
            cushion_candidates.append((trailing_drawdown, source))
    if bench_cushion is not None:
        cushion_candidates.append((bench_cushion, "ft_bench_firm"))

    cushion_usd: Optional[float] = None
    cushion_source: Optional[str] = None
    if cushion_candidates:
        cushion_usd = min(candidate[0] for candidate in cushion_candidates)
        winning_sources = {
            source for value, source in cushion_candidates if value == cushion_usd
        }
        cushion_source = (
            next(iter(winning_sources)) if len(winning_sources) == 1 else "mixed"
        )
    else:
        unresolved_reasons = [
            entry["reason"] for entry in cell_seat_cushion_unresolved
        ]
        if bench_cushion_reason is not None:
            unresolved_reasons.append(bench_cushion_reason)
        cushion_unresolved.append({
            "winner_id": winner_id,
            "reason": "; ".join(unresolved_reasons) or "no_cushion_source",
        })
    seat_cushion_unresolved.extend(cell_seat_cushion_unresolved)

    cell_id = "%s:%s:%s" % (instrument, strategy, winner_id[:8])
    return {
        "cell_id": cell_id,
        "instrument": instrument,
        "instrument_id": str(instrument_id),
        "strategy": str(strategy),
        "winner_id": winner_id,
        "params": params,
        "base_timeframe": str(timeframe),
        "sources": sources,
        "live_seat_count": len(live_sessions),
        "bench_count": int(_row_get(first, "bench_count", 0) or 0),
        "bench_firms": bench_firms,
        "cushion_usd": cushion_usd,
        "cushion_source": cushion_source,
        "contract_sizes": contract_sizes,
        "live_sessions": live_sessions,
    }, None


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export #1390 session-entry parity cells")
    parser.add_argument("--out", required=True, help="JSON output path")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        grouped = _group_rows(_load_rows())
        enumerated_winners = len(grouped)
        cells: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        cushion_unresolved: List[Dict[str, Any]] = []
        seat_cushion_unresolved: List[Dict[str, Any]] = []
        cushion_ambiguous: List[Dict[str, Any]] = []
        for winner_id, rows in grouped:
            cell, reason = _cell_from_rows(
                winner_id,
                rows,
                cushion_unresolved,
                seat_cushion_unresolved,
                cushion_ambiguous,
            )
            if cell is None:
                skipped.append({"winner_id": winner_id, "reason": str(reason)})
                print("WARN: skipping winner_id=%s: %s" % (winner_id, reason), file=sys.stderr)
            else:
                cells.append(cell)

        if len(cells) + len(skipped) != enumerated_winners:
            raise AssertionError(
                "cell accounting mismatch: cells=%d skipped=%d enumerated_winners=%d"
                % (len(cells), len(skipped), enumerated_winners)
            )
        if not cells:
            raise RuntimeError("HARD ERROR: enumeration produced zero buildable cells")

        cushion_by_source = {
            "prop_farm_account": 0,
            "ft_bench_firm": 0,
            "mixed": 0,
        }
        seat_cushion_by_source = {
            "prop_farm_account": 0,
            "ft_bench_firm": 0,
        }
        seat_resolved_cushions = 0
        seat_unresolved_cushions = 0
        for cell in cells:
            source = cell["cushion_source"]
            if source in cushion_by_source:
                cushion_by_source[source] += 1
            for live_session in cell["live_sessions"]:
                seat_source = live_session["cushion_source"]
                if seat_source in seat_cushion_by_source:
                    seat_cushion_by_source[seat_source] += 1
                    seat_resolved_cushions += 1
                else:
                    seat_unresolved_cushions += 1
        resolved_cushions = sum(cushion_by_source.values())
        report = {
            "issue": 1390,
            "generated_from": "live_seats+ft_bench",
            "cells": cells,
            "skipped": skipped,
            "cushion_unresolved": cushion_unresolved,
            "seat_cushion_unresolved": seat_cushion_unresolved,
            "cushion_ambiguous": cushion_ambiguous,
            "cushion_coverage": {
                "resolved": resolved_cushions,
                "unresolved": len(cells) - resolved_cushions,
                "by_source": cushion_by_source,
                "per_seat": {
                    "resolved": seat_resolved_cushions,
                    "unresolved": seat_unresolved_cushions,
                    "by_source": seat_cushion_by_source,
                },
            },
            "total_cells": len(cells),
        }
        Path(args.out).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(
            "EXPORTED cells=%d skipped=%d enumerated_winners=%d cushion_unresolved=%d"
            % (len(cells), len(skipped), enumerated_winners, len(cushion_unresolved))
        )
        return 0
    except Exception as exc:
        print("ERROR: session_entry_pairs_export failed: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
