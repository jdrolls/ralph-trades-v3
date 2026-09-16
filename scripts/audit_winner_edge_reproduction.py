#!/usr/bin/env python3
"""Deterministic raw-bar reproduction sample for issue #1933.

The two-phase interface makes the sample selection immutable before outcomes are
inspected.  ``--declare-only`` selects IDs and writes their persisted inputs.  A later
run consumes that declaration and recomputes every verdict from current raw bars.

Rejected rows are forced through first-test semantics unless the declared stratum is the
terminal appeal stratum.  This prevents the common error where merely loading an already
rejected row silently switches the reproduction to the stricter appeal test.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]

import edge_validate as ev


SAMPLE_SQL = """
WITH eligible AS (
  SELECT w.id, w.strategy_type_id, w.instrument_id, w.base_timeframe, w.parameters,
         w.discovery_data_end, w.edge_status, w.edge_scored_at, w.edge_gate_version,
         w.edge_fill_model, w.oos_expectancy, w.oos_ci_low, w.oos_trade_count,
         w.edge_appeal_count, w.edge_appeal_outcome, w.edge_first_oos_n,
         CASE
           WHEN w.edge_status='edge_rejected_final' THEN 'terminal_appeal'
           WHEN w.edge_status='edge_validated' AND w.edge_gate_version='edge_validate/pre-2.0?'
             THEN 'legacy_validated'
           WHEN w.edge_status='edge_validated' AND w.edge_gate_version='edge_validate/2.1'
             THEN 'current_validated'
           WHEN w.edge_status='edge_rejected' AND w.edge_gate_version IS NULL
             THEN 'legacy_unversioned_rejected'
           WHEN w.edge_status='edge_rejected' AND w.oos_expectancy<=0
             THEN 'current_rejected_nonpositive'
           WHEN w.edge_status='edge_rejected' AND w.oos_expectancy>0 AND w.oos_ci_low<=0
             THEN 'current_rejected_positive_uncertain'
           WHEN w.edge_status='edge_rejected' AND w.oos_ci_low>0
             THEN 'current_rejected_baseline_or_retention'
           WHEN w.edge_status='discovered' AND w.edge_scored_at IS NOT NULL
                AND COALESCE(w.oos_trade_count,0)<20
             THEN 'current_deferred_insufficient'
         END AS stratum
    FROM winners w
    JOIN runs r ON r.id=w.run_id AND r.optimization_mode=w.winner_mode
   WHERE w.status<>'archived' AND w.winner_mode IN ('eval','pa')
     AND w.discovery_data_end IS NOT NULL
), ranked AS (
  SELECT *, row_number() OVER (PARTITION BY stratum ORDER BY md5(id::text)) AS rn
    FROM eligible WHERE stratum IS NOT NULL
)
SELECT * FROM ranked WHERE rn<=:per_stratum ORDER BY stratum, rn
"""


def _jsonable(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(_jsonable(value), sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def revision() -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                            capture_output=True, text=True, timeout=10)
    return result.stdout.strip()


def write_json(path: str, value: Any) -> None:
    output = Path(path)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(_jsonable(value), indent=2, sort_keys=True,
                                    allow_nan=False) + "\n")
    temporary.replace(output)


def load_verified_declaration(path: str) -> dict[str, Any]:
    declaration = json.loads(Path(path).read_text())
    claimed = declaration.get("declaration_hash")
    if not claimed:
        raise ValueError("declaration has no declaration_hash")
    payload = dict(declaration)
    payload.pop("declaration_hash")
    actual = digest(payload)
    if actual != claimed:
        raise ValueError(f"declaration hash mismatch: claimed {claimed}, computed {actual}")
    return declaration


def declare(per_stratum: int) -> dict[str, Any]:
    from sqlalchemy import text
    from src.database.connection import get_db

    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        rows = [dict(row._mapping) for row in
                db.execute(text(SAMPLE_SQL), {"per_stratum": per_stratum})]
    entries = []
    for row in rows:
        entries.append({
            "winner_id": str(row["id"]), "stratum": row["stratum"],
            "strategy": row["strategy_type_id"], "instrument": row["instrument_id"],
            "timeframe": row["base_timeframe"], "parameters": row["parameters"],
            "parameter_hash": digest(row["parameters"]),
            "discovery_data_end": row["discovery_data_end"],
            "persisted": {key: row.get(key) for key in (
                "edge_status", "edge_scored_at", "edge_gate_version", "edge_fill_model",
                "oos_expectancy", "oos_ci_low", "oos_trade_count", "edge_appeal_count",
                "edge_appeal_outcome", "edge_first_oos_n")},
            "reproduction_mode": "appeal" if row["stratum"] == "terminal_appeal"
                                 else "first_test",
        })
    declaration = {
        "contract_version": "winner-edge-reproduction-declaration/v1", "issue": 1933,
        "declared_at": datetime.now(timezone.utc), "source_revision": revision(),
        "selection": {"order": "md5(winner_id)", "per_stratum": per_stratum,
                      "sql_sha256": hashlib.sha256(SAMPLE_SQL.encode()).hexdigest()},
        "effective_gate": {"version": ev.EDGE_GATE_VERSION,
            "appeal_version": ev.EDGE_GATE_VERSION_APPEAL,
            "min_oos_trades": ev.DEFAULT_MIN_OOS_TRADES,
            "ci_confidence": ev.DEFAULT_CI_CONFIDENCE,
            "appeal_ci_confidence": ev.DEFAULT_APPEAL_CI_CONFIDENCE,
            "bootstrap_iterations": ev.DEFAULT_CI_BOOTSTRAP,
            "bootstrap_seed": ev.DEFAULT_CI_SEED,
            "expectancy_retention": ev.DEFAULT_EXPECTANCY_BOUND_FRAC,
            "fill": "pessimistic slippage, conservative TP"},
        "entries": entries,
    }
    declaration["declaration_hash"] = digest(declaration)
    return declaration


def _data_receipt(instrument: str) -> dict[str, Any]:
    import pandas as pd
    from src.data.loader import DataLoader

    symbol = instrument.split(".")[0].upper()
    frame = DataLoader().get_data(symbol)
    if frame is None or frame.empty:
        return {"symbol": symbol, "error": "empty data frame"}
    columns = [c for c in ("Open", "High", "Low", "Close", "Volume") if c in frame]
    hashed = pd.util.hash_pandas_object(frame[columns], index=True).values.tobytes()
    return {"symbol": symbol, "rows": len(frame), "start": frame.index.min(),
            "end": frame.index.max(), "columns": columns,
            "frame_hash": hashlib.sha256(hashed).hexdigest()}


def reproduce(declaration: Mapping[str, Any]) -> dict[str, Any]:
    args = SimpleNamespace(
        ci_confidence=ev.DEFAULT_CI_CONFIDENCE,
        appeal_ci_confidence=ev.DEFAULT_APPEAL_CI_CONFIDENCE,
        ci_bootstrap=ev.DEFAULT_CI_BOOTSTRAP, ci_seed=ev.DEFAULT_CI_SEED,
        min_oos_trades=ev.DEFAULT_MIN_OOS_TRADES,
        expectancy_bound_frac=ev.DEFAULT_EXPECTANCY_BOUND_FRAC,
        tp_optimistic_fill=False, ci_iid_bootstrap=False,
    )
    eta = ev._conservative_slippage_eta()
    # Older declarations produced by v1 of this harness did not include the first-test
    # OOS n needed to reproduce terminal appeals.  Recover only that persisted input by
    # the already-predeclared IDs; this cannot change sample membership.
    missing_appeal_ids = [entry["winner_id"] for entry in declaration["entries"]
                          if entry["reproduction_mode"] == "appeal"
                          and entry["persisted"].get("edge_first_oos_n") is None]
    appeal_first_n = {}
    if missing_appeal_ids:
        from sqlalchemy import bindparam, text
        from src.database.connection import get_db
        query = text("SELECT id::text, edge_first_oos_n FROM winners WHERE id::text IN :ids")
        query = query.bindparams(bindparam("ids", expanding=True))
        with get_db() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            appeal_first_n = {row[0]: row[1] for row in
                              db.execute(query, {"ids": missing_appeal_ids})}
    receipts = {}
    outcomes = []
    for entry in declaration["entries"]:
        instrument = entry["instrument"]
        if instrument not in receipts:
            receipts[instrument] = _data_receipt(instrument)
        persisted = entry["persisted"]
        is_appeal = entry["reproduction_mode"] == "appeal"
        winner = {
            "id": entry["winner_id"], "strategy_type_id": entry["strategy"],
            "instrument_id": instrument, "parameters": entry["parameters"],
            "discovery_data_end": entry["discovery_data_end"],
            # Only a true historical terminal-appeal sample gets appeal semantics.
            "edge_status": "edge_rejected" if is_appeal else "discovered",
            "edge_appeal_count": 0,
            "edge_first_oos_n": persisted.get("edge_first_oos_n",
                                                  appeal_first_n.get(entry["winner_id"])),
        }
        result = ev.compute_winner_verdict(winner, args, eta)
        persisted_status = persisted["edge_status"]
        comparable = not entry["stratum"].startswith("legacy_")
        outcomes.append({
            "winner_id": entry["winner_id"], "stratum": entry["stratum"],
            "reproduction_mode": entry["reproduction_mode"],
            "persisted_status": persisted_status,
            "current_recomputed_status": result.get("edge_status"),
            "status_comparable": comparable,
            "status_matches": result.get("edge_status") == persisted_status if comparable else None,
            "reason": result.get("reason"), "error": result.get("error"),
            "oos_trade_count": result.get("oos_trade_count"),
            "oos_expectancy": result.get("oos_expectancy"),
            "oos_ci_low": result.get("oos_ci_low"),
            "oos_start": result.get("edge_oos_start"), "oos_end": result.get("edge_oos_end"),
            "parameter_hash": entry["parameter_hash"],
            "edge_first_oos_n": winner.get("edge_first_oos_n"),
        })
    report = {
        "contract_version": "winner-edge-reproduction-results/v1", "issue": 1933,
        "reproduced_at": datetime.now(timezone.utc), "source_revision": revision(),
        "declaration_hash": declaration["declaration_hash"],
        "scope": "current raw bars and current code; not claimed as original historical semantics",
        "data_receipts": receipts, "outcomes": outcomes,
    }
    report["results_hash"] = digest(report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--declare-only", action="store_true")
    parser.add_argument("--declaration")
    parser.add_argument("--per-stratum", type=int, default=2)
    cli = parser.parse_args()
    if cli.declare_only:
        if cli.declaration:
            parser.error("--declare-only cannot be combined with --declaration")
        value = declare(cli.per_stratum)
    else:
        if not cli.declaration:
            parser.error("--declaration is required unless --declare-only is used")
        value = reproduce(load_verified_declaration(cli.declaration))
    write_json(cli.output, value)
    print(json.dumps({"output": cli.output, "entries": len(value.get("entries", value.get("outcomes", []))),
                      "hash": value.get("declaration_hash", value.get("results_hash"))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
