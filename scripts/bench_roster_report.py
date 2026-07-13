#!/usr/bin/env python3
"""
Read-only bench-roster evidence-gap report for issue #961.

This script classifies enabled forward-test bench seats against recomputed
execution-verifier evidence and reports planning-key gaps. It never mutates DB
state and never enrolls or rotates bench rows.
"""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import traceback
from collections import Counter, defaultdict
from datetime import datetime


DEFAULT_MIN_MATCHED = 20
DEFAULT_MIN_REGIMES = 2
INVESTIGATE_STATUSES = {"exec_failed", "quarantined"}
# execution_verify.py --historical-rescore is a heavy multi-worker scorer (see its own
# --workers option); bound the subprocess so a stall here fails loud instead of hanging
# this read-only report indefinitely.
HISTORICAL_RESCORE_TIMEOUT_SECONDS = 1800


def _row_get(row, key, default=None):
    try:
        if hasattr(row, "_mapping"):
            return row._mapping.get(key, default)
        if isinstance(row, dict):
            return row.get(key, default)
        return getattr(row, key, default)
    except Exception:
        return default


def _safe_int(value, default=0):
    try:
        if value is None:
            return default
        return int(value)
    except Exception:
        return default


def _safe_bool(value):
    try:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}
        return bool(value)
    except Exception:
        return False


def _winner_key(value):
    try:
        if value is None:
            return None
        return str(value)
    except Exception:
        return None


def _params_from_row(parameters_value):
    if parameters_value is None:
        return {}
    if isinstance(parameters_value, dict):
        return parameters_value
    try:
        return json.loads(parameters_value)
    except Exception:
        return {}


