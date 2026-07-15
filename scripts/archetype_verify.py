#!/usr/bin/env python3
"""
SHADOW-phase archetype-level execution-fidelity producer for issue #524.

Zero money-path change while INHERITANCE_ENABLED remains the master OFF switch:
the producer writes archetype_shadow_verdicts and observes inherited-bench
demotion candidates without changing live strategy state. The demotion
write-back is armed only by a future, separately approved master-switch flip.
The producer reuses persisted per-seat execution-fidelity evidence from
live_strategies and performs no backtest re-run.

derive_archetype_key stays narrow because refresh_bench.ts coverage-quorum
enrollment and pool_archetype_evidence already depend on that deployed key.
derive_planning_key is additive for bench-roster reports only.
"""

import argparse
import importlib.util
import json
import os
import sys
from collections import defaultdict


def _load_execution_verify():
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "execution_verify.py")
        spec = importlib.util.spec_from_file_location("execution_verify", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


_execution_verify = _load_execution_verify()

if _execution_verify is not None:
    DEFAULT_MIN_MATCHED = _execution_verify.DEFAULT_MIN_MATCHED
    DEFAULT_MIN_REGIMES = _execution_verify.DEFAULT_MIN_REGIMES
    DEFAULT_T1_RATE_THRESHOLD = _execution_verify.DEFAULT_T1_RATE_THRESHOLD
    HARD_MIN_MATCHED = _execution_verify.HARD_MIN_MATCHED
    _expected_contract_qty = _execution_verify._expected_contract_qty
else:
    # Canonical values live in scripts/execution_verify.py; these fail-safe fallbacks keep
    # pure module import usable if the sibling script cannot be loaded. Surface the
    # degradation loudly (SFH MED): a silent threshold-fork would let future drift in the
    # canonical constants go undetected. stderr so the stdout SUMMARY stays parseable.
    print(
        "WARN: archetype_verify could not load scripts/execution_verify.py — using forked "
        "fallback thresholds; verify they still match the canonical source.",
        file=sys.stderr,
    )
    DEFAULT_MIN_MATCHED = 10
    DEFAULT_MIN_REGIMES = 2   # keep in sync with execution_verify.DEFAULT_MIN_REGIMES (#835)
    DEFAULT_T1_RATE_THRESHOLD = 0.90
    HARD_MIN_MATCHED = 2

    def _expected_contract_qty(contract_size):
        try:
            cs = float(contract_size if contract_size is not None else 1.0)
            if cs <= 0:
                return 1
            if cs < 1.0:
                return max(int(round(cs * 10)), 1)
            return max(int(cs), 1)
        except Exception:
            return 1


# Jonathan explicitly authorized the archetype-inheritance rollout on 2026-07-15.
# Authorization is recorded separately from activation: the proof gate still has
# to return FLIP_AUTHORIZED=YES and the guarded promotion writer must exist before
# the money-path switch can become True.
INHERITANCE_OPERATOR_AUTHORIZED = True
INHERITANCE_ENABLED = False  # proof/write-back interlock; never infer this from operator authorization alone.
# Fraction of LOADED seats that, if skipped on a row error, escalates the run to a systemic
# ALARM + non-zero exit (vs a silent healthy SUMMARY). Mirrors execution_verify's #512 contract.
SKIP_ALARM_FRACTION = 0.5
MIN_DISTINCT_SEATS_M = 3
INHERIT_MIN_MATCHED = 5
INHERIT_MIN_REGIMES = 1
INHERIT_T1_RATE = 0.90
# Conservative P&L-gap breach bound (live-minus-bt, size-normalized units). Must be
# calibrated by #991 before the flip; only consulted when armed.
DEMOTE_PNL_GAP_THRESHOLD = -50.0
# Keep the shared Layer-A archetype proof at 20 even though the ordinary per-seat
# L2 floor was lowered to 10 on 2026-07-15.  Pooling is a reusable claim consumed
# by many seats and therefore retains the larger evidence floor.
ARCHETYPE_MIN_MATCHED = 20
ARCHETYPE_MIN_REGIMES = DEFAULT_MIN_REGIMES
ARCHETYPE_T1_RATE = DEFAULT_T1_RATE_THRESHOLD
GOLD_GATED_ROOTS = frozenset({"GC", "MGC", "SI", "SIL"})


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


def instrument_root(instrument_id) -> str:
    try:
        root = str(instrument_id if instrument_id is not None else "").split(".")[0].upper()
        return root or "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def contract_scale(contract_size) -> str:
    try:
        return "micro" if float(contract_size) < 1.0 else "standard"
    except Exception:
        return "standard"


def entry_mechanic_class(strategy_type, slippage_tier) -> str:
    try:
        tier = str(slippage_tier if slippage_tier is not None else "").strip().lower()
        stype = str(strategy_type if strategy_type is not None else "").strip()
        stype_l = stype.lower()
        if tier == "aggressive":
            return "limit_scalp"
        elif stype_l in {"donchian", "orb"}:
            return "stop_breakout"
        elif stype_l in {
            "bb_squeeze",
            "bb_fade",
            "condor",
            "rsi_bounce",
            "vwap_bands",
            "grid_scalp",
            "micro_scalp",
        }:
            return "limit_revert"
        else:
            return f"type:{stype_l or 'unknown'}"
    except Exception:
        return "type:unknown"


def bracket_band(sl_ticks) -> str:
    try:
        if sl_ticks is None:
            return "unknown"
        ticks = float(sl_ticks)
        if ticks != ticks:
            return "unknown"
        if ticks <= 16:
            return "tight"
        elif ticks <= 40:
            return "mid"
        else:
            return "wide"
    except Exception:
        return "unknown"


def derive_archetype_key(instrument_id, contract_size, strategy_type, slippage_tier, sl_ticks) -> str:
    """Build the execution archetype key.

    Regime is not in the key; persisted regime coverage remains a pooled coverage
    dimension so the shadow phase can calibrate key granularity separately.
    """
    try:
        return (
            f"{instrument_root(instrument_id)}|"
            f"{contract_scale(contract_size)}|"
            f"{entry_mechanic_class(strategy_type, slippage_tier)}|"
            f"{bracket_band(sl_ticks)}"
        )
    except Exception:
        return "UNKNOWN|standard|type:unknown|unknown"


def timeframe_class(base_timeframe) -> str:
    """Bucket a base_timeframe string into a coarse class for bench-roster planning.

    Defensive: any unparseable/None input returns 'unknown'. Examples: '1m'/'2m'/'3m' -> 'scalp',
    '5m'/'10m'/'15m' -> 'intraday_fast', '30m'/'1h'/'2h' -> 'intraday_slow', '4h'/'1d'/daily+ -> 'swing'.
    """
    try:
        raw = str(base_timeframe if base_timeframe is not None else "").strip().lower()
        if not raw:
            return "unknown"
        i = 0
        while i < len(raw) and raw[i].isdigit():
            i += 1
        if i == 0:
            return "unknown"
        value = int(raw[:i])
        unit = raw[i:].strip()
        if value <= 0:
            return "unknown"
        if unit in {"m", "min", "mins", "minute", "minutes"}:
            minutes = value
        elif unit in {"h", "hr", "hrs", "hour", "hours"}:
            minutes = value * 60
        elif unit in {"d", "day", "days"}:
            minutes = value * 1440
        else:
            return "unknown"
        if minutes <= 3:
            return "scalp"
        elif minutes <= 15:
            return "intraday_fast"
        elif minutes <= 120:
            return "intraday_slow"
        else:
            return "swing"
    except Exception:
        return "unknown"


def session_window_class(best_session) -> str:
    """Normalize winners.best_session into a planning-key class.

    Returns uppercased best_session when it is a known SESSION_GRID_TIMES key (RTH, NY_EXT,
    LONDON, OVERLAP, ASIA, GLOBEX), 'unscored' when None/empty, and 'other' for any
    unrecognized non-empty value (defensive — never raise on unexpected data).
    """
    try:
        raw = str(best_session if best_session is not None else "").strip().upper()
        if not raw:
            return "unscored"
        if raw in {"RTH", "NY_EXT", "LONDON", "OVERLAP", "ASIA", "GLOBEX"}:
            return raw
        return "other"
    except Exception:
        return "unscored"


def derive_planning_key(instrument_id, contract_size, strategy_type, slippage_tier, sl_ticks, base_timeframe, best_session) -> str:
    """Wide bench-roster planning key (issue #961).

    Extends derive_archetype_key with timeframe + session considerations. Reuses
    instrument_root/contract_scale/entry_mechanic_class/bracket_band for the first 4 segments
    so results stay consistent with derive_archetype_key, then appends timeframe_class and
    session_window_class. Format:
    f"{instrument_root}|{contract_scale}|{entry_mechanic}|{bracket_band}|{timeframe_class}|{session_class}"
    Must never raise — falls back to 'UNKNOWN|standard|type:unknown|unknown|unknown|unscored'.
    """
    try:
        return (
            f"{instrument_root(instrument_id)}|"
            f"{contract_scale(contract_size)}|"
            f"{entry_mechanic_class(strategy_type, slippage_tier)}|"
            f"{bracket_band(sl_ticks)}|"
            f"{timeframe_class(base_timeframe)}|"
            f"{session_window_class(best_session)}"
        )
    except Exception:
        return "UNKNOWN|standard|type:unknown|unknown|unknown|unscored"


def pool_archetype_evidence(contributors) -> dict:
    """Pool persisted per-seat evidence for one archetype.

    Pooled sessions are intentionally omitted in shadow phase because no persisted
    per-seat sessions count exists; breadth is covered by at least M distinct seats
    plus each seat's own soak precondition.
    """
    try:
        rows = contributors or []
        eligible = [c for c in rows if _safe_int(c.get("matched") if isinstance(c, dict) else None) > 0]
        pooled_matched = sum(_safe_int(c.get("matched")) for c in eligible)
        pooled_t0 = sum(_safe_int(c.get("t0")) for c in eligible)
        pooled_t1 = sum(_safe_int(c.get("t1")) for c in eligible)
        pooled_t2 = sum(_safe_int(c.get("t2")) for c in eligible)
        distinct_seats = len(eligible)
        pooled_regimes = max((_safe_int(c.get("regimes")) for c in eligible), default=0)
        # Check t0 over ALL contributors, not just the matched>0 `eligible` set (code-reviewer
        # hardening): a future producer that records t0>0 with matched==0 must still block the
        # pooled verdict — "no fatal hides in a pooled average" cannot depend on the eligibility
        # filter. (Canonical execution_verify increments t0 only alongside matched, so this is
        # defensive against producer drift, not a current leak.) Still require >=1 eligible seat.
        any_contributor_t0 = any(
            _safe_int(c.get("t0") if isinstance(c, dict) else None) > 0 for c in rows
        )
        every_contributor_t0_zero = (not any_contributor_t0) and bool(eligible)
        pooled_t1_rate = (pooled_t1 / pooled_matched) if pooled_matched > 0 else 0.0
        # #736: count contributors whose persisted per-seat verdict is the
        # 'execution_verified' literal set by execution_verify.decide_execution_verdict
        # (scripts/execution_verify.py:807/814). This realized-P&L dimension replaces the
        # abandoned pooled_t1_rate>=0.90 gate; pooled_t1_rate is retained below as a
        # recorded diagnostic only.
        verified_seats = sum(
            1
            for c in eligible
            if (str(c.get("execution_status")) if isinstance(c, dict) else None)
            == "execution_verified"
        )

        checks = [
            (pooled_matched >= ARCHETYPE_MIN_MATCHED, f"pooled matched {pooled_matched} >= {ARCHETYPE_MIN_MATCHED}"),
            (pooled_regimes >= ARCHETYPE_MIN_REGIMES, f"pooled regimes {pooled_regimes} >= {ARCHETYPE_MIN_REGIMES}"),
            (distinct_seats >= MIN_DISTINCT_SEATS_M, f"distinct seats {distinct_seats} >= {MIN_DISTINCT_SEATS_M}"),
            (every_contributor_t0_zero, "every contributor t0==0"),
            (verified_seats >= MIN_DISTINCT_SEATS_M, f"verified seats {verified_seats} >= {MIN_DISTINCT_SEATS_M} (#736 execution_verified)"),
        ]
        status = "archetype_verified" if all(ok for ok, _ in checks) else "archetype_unverified"
        if status == "archetype_verified":
            reason = "archetype verified: " + "; ".join(text for _, text in checks)
        else:
            failed = [text for ok, text in checks if not ok]
            reason = "archetype unverified: " + "; ".join(failed)

        return {
            "pooled_matched": pooled_matched,
            "pooled_t0": pooled_t0,
            "pooled_t1": pooled_t1,
            "pooled_t2": pooled_t2,
            "pooled_regimes": pooled_regimes,
            "distinct_seats": distinct_seats,
            "every_contributor_t0_zero": every_contributor_t0_zero,
            "pooled_t1_rate": pooled_t1_rate,
            "verified_seats": verified_seats,
            "status": status,
            "reason": reason,
        }
    except Exception as exc:
        return {
            "pooled_matched": 0,
            "pooled_t0": 0,
            "pooled_t1": 0,
            "pooled_t2": 0,
            "pooled_regimes": 0,
            "distinct_seats": 0,
            "every_contributor_t0_zero": False,
            "pooled_t1_rate": 0.0,
            "verified_seats": 0,
            "status": "archetype_unverified",
            "reason": f"archetype unverified: pooling error {exc}",
        }


def decide_inheritance(seat, archetype_status, gold_gated):
    # gold_gated is retained as an observability input (the caller still records it on the
    # shadow row) but NO LONGER blocks inheritance: the gold .v.0-mark realized-fill bug
    # (#473) shipped + deployed 2026-06-08, and the residual #472 is unrealized-only —
    # open-position marks across session boundaries — which does not touch the closed
    # round-trip fills this verifier measures via nt_executions ground truth. Gold execution
    # fidelity is now trustworthy for pooling, so gold seats run the normal inheritance logic.
    try:
        own_t0 = _safe_int(seat.get("t0") if isinstance(seat, dict) else None)
        if own_t0 > 0:
            return ("not_inherited", "per-seat t0>0 fatal — never waived")
        if archetype_status != "archetype_verified":
            return ("not_inherited", "archetype not verified")
        edge_status = seat.get("edge_status") if isinstance(seat, dict) else None
        if edge_status != "edge_validated":
            return ("not_inherited", "seat winner not edge_validated")
        execution_status = seat.get("execution_status") if isinstance(seat, dict) else None
        if execution_status not in ("verifying", "pending"):
            return ("not_inherited", f"seat status {execution_status} not an inheritance candidate")
        own_regimes = _safe_int(seat.get("regimes") if isinstance(seat, dict) else None)
        own_matched = _safe_int(seat.get("matched") if isinstance(seat, dict) else None)
        own_t1_rate = (_safe_int(seat.get("t1")) / own_matched) if own_matched > 0 else 0.0
        if own_regimes < INHERIT_MIN_REGIMES:
            return (
                "inherit_pending",
                f"own regimes {own_regimes} < {INHERIT_MIN_REGIMES} (per-seat regime floor)",
            )
        elif own_matched < INHERIT_MIN_MATCHED:
            return ("inherit_pending", f"own matched {own_matched} < {INHERIT_MIN_MATCHED}")
        elif own_t1_rate < INHERIT_T1_RATE:
            return ("inherit_pending", f"own t1_rate {own_t1_rate:.3f} < {INHERIT_T1_RATE}")
        else:
            return (
                "inherit_execution_verified",
                f"would inherit: own matched {own_matched}, t1_rate {own_t1_rate:.3f}, archetype verified",
            )
    except Exception as exc:
        return ("not_inherited", f"inheritance decision error: {exc}")


def decide_demotion(seat, pnl_gap_threshold=DEMOTE_PNL_GAP_THRESHOLD):
    try:
        own_t0 = _safe_int(seat.get("t0") if isinstance(seat, dict) else None)
        if own_t0 > 0:
            return ("quarantined", f"t0={own_t0}>0 fatal fill-timing divergence")
        pnl_gap = seat.get("pnl_gap") if isinstance(seat, dict) else None
        if pnl_gap is not None and float(pnl_gap) <= pnl_gap_threshold:
            return (
                "verifying",
                f"pnl_gap {float(pnl_gap):.4f} <= {pnl_gap_threshold} P&L-gap breach",
            )
        return (None, "no divergence")
    except Exception as exc:
        return (None, f"decide_demotion error: {exc}")


def _params_from_row(row):
    try:
        params = _row_get(row, "parameters")
        if isinstance(params, dict):
            return params
        if params is None:
            return {}
        return json.loads(params)
    except Exception:
        return {}


_slippage_resolve_warned = False


def _resolve_slippage_tier(strategy_type_id):
    global _slippage_resolve_warned
    try:
        from src.strategies import get_strategy

        return getattr(get_strategy(strategy_type_id), "slippage_tier", "standard") or "standard"
    except Exception as exc:
        # Fail-safe to "standard", but surface it ONCE (SFH MED): a broken strategy registry
        # would silently mislabel every seat's entry_mechanic and collapse the archetype keyspace
        # this phase exists to calibrate. Warn-once avoids per-seat stderr spam.
        if not _slippage_resolve_warned:
            print(
                f"WARN: archetype_verify could not resolve slippage_tier via get_strategy "
                f"(falling back to 'standard' for all such seats; entry_mechanic may be "
                f"mislabeled): {exc}",
                file=sys.stderr,
            )
            _slippage_resolve_warned = True
        return "standard"


def _load_seats(db, args):
    from sqlalchemy import text

    params = {}
    where = ["ls.role = 'bench'"]
    if args.strategy_id is not None:
        where.append("ls.id = :strategy_id")
        params["strategy_id"] = args.strategy_id
    limit_clause = ""
    if args.limit is not None:
        limit_clause = " LIMIT :limit"
        params["limit"] = args.limit
    # role='live' seats are grandfathered production seats; shadow inheritance is calibrated
    # only against bench soak rows that future promotion machinery can graduate.
    return db.execute(
        text(
            "SELECT ls.id, ls.execution_status, ls.contract_size, ls.winner_id, "
            "w.edge_status, w.strategy_type_id, w.instrument_id, w.parameters, "
            "ls.matched_trades, ls.t0_count, ls.t1_count, ls.t2_count, "
            "ls.regime_buckets_covered "
            "FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def _load_inherited_verified_seats(db, args):
    from sqlalchemy import text

    params = {}
    where = ["ls.role = 'bench'", "ls.execution_status = 'execution_verified'"]
    if args.strategy_id is not None:
        where.append("ls.id = :strategy_id")
        params["strategy_id"] = args.strategy_id
    limit_clause = ""
    if args.limit is not None:
        limit_clause = " LIMIT :limit"
        params["limit"] = args.limit
    return db.execute(
        text(
            "SELECT ls.id, ls.winner_id, ls.t0_count, ls.pnl_gap "
            "FROM live_strategies ls "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def apply_inherited_demotions(db, seats, *, dry_run, armed):
    from sqlalchemy import text

    counts = {
        "demoted": 0,
        "deferred": 0,
        "skipped": 0,
        "observed": 0,
        "healthy": 0,
        "write_failures": 0,
    }
    for seat in seats or []:
        sid = _row_get(seat, "id")
        t0 = _safe_int(_row_get(seat, "t0_count"))
        pnl_gap = _row_get(seat, "pnl_gap")
        target, reason = decide_demotion({"t0": t0, "pnl_gap": pnl_gap})
        if target is None:
            counts["healthy"] += 1
        elif armed and not dry_run:
            try:
                row = db.execute(
                    text(
                        "SELECT id, demoted, reason FROM demote_inherited_bench_strategy("
                        ":id,:ts,:vd,:rs,:t0,:pg,:actor)"
                    ),
                    {
                        "id": sid,
                        "ts": target,
                        "vd": target,
                        "rs": reason,
                        "t0": t0,
                        "pg": pnl_gap,
                        "actor": "archetype_verify_demotion",
                    },
                ).fetchone()
                db.commit()
                result_reason = row[2] if row is not None else "no-op"
                if row is not None and row[1]:
                    counts["demoted"] += 1
                    print(f"DEMOTE seat {sid}: {result_reason} (target={target})")
                elif "deferred" in str(result_reason).lower():
                    counts["deferred"] += 1
                    print(f"DEMOTE DEFER seat {sid}: {result_reason}")
                else:
                    counts["skipped"] += 1
                    print(f"DEMOTE SKIP seat {sid}: {result_reason}")
            except Exception as exc:
                try:
                    db.rollback()
                except Exception:
                    pass
                counts["write_failures"] += 1
                print(f"⚠ archetype_verify demote failed for seat {sid} — rolled back: {exc}")
        else:
            counts["observed"] += 1
            print(f"DEMOTE OBSERVE seat {sid}: would demote to {target} ({reason})")
    return counts


def should_alarm_on_skips(loaded, skipped, threshold=SKIP_ALARM_FRACTION):
    """Whether a run that skipped `skipped` of `loaded` seats is a systemic failure.

    Pure (testable). A 0-seat run is not an alarm (handled by the WARN path); any run where
    the skip fraction meets/exceeds `threshold` is — a silent mass-skip must never report a
    healthy SUMMARY + exit 0 (silent-failure-hunter HIGH; mirrors execution_verify #512).
    """
    try:
        loaded = int(loaded)
        skipped = int(skipped)
    except Exception:
        return True
    if loaded <= 0:
        return False
    return (skipped / loaded) >= threshold


def _build_shadow_rows(seats):
    seat_records = []
    groups = defaultdict(list)
    skipped = 0
    for seat in seats:
        try:
            params = _params_from_row(seat)
            sl_ticks = params.get("sl_ticks")
            strategy_type_id = _row_get(seat, "strategy_type_id")
            instrument_id = _row_get(seat, "instrument_id")
            contract_size_value = _row_get(seat, "contract_size")
            slippage_tier = _resolve_slippage_tier(strategy_type_id)
            root = instrument_root(instrument_id)
            scale = contract_scale(contract_size_value)
            entry_class = entry_mechanic_class(strategy_type_id, slippage_tier)
            band = bracket_band(sl_ticks)
            key = derive_archetype_key(instrument_id, contract_size_value, strategy_type_id, slippage_tier, sl_ticks)
            matched = _safe_int(_row_get(seat, "matched_trades"))
            t0 = _safe_int(_row_get(seat, "t0_count"))
            t1 = _safe_int(_row_get(seat, "t1_count"))
            t2 = _safe_int(_row_get(seat, "t2_count"))
            regimes = _safe_int(_row_get(seat, "regime_buckets_covered"))
            seat_record = {
                "id": _row_get(seat, "id"),
                "winner_id": _row_get(seat, "winner_id"),
                "execution_status": _row_get(seat, "execution_status"),
                "edge_status": _row_get(seat, "edge_status"),
                "instrument_root": root,
                "entry_mechanic": entry_class,
                "bracket_band": band,
                "contract_scale": scale,
                "archetype_key": key,
                "matched": matched,
                "t0": t0,
                "t1": t1,
                "t2": t2,
                "regimes": regimes,
            }
            seat_records.append(seat_record)
            groups[key].append(seat_record)
        except Exception as exc:
            skipped += 1
            print(f"WARN: archetype_verify skipped seat after row error: {exc}")

    pooled_by_key = {key: pool_archetype_evidence(group) for key, group in groups.items()}
    rows = []
    for seat in seat_records:
        try:
            pooled = pooled_by_key.get(seat["archetype_key"], pool_archetype_evidence([]))
            gold_gated = seat["instrument_root"] in GOLD_GATED_ROOTS
            inherited_status, inherit_reason = decide_inheritance(seat, pooled.get("status"), gold_gated)
            seat_matched = _safe_int(seat.get("matched"))
            seat_t1_rate = (_safe_int(seat.get("t1")) / seat_matched) if seat_matched > 0 else 0.0
            rows.append(
                {
                    "archetype_key": seat["archetype_key"],
                    "live_strategy_id": seat["id"],
                    "winner_id": seat["winner_id"],
                    "instrument_root": seat["instrument_root"],
                    "entry_mechanic": seat["entry_mechanic"],
                    "bracket_band": seat["bracket_band"],
                    "contract_scale": seat["contract_scale"],
                    "pooled_matched": pooled["pooled_matched"],
                    "pooled_t0": pooled["pooled_t0"],
                    "pooled_t1": pooled["pooled_t1"],
                    "pooled_t2": pooled["pooled_t2"],
                    "pooled_regimes": pooled["pooled_regimes"],
                    "distinct_seats": pooled["distinct_seats"],
                    "pooled_t1_rate": pooled["pooled_t1_rate"],
                    "archetype_status": pooled["status"],
                    "seat_matched": seat_matched,
                    "seat_t0": _safe_int(seat.get("t0")),
                    "seat_t1": _safe_int(seat.get("t1")),
                    "seat_t1_rate": seat_t1_rate,
                    "seat_execution_status": seat["execution_status"],
                    "seat_edge_status": seat["edge_status"],
                    "inherited_status": inherited_status,
                    "inherit_reason": inherit_reason,
                    "gold_gated": gold_gated,
                    "soak_outcome": seat["execution_status"],
                }
            )
        except Exception as exc:
            skipped += 1
            print(f"WARN: archetype_verify skipped seat {seat.get('id')} after decision error: {exc}")
    return rows, pooled_by_key, skipped


def _insert_shadow_rows(db, rows):
    from sqlalchemy import text

    stmt = text(
        "INSERT INTO archetype_shadow_verdicts ("
        "archetype_key, live_strategy_id, winner_id, instrument_root, entry_mechanic, "
        "bracket_band, contract_scale, pooled_matched, pooled_t0, pooled_t1, pooled_t2, "
        "pooled_regimes, distinct_seats, pooled_t1_rate, archetype_status, seat_matched, "
        "seat_t0, seat_t1, seat_t1_rate, seat_execution_status, seat_edge_status, "
        "inherited_status, inherit_reason, gold_gated, soak_outcome"
        ") VALUES ("
        ":archetype_key, :live_strategy_id, :winner_id, :instrument_root, :entry_mechanic, "
        ":bracket_band, :contract_scale, :pooled_matched, :pooled_t0, :pooled_t1, :pooled_t2, "
        ":pooled_regimes, :distinct_seats, :pooled_t1_rate, :archetype_status, :seat_matched, "
        ":seat_t0, :seat_t1, :seat_t1_rate, :seat_execution_status, :seat_edge_status, "
        ":inherited_status, :inherit_reason, :gold_gated, :soak_outcome"
        ")"
    )
    for row in rows:
        db.execute(stmt, row)


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Produce shadow archetype-level execution-fidelity verdicts.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--strategy-id", type=int, default=None)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    armed = INHERITANCE_ENABLED

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(repo_root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import SyncSessionLocal

    print("archetype_verify: SHADOW archetype-level execution-fidelity producer")
    print(
        "archetype_verify: inheritance "
        f"operator_authorized={INHERITANCE_OPERATOR_AUTHORIZED} "
        f"write_back_armed={armed} (proof/write-back interlock)"
    )
    print(f"dry_run={args.dry_run} limit={args.limit} strategy_id={args.strategy_id}")

    db = SyncSessionLocal()
    try:
        seats = _load_seats(db, args)
        loaded_seats = len(seats)
        rows, pooled_by_key, skipped = _build_shadow_rows(seats)
        if not args.dry_run:
            try:
                _insert_shadow_rows(db, rows)
                db.commit()
            except Exception as exc:
                db.rollback()
                print(f"ALARM: archetype_verify shadow write phase failed; rolled back: {exc}")
                return 1
        inherited = _load_inherited_verified_seats(db, args)
        demote_counts = apply_inherited_demotions(
            db, inherited, dry_run=args.dry_run, armed=armed
        )
    finally:
        db.close()

    total_seats = len(rows)
    total_archetypes = len(pooled_by_key)
    archetype_verified_count = sum(1 for v in pooled_by_key.values() if v.get("status") == "archetype_verified")
    would_inherit_count = sum(1 for row in rows if row.get("inherited_status") == "inherit_execution_verified")
    inherit_pending_count = sum(1 for row in rows if row.get("inherited_status") == "inherit_pending")
    gold_gated_count = sum(1 for row in rows if row.get("gold_gated"))
    print(
        "SUMMARY "
        f"loaded_seats={loaded_seats} recorded_seats={total_seats} skipped_seats={skipped} "
        f"total_archetypes={total_archetypes} "
        f"archetype_verified_count={archetype_verified_count} "
        f"would_inherit_count={would_inherit_count} "
        f"inherit_pending_count={inherit_pending_count} "
        f"gold_gated_count={gold_gated_count}"
    )
    print(
        "DEMOTION_SUMMARY "
        f"demoted={demote_counts['demoted']} deferred={demote_counts['deferred']} "
        f"skipped={demote_counts['skipped']} observed={demote_counts['observed']} "
        f"healthy={demote_counts['healthy']} "
        f"write_failures={demote_counts['write_failures']}"
    )
    if loaded_seats == 0:
        print("WARN: archetype_verify loaded 0 seats from role='bench' cohort (no-op run; verify cohort if unexpected)")
    # A mass-skip must NOT report a healthy SUMMARY + exit 0 (silent-failure-hunter HIGH).
    # Emit the systemic ALARM token and return non-zero so a cron wrapper's EXIT_CODE path
    # reports FAILED. Per-seat skips below the threshold stay informational WARNs above.
    if should_alarm_on_skips(loaded_seats, skipped):
        print(
            f"ALARM: archetype_verify skipped {skipped}/{loaded_seats} seats on row errors "
            f"(>= {SKIP_ALARM_FRACTION:.0%}) — shadow output is unrepresentative, not a clean run"
        )
        return 1
    if demote_counts["write_failures"] > 0:
        print(
            f"ALARM: archetype_verify had {demote_counts['write_failures']} inherited-bench "
            "demotion write failure(s); demotions may not have persisted"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