def _import_archetype_verify():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archetype_verify.py")
    spec = importlib.util.spec_from_file_location("archetype_verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_archetype_verify = _import_archetype_verify()


def _json_dump(record):
    def _default(value):
        try:
            if isinstance(value, datetime):
                return value.isoformat()
        except Exception:
            pass
        return str(value)
    return json.dumps(record, sort_keys=True, default=_default)


def _report_path(args):
    if getattr(args, "report_jsonl", None):
        return args.report_jsonl
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(os.getcwd(), "reports", f"bench_roster_plan_{stamp}.jsonl")


def _historical_temp_path():
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(os.getcwd(), "reports", f"bench_roster_historical_{stamp}.jsonl")


def read_historical_report(path):
    rows = []
    total_lines = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            total_lines += 1
            record = json.loads(line)
            if record.get("record_type") == "seat":
                rows.append(record)
    # Visibility guard: "summary"/"candidate"/"evidence_gap" records are expected and
    # legitimately skipped (see _write_historical_report in execution_verify.py), but a
    # non-empty file that yields ZERO seat rows means either the producer emitted nothing
    # usable or its record_type tag drifted — either way this report's evidence-gap section
    # would silently look "healthy" (no gaps found) for the wrong reason. Flag it loudly.
    if total_lines > 0 and not rows:
        print(
            f"ALARM: bench_roster_report — {path} has {total_lines} line(s) but 0 "
            "record_type=seat rows; historical evidence is effectively empty"
        )
    return rows


def _candidate_sufficient(row):
    return (
        _safe_int(row.get("matched")) >= DEFAULT_MIN_MATCHED
        and _safe_int(row.get("t0")) == 0
        and _safe_int(row.get("regimes")) >= DEFAULT_MIN_REGIMES
    )


def _planning_key_from_fields(row, winner_context=None):
    winner_id = _winner_key(_row_get(row, "winner_id"))
    context = (winner_context or {}).get(winner_id, {})
    params = _params_from_row(_row_get(row, "parameters", context.get("parameters")))
    best_session = _row_get(row, "best_session", context.get("best_session"))
    return _archetype_verify.derive_planning_key(
        _row_get(row, "instrument_id", context.get("instrument_id")),
        _row_get(row, "contract_size", context.get("contract_size")),
        _row_get(row, "strategy_type_id", context.get("strategy_type_id")),
        params.get("slippage_tier"),
        params.get("sl_ticks"),
        _row_get(row, "base_timeframe", context.get("base_timeframe")),
        best_session,
    )


def _archetype_key_from_fields(row, winner_context=None):
    winner_id = _winner_key(_row_get(row, "winner_id"))
    context = (winner_context or {}).get(winner_id, {})
    params = _params_from_row(_row_get(row, "parameters", context.get("parameters")))
    return _archetype_verify.derive_archetype_key(
        _row_get(row, "instrument_id", context.get("instrument_id")),
        _row_get(row, "contract_size", context.get("contract_size")),
        _row_get(row, "strategy_type_id", context.get("strategy_type_id")),
        params.get("slippage_tier"),
        params.get("sl_ticks"),
    )


def normalize_inventory_row(row, winner_context=None):
    record = {
        "live_strategy_id": _row_get(row, "live_strategy_id"),
        "winner_id": _winner_key(_row_get(row, "winner_id")),
        "sim_account_id": _row_get(row, "sim_account_id"),
        "role": _row_get(row, "role"),
        "is_enabled": _safe_bool(_row_get(row, "is_enabled")),
        "execution_status": _row_get(row, "execution_status"),
        "contract_size": _row_get(row, "contract_size"),
        "bench_row_id": _row_get(row, "bench_row_id"),
        "verification_pin": _safe_bool(_row_get(row, "verification_pin")),
        "bench_status": _row_get(row, "bench_status"),
        "instrument_id": _row_get(row, "instrument_id"),
        "strategy_type_id": _row_get(row, "strategy_type_id"),
        "base_timeframe": _row_get(row, "base_timeframe"),
        "parameters": _row_get(row, "parameters"),
        "has_open_position": _safe_bool(_row_get(row, "has_open_position")),
    }
    record["planning_key"] = _planning_key_from_fields(record, winner_context)
    record["archetype_key"] = _archetype_key_from_fields(record, winner_context)
    return record


def normalize_historical_row(row, winner_context=None):
    record = dict(row)
    record["winner_id"] = _winner_key(record.get("winner_id"))
    if "candidate_sufficient" not in record:
        record["candidate_sufficient"] = _candidate_sufficient(record)
    record["candidate_sufficient"] = _safe_bool(record.get("candidate_sufficient"))
    record["is_enabled"] = _safe_bool(record.get("is_enabled"))
    record["planning_key"] = _planning_key_from_fields(record, winner_context)
    record["archetype_key"] = _archetype_key_from_fields(record, winner_context)
    return record


def normalize_discovery_winner(row):
    record = {
        "winner_id": _winner_key(_row_get(row, "id")),
        "instrument_id": _row_get(row, "instrument_id"),
        "strategy_type_id": _row_get(row, "strategy_type_id"),
        "base_timeframe": _row_get(row, "base_timeframe"),
        "parameters": _row_get(row, "parameters"),
        "best_session": _row_get(row, "best_session"),
        "edge_status": _row_get(row, "edge_status"),
    }
    record["planning_key"] = _planning_key_from_fields(record)
    return record


def historical_lookup(historical_rows):
    by_live_strategy = {}
    by_winner = defaultdict(list)
    for row in historical_rows:
        live_strategy_id = row.get("live_strategy_id")
        if live_strategy_id is not None:
            by_live_strategy[live_strategy_id] = row
        winner_id = _winner_key(row.get("winner_id"))
        if winner_id is not None:
            by_winner[winner_id].append(row)
    return by_live_strategy, by_winner


def matching_historical_row(inventory_row, by_live_strategy, by_winner):
    live_strategy_id = inventory_row.get("live_strategy_id")
    if live_strategy_id in by_live_strategy:
        return by_live_strategy[live_strategy_id]
    winner_id = _winner_key(inventory_row.get("winner_id"))
    rows = by_winner.get(winner_id, [])
    return rows[0] if rows else None


def category_sufficient_winners(historical_rows, enabled_only=True):
    winners = defaultdict(set)
    for row in historical_rows:
        role = str(row.get("role") or "").lower()
        if role not in {"bench", "live"}:
            continue
        if enabled_only and not _safe_bool(row.get("is_enabled")):
            continue
        if not _safe_bool(row.get("candidate_sufficient")):
            continue
        key = row.get("planning_key")
        winner_id = _winner_key(row.get("winner_id"))
        if key and winner_id is not None:
            winners[key].add(winner_id)
    return {key: sorted(value) for key, value in winners.items()}


def _investigate_reason(historical_row):
    current = str(historical_row.get("current_stored_status") or "")
    recomputed = str(historical_row.get("recomputed_status") or "")
    if _safe_bool(historical_row.get("stale_status")):
        if _safe_bool(historical_row.get("retry_recommended")):
            return f"stale stored status ({current}) vs recomputed {recomputed} — retry recommended"
        return f"stale stored status ({current}) vs recomputed {recomputed}"
    if _safe_bool(historical_row.get("retry_recommended")):
        return f"retry recommended for stored status ({current}) vs recomputed {recomputed}"
    if recomputed in INVESTIGATE_STATUSES:
        return f"recomputed status {recomputed} requires review"
    matched = _safe_int(historical_row.get("matched"))
    unmatched_live = _safe_int(historical_row.get("unmatched_live"))
    denom = matched + unmatched_live
    if matched > 0 and unmatched_live > 0 and denom > 0 and (unmatched_live / denom) > 0.5:
        rate = int(round((unmatched_live / denom) * 100))
        return (
            f"unmatched_live rate {rate}% (matched={matched}, unmatched_live={unmatched_live}) "
            "— contradictory evidence, needs review"
        )
    return None


def classify_bench_row(row, historical_row, category_winners, min_keep_per_category):
    # _safe_bool(None) defaults to False for both verification_pin and has_open_position
    # below — safe today because forward_test_bench.verification_pin is NOT NULL DEFAULT
    # false and has_open_position is an EXISTS(...) subquery result (never NULL), so a
    # missing/None value here means "not pinned" / "no open position", never "unknown".
    # If either source ever becomes nullable-with-unknown-semantics, this default must be
    # revisited — a silent False here would wrongly permit rotation.
    planning_key = row.get("planning_key")
    winner_id = _winner_key(row.get("winner_id"))

    if _safe_bool(row.get("verification_pin")):
        return "pin", "pinned verification cohort seat — protected from rotation"

    if historical_row is not None:
        reason = _investigate_reason(historical_row)
        if reason:
            return "investigate", reason

    if _safe_bool(row.get("has_open_position")):
        return "keep", "has an open position — cannot be rotated regardless of category coverage"

    if historical_row is None:
        return "keep", f"no historical fill evidence yet — awaiting first fills for category '{planning_key}'"

    if not _safe_bool(historical_row.get("candidate_sufficient")):
        return (
            "keep",
            "category "
            f"'{planning_key}' still below sufficiency threshold "
            f"(matched={_safe_int(historical_row.get('matched'))}, "
            f"t0={_safe_int(historical_row.get('t0'))}, "
            f"regimes={_safe_int(historical_row.get('regimes'))})",
        )

    siblings = [wid for wid in category_winners.get(planning_key, []) if wid != winner_id]
    if len(siblings) >= min_keep_per_category:
        shown = ", ".join(siblings[:5])
        return (
            "retire_candidate",
            f"category '{planning_key}' already has {len(siblings)} other execution-verified seat(s) "
            f"(winner_ids: {shown}); this seat's evidence is duplicative — rotation candidate",
        )

    return (
        "keep",
        f"sole/primary evidence for category '{planning_key}' — keep until >= "
        f"{min_keep_per_category + 1} distinct seats are execution-verified",
    )


def classify_inventory_rows(inventory_rows, historical_rows, min_keep_per_category):
    by_live, by_winner = historical_lookup(historical_rows)
    category_winners = category_sufficient_winners(historical_rows, enabled_only=True)
    records = []
    for row in inventory_rows:
        hist = matching_historical_row(row, by_live, by_winner)
        classification, reason = classify_bench_row(row, hist, category_winners, min_keep_per_category)
        records.append({
            "record_type": "bench_row",
            "live_strategy_id": row.get("live_strategy_id"),
            "winner_id": row.get("winner_id"),
            "bench_row_id": row.get("bench_row_id"),
            "planning_key": row.get("planning_key"),
            "classification": classification,
            "reason": reason,
            "has_open_position": _safe_bool(row.get("has_open_position")),
            "recomputed_status": hist.get("recomputed_status") if hist else None,
            "matched": _safe_int(hist.get("matched")) if hist else 0,
            "t0": _safe_int(hist.get("t0")) if hist else 0,
            "regimes": _safe_int(hist.get("regimes")) if hist else 0,
        })
    return records


def compute_evidence_gaps(historical_rows, discovery_winners, min_keep_per_category, top_gaps, active_winner_ids=None):
    active = set(_winner_key(w) for w in (active_winner_ids or set()))
    sufficient = defaultdict(set)
    all_keys = set()
    discovery_by_key = defaultdict(list)

    for row in historical_rows:
        role = str(row.get("role") or "").lower()
        if role not in {"bench", "live"}:
            continue
        key = row.get("planning_key")
        if not key:
            continue
        all_keys.add(key)
        if _safe_bool(row.get("candidate_sufficient")):
            winner_id = _winner_key(row.get("winner_id"))
            if winner_id is not None:
                sufficient[key].add(winner_id)

    for winner in discovery_winners:
        key = winner.get("planning_key")
        winner_id = _winner_key(winner.get("winner_id"))
        if not key or winner_id is None:
            continue
        all_keys.add(key)
        discovery_by_key[key].append(winner_id)

    records = []
    for key in all_keys:
        current_count = len(sufficient.get(key, set()))
        if current_count >= min_keep_per_category:
            continue
        distinct_discovery = []
        seen = set()
        for winner_id in discovery_by_key.get(key, []):
            if winner_id in seen:
                continue
            seen.add(winner_id)
            distinct_discovery.append(winner_id)
        candidates = [wid for wid in distinct_discovery if wid not in active][:3]
        records.append({
            "record_type": "evidence_gap",
            "planning_key": key,
            "discovery_volume": len(distinct_discovery),
            "current_sufficient_count": current_count,
            "candidate_winner_ids": candidates,
            "recommended_action": (
                "apply via: bun scripts/refresh_bench.ts rotate --coverage-quorum "
                f"{min_keep_per_category + 1} --session-aware   "
                f"(or: enroll --coverage-quorum {min_keep_per_category + 1})"
            ),
        })

    return sorted(records, key=lambda r: (-r["discovery_volume"], r["planning_key"]))[:top_gaps]


def compute_reserved_slice_composition(inventory_rows, latest_shadow_rows):
    """Describe the *active* near-verified roster; never imply a planned row enrolled."""
    latest = {
        str(row.get("archetype_key")): row
        for row in (latest_shadow_rows or [])
        if row.get("archetype_key") is not None
        and _safe_int(row.get("pooled_matched")) >= 100
        and _safe_int(row.get("pooled_t0")) == 0
    }
    grouped = defaultdict(list)
    for row in inventory_rows:
        akey = row.get("archetype_key")
        if akey in latest:
            grouped[akey].append(row)

    records = []
    for akey in sorted(grouped):
        verdict = latest[akey]
        rows = grouped[akey]
        records.append({
            "record_type": "reserved_slice_composition",
            "archetype_key": akey,
            "pooled_matched": _safe_int(verdict.get("pooled_matched")),
            "pooled_t0": _safe_int(verdict.get("pooled_t0")),
            "shadow_run_at": verdict.get("run_at"),
            "active_bench_seats": len(rows),
            "active_winner_ids": sorted(
                winner_id for winner_id in (_winner_key(row.get("winner_id")) for row in rows)
                if winner_id is not None
            ),
            "scope": "active roster composition only; not an enrollment plan or fill claim",
        })
    return records


def _write_report(path, bench_records, gap_records, reserved_slice_records, shadow_available=True):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    counts = Counter(record["classification"] for record in bench_records)
    summary = {
        "record_type": "summary",
        "classification_counts": dict(counts),
        "total": len(bench_records),
        "evidence_gap_count": len(gap_records),
        "reserved_slice": {
            "active_bench_seats": sum(record["active_bench_seats"] for record in reserved_slice_records),
            "archetypes": len(reserved_slice_records),
            "shadow_available": bool(shadow_available),
            "scope": "active roster composition only; not an enrollment plan or fill claim",
        },
    }
    with open(path, "w", encoding="utf-8") as fh:
        for record in bench_records:
            fh.write(_json_dump(record) + "\n")
        fh.write(_json_dump(summary) + "\n")
        for record in reserved_slice_records:
            fh.write(_json_dump(record) + "\n")
        for record in gap_records:
            fh.write(_json_dump(record) + "\n")
    return summary


def _load_bench_inventory(db):
    from sqlalchemy import text

    return db.execute(
        text(
            "SELECT ls.id AS live_strategy_id, ls.winner_id, ls.sim_account_id, ls.role, ls.is_enabled, "
            "ls.execution_status, ls.contract_size, "
            "ftb.id AS bench_row_id, ftb.verification_pin, ftb.status AS bench_status, "
            "w.instrument_id, w.strategy_type_id, w.base_timeframe, w.parameters, "
            "EXISTS (SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id = ls.id "
            "AND lp.closed_at IS NULL) AS has_open_position "
            "FROM live_strategies ls "
            "JOIN winners w ON w.id = ls.winner_id "
            "LEFT JOIN forward_test_bench ftb ON ftb.winner_id = ls.winner_id "
            "AND ftb.sim_account_id = ls.sim_account_id AND ftb.retired_at IS NULL "
            "WHERE ls.role = 'bench' AND ls.is_enabled = true"
        )
    ).fetchall()


def _load_winner_context(db, winner_ids):
    from sqlalchemy import text

    ids = sorted(set(_winner_key(w) for w in winner_ids if _winner_key(w) is not None))
    if not ids:
        return {}
    rows = db.execute(
        text(
            "SELECT id, instrument_id, strategy_type_id, base_timeframe, parameters, best_session "
            "FROM winners WHERE id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": ids},
    ).fetchall()
    out = {}
    for row in rows:
        winner_id = _winner_key(_row_get(row, "id"))
        if winner_id is not None:
            out[winner_id] = {
                "instrument_id": _row_get(row, "instrument_id"),
                "strategy_type_id": _row_get(row, "strategy_type_id"),
                "base_timeframe": _row_get(row, "base_timeframe"),
                "parameters": _row_get(row, "parameters"),
                "best_session": _row_get(row, "best_session"),
            }
    return out


def _load_discovery_winners(db):
    from sqlalchemy import text

    rows = db.execute(
        text(
            "SELECT id, instrument_id, strategy_type_id, base_timeframe, parameters, best_session, edge_status "
            "FROM winners WHERE edge_status = 'edge_validated'"
        )
    ).fetchall()
    return [normalize_discovery_winner(row) for row in rows]


def _load_latest_shadow_verdicts(db):
    """One latest row per archetype. Returns (rows, shadow_available).

    A missing/unreadable optional shadow table is benign for VALUE (reserved
    composition is simply empty) but must be distinguishable from a real
    "no near-verified archetypes today" — otherwise an operator reading only the
    summary can't tell a broken read from an empty result. shadow_available=False
    means the table could not be read; True means it was read (possibly empty).
    """
    from sqlalchemy import text

    try:
        rows = db.execute(
            text(
                "SELECT DISTINCT ON (archetype_key) archetype_key, pooled_matched, pooled_t0, run_at "
                "FROM archetype_shadow_verdicts "
                "ORDER BY archetype_key, run_at DESC, id DESC"
            )
        ).fetchall()
    except Exception as exc:
        print(f"WARN: bench_roster_report — shadow snapshot unavailable; reserved composition empty: {exc}")
        return [], False
    return [
        {
            "archetype_key": _row_get(row, "archetype_key"),
            "pooled_matched": _safe_int(_row_get(row, "pooled_matched")),
            "pooled_t0": _safe_int(_row_get(row, "pooled_t0")),
            "run_at": _row_get(row, "run_at"),
        }
        for row in rows
    ], True


def _run_historical_rescore(report_path):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    cmd = [
        sys.executable,
        os.path.join(script_dir, "execution_verify.py"),
        "--historical-rescore",
        "--historical-report-jsonl",
        report_path,
    ]
    try:
        result = subprocess.run(
            cmd, check=False, capture_output=True, text=True,
            timeout=HISTORICAL_RESCORE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        print(
            "ALARM: execution_verify historical rescore timed out after "
            f"{HISTORICAL_RESCORE_TIMEOUT_SECONDS}s"
        )
        return None
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        print(f"ALARM: execution_verify historical rescore failed returncode={result.returncode}")
        return None
    return report_path


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Read-only bench-roster evidence-gap report")
    parser.add_argument("--historical-report", default=None,
                        help="Existing execution_verify.py --historical-rescore JSONL report")
    parser.add_argument("--top-gaps", type=int, default=10,
                        help="Number of evidence-gap planning-key categories to report")
    parser.add_argument("--json", action="store_true",
                        help="Emit final report object as JSON instead of human-readable lines")
    parser.add_argument("--report-jsonl", default=None,
                        help="Output JSONL path for the bench roster report")
    parser.add_argument("--min-keep-per-category", type=int, default=1,
                        help="Minimum sufficient seats to keep per planning-key category")
    return parser.parse_args(argv)


def _print_human_report(summary, bench_records, gap_records, reserved_slice_records, report_path):
    counts = summary["classification_counts"]
    print(
        "BENCH_ROSTER_PLAN_SUMMARY "
        f"total={summary['total']} counts={counts} evidence_gaps={summary['evidence_gap_count']}"
    )
    for record in bench_records:
        print(
            "BENCH_ROSTER_ROW "
            f"live_strategy_id={record['live_strategy_id']} "
            f"winner_id={record['winner_id']} "
            f"classification={record['classification']} "
            f"planning_key={record['planning_key']} "
            f"reason={json.dumps(record['reason'])}"
        )
    for record in reserved_slice_records:
        winners = ",".join(record["active_winner_ids"])
        print(
            "BENCH_ROSTER_RESERVED_SLICE "
            f"archetype_key={record['archetype_key']} "
            f"pooled_matched={record['pooled_matched']} pooled_t0={record['pooled_t0']} "
            f"active_bench_seats={record['active_bench_seats']} "
            f"active_winner_ids={winners} "
            "scope=active_roster_only_not_enrollment_plan"
        )
    for record in gap_records:
        candidates = ",".join(record["candidate_winner_ids"])
        print(
            "BENCH_ROSTER_GAP "
            f"planning_key={record['planning_key']} "
            f"discovery_volume={record['discovery_volume']} "
            f"current_sufficient={record['current_sufficient_count']} "
            f"candidates={candidates} "
            f"action={json.dumps(record['recommended_action'])}"
        )
    print(f"BENCH_ROSTER_REPORT report={report_path}")


def run(args):
    from src.database.connection import SyncSessionLocal

    historical_path = args.historical_report
    if historical_path is None:
        historical_path = _run_historical_rescore(_historical_temp_path())
        if historical_path is None:
            return 1
    historical_raw = read_historical_report(historical_path)

    db = SyncSessionLocal()
    try:
        inventory_raw = _load_bench_inventory(db)
        winner_ids = set(_winner_key(row.get("winner_id")) for row in historical_raw if _winner_key(row.get("winner_id")))
        for row in inventory_raw:
            winner_id = _winner_key(_row_get(row, "winner_id"))
            if winner_id is not None:
                winner_ids.add(winner_id)
        winner_context = _load_winner_context(db, winner_ids)
        inventory = [normalize_inventory_row(row, winner_context) for row in inventory_raw]
        historical = [normalize_historical_row(row, winner_context) for row in historical_raw]
        discovery = _load_discovery_winners(db)
        latest_shadow, shadow_available = _load_latest_shadow_verdicts(db)
    finally:
        db.close()

    # Visibility guard: a non-empty bench inventory where NOT ONE row matched a historical
    # rescore row (even though historical rows exist for some other winner/role) usually means
    # a join-key mismatch or a genuinely fresh bench, not a healthy "no gaps" report — either
    # way an operator reading only the summary line should not mistake this for coverage.
    by_live, by_winner = historical_lookup(historical)
    matched_count = sum(
        1 for row in inventory if matching_historical_row(row, by_live, by_winner) is not None
    )
    if inventory and historical and matched_count == 0:
        print(
            f"ALARM: bench_roster_report — 0 of {len(inventory)} enabled bench row(s) matched "
            f"any of {len(historical)} historical evidence row(s); check winner_id/live_strategy_id join"
        )

    min_keep = max(_safe_int(args.min_keep_per_category, 1), 1)
    bench_records = classify_inventory_rows(inventory, historical, min_keep)
    active_winner_ids = set(row["winner_id"] for row in inventory if row.get("role") in {"bench", "live"})
    gap_records = compute_evidence_gaps(historical, discovery, min_keep, max(_safe_int(args.top_gaps, 10), 0), active_winner_ids)
    reserved_slice_records = compute_reserved_slice_composition(inventory, latest_shadow)
    if not shadow_available:
        print(
            "ALARM: bench_roster_report — archetype_shadow_verdicts unreadable; reserved-slice "
            "composition is EMPTY because the shadow read FAILED, not because there are no "
            "near-verified archetypes. Check the shadow table / archetype_verify producer."
        )
    report_path = _report_path(args)
    summary = _write_report(report_path, bench_records, gap_records, reserved_slice_records, shadow_available)

    if args.json:
        print(_json_dump({
            "summary": summary,
            "bench_rows": bench_records,
            "evidence_gaps": gap_records,
            "reserved_slice_composition": reserved_slice_records,
            "report": report_path,
        }))
    else:
        _print_human_report(summary, bench_records, gap_records, reserved_slice_records, report_path)
    return 0


def main(argv=None):
    args = _parse_args(argv)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)
    try:
        return run(args)
    except Exception as exc:
        print(f"ALARM: bench_roster_report failed: {exc}")
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
