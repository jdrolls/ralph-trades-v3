"""Fill drift, latency and coverage denominators for the post-market audit (#1901 D).

Pure functions only: no database, no network, no writes. ``post_market_audit``
loads the evidence (read-only) and hands normalized trades to
``build_execution_drift_report``.

Attribution chain, all by durable identifiers::

    reference signal (audit backtest entry: exact candidate time + action)
      <- live_signal_decisions (decision_fingerprint)
      <- live_orders (decision_fingerprint, created_at = submit)
      <- nt_executions master fills (matched_order_id, matched_position_id)
      -> follower fills (existing copy-trade parity leg assignment)

No join here is made by time proximity. A trade whose chain is incomplete is
``unresolved``; a trade whose chain fans out to more than one identity is
``ambiguous``. Both stay in the denominators and are excluded from every drift
number.

Two kinds of result are reported separately and must not be conflated:

* **Decision parity** is deterministic. Matched / missing / extra / side
  mismatches have an implicit tolerance of zero. Positive live P&L never turns a
  missing or extra trade into a match.
* **Fill drift** is empirical. Raw adverse drift is reported in ticks and dollars
  next to a tolerance that must cite a calibration source. No calibrated fill
  tolerance exists yet, so every tolerance reports ``uncalibrated`` and
  ``within_tolerance`` is ``None`` rather than an invented threshold.

Sign convention: adverse = positive = worse for the trader, for both long and
short, entry and exit. Dollars = ticks x tick_value x filled quantity.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from statistics import median
from typing import Any

import pandas as pd

# Tick value per root. SINGLE SOURCE OF TRUTH is
# ``ApexPhaseSimulator.INSTRUMENT_CONFIG[root]["tick_value"]`` (engine/src/core/apex.py);
# this mirrors it so the audit runtime need not import apex, exactly like
# ``post_market_audit.COPY_TRADE_POINT_VALUE_BY_ROOT`` mirrors ``point_value``.
# ``test_tick_value_map_matches_apex_instrument_config`` fails loudly on drift.
TICK_VALUE_BY_ROOT: dict[str, float] = {
    "NQ": 5.0, "MNQ": 0.5, "ES": 12.5, "MES": 1.25, "YM": 5.0, "MYM": 0.5,
    "RTY": 5.0, "M2K": 0.5,
    "CL": 10.0, "MCL": 1.0, "NG": 10.0, "MNG": 1.0, "QM": 12.5,
    "GC": 10.0, "MGC": 1.0, "SI": 25.0, "SIL": 5.0, "HG": 12.5, "PL": 5.0,
    "ZT": 15.625, "ZF": 7.8125, "ZN": 15.625, "ZB": 31.25, "UB": 31.25, "SR3": 6.25,
    "6E": 6.25, "M6E": 1.0, "6B": 6.25, "M6B": 0.625, "6A": 10.0, "M6A": 1.0,
    "6C": 5.0, "6J": 6.25, "6S": 12.5,
    "ZC": 12.5, "ZS": 12.5,
}

# Point value per root, mirrored from the same apex config (see above).
_POINT_VALUE_BY_ROOT: dict[str, float] = {
    "NQ": 20.0, "MNQ": 2.0, "ES": 50.0, "MES": 5.0, "YM": 5.0, "MYM": 0.5,
    "RTY": 50.0, "M2K": 5.0,
    "CL": 1000.0, "MCL": 100.0, "NG": 10000.0, "MNG": 100.0, "QM": 500.0,
    "GC": 100.0, "MGC": 10.0, "SI": 5000.0, "SIL": 1000.0, "HG": 25000.0, "PL": 50.0,
    "ZT": 2000.0, "ZF": 1000.0, "ZN": 1000.0, "ZB": 1000.0, "UB": 1000.0, "SR3": 2500.0,
    "6E": 125000.0, "M6E": 10000.0, "6B": 62500.0, "M6B": 6250.0, "6A": 100000.0,
    "M6A": 10000.0, "6C": 100000.0, "6J": 12500000.0, "6S": 125000.0,
    "ZC": 50.0, "ZS": 50.0,
}

# Calibrated empirical fill tolerances, keyed by (instrument_root, metric).
# Each value MUST be {"ticks": float, "source": "<where the number came from>"}
# — e.g. a fidelity_evaluator_calibrations row id or a committed calibration
# report. Deliberately EMPTY: as of #1901 no fill-drift tolerance has been
# calibrated from observed fills, and inventing one would turn raw drift into a
# false pass/fail. Consumers read ``status == "uncalibrated"``.
FILL_DRIFT_TOLERANCES: dict[tuple[str, str], dict[str, Any]] = {}

UNCALIBRATED_REASON = (
    "no calibrated fill-drift tolerance exists (FILL_DRIFT_TOLERANCES is empty); "
    "raw drift is reported without a pass/fail threshold"
)

REFERENCE_PRICE_BASIS = (
    "audit backtest entry bar OPEN (vectorized next-entry bar), before the "
    "backtest's modeled slippage/cost"
)

DRIFT_METRICS = (
    "entry_master_vs_reference",
    "exit_master_vs_intended",
    "entry_follower_vs_master",
    "entry_follower_vs_reference",
    "exit_follower_vs_master",
)
LATENCY_SEGMENTS = (
    "signal_to_submit",
    "submit_to_master_fill",
    "signal_to_master_fill",
    "master_to_follower_fill",
)


# ── primitives ───────────────────────────────────────────────────────────

def instrument_root(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().split(" ")[0].split(".")[0].upper()


def point_value_for_root(root: Any) -> float | None:
    return _POINT_VALUE_BY_ROOT.get(instrument_root(root))


def instrument_tick_spec(root: Any) -> dict | None:
    key = instrument_root(root)
    tick_value = TICK_VALUE_BY_ROOT.get(key)
    point_value = _POINT_VALUE_BY_ROOT.get(key)
    if not tick_value or not point_value:
        return None
    return {
        "root": key,
        "tick_size": tick_value / point_value,
        "tick_value": tick_value,
        "point_value": point_value,
    }


def fill_drift_tolerance(root: Any, metric: str) -> dict:
    entry = FILL_DRIFT_TOLERANCES.get((instrument_root(root), metric))
    if not entry or entry.get("ticks") is None or not entry.get("source"):
        return {"status": "uncalibrated", "ticks": None, "source": None,
                "reason": UNCALIBRATED_REASON}
    return {"status": "calibrated", "ticks": float(entry["ticks"]),
            "source": str(entry["source"]), "reason": None}


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _utc_naive(value: Any) -> pd.Timestamp | None:
    """Normalize to tz-naive UTC. Naive inputs are UTC (the DB convention)."""
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts


def _fill_identity(fill: Mapping) -> Any:
    for key in ("id", "execution_id", "native_execution_id"):
        value = fill.get(key)
        if value not in (None, ""):
            return (key, str(value))
    return None


def weighted_average_fill(fills: Iterable[Mapping] | None) -> dict:
    """Quantity-weighted average price of one leg; each durable fill counted once.

    Fills without a durable identity cannot be proven duplicates, so they are
    all kept (the caller's leg assignment already uses each row once).
    """
    seen: set = set()
    total_qty = 0.0
    notional = 0.0
    times: list[pd.Timestamp] = []
    fill_count = duplicates = malformed = 0
    for fill in fills or []:
        identity = _fill_identity(fill)
        if identity is not None:
            if identity in seen:
                duplicates += 1
                continue
            seen.add(identity)
        price = _finite(fill.get("price"))
        qty = _finite(fill.get("quantity"))
        qty = abs(qty) if qty is not None else None
        if price is None or not qty:
            malformed += 1
            continue
        fill_count += 1
        total_qty += qty
        notional += price * qty
        ts = _utc_naive(fill.get("nt_time"))
        if ts is not None:
            times.append(ts)
    if total_qty <= 0:
        return {"status": "unavailable", "price": None, "quantity": 0,
                "fill_count": 0, "duplicate_fill_count": duplicates,
                "malformed_fill_count": malformed, "first_time": None,
                "last_time": None, "reason": "no valid fills"}
    qty_out: float | int = int(total_qty) if float(total_qty).is_integer() else total_qty
    return {
        "status": "available",
        "price": notional / total_qty,
        "quantity": qty_out,
        "fill_count": fill_count,
        "duplicate_fill_count": duplicates,
        "malformed_fill_count": malformed,
        "first_time": min(times) if times else None,
        "last_time": max(times) if times else None,
        "reason": None,
    }


def adverse_fill_drift(side: Any, leg: str, reference_price: Any, actual_price: Any,
                       quantity: Any, root: Any, metric: str | None = None) -> dict:
    """Adverse drift of ``actual`` vs ``reference``; positive = worse for the trader."""
    tolerance = fill_drift_tolerance(root, metric or f"{leg}")

    def _unavailable(reason: str) -> dict:
        return {"status": "unavailable", "points": None, "ticks": None,
                "dollars": None, "reason": reason, "tolerance": tolerance,
                "within_tolerance": None}

    side_s = str(side or "").strip().lower()
    sign = 1 if side_s == "long" else -1 if side_s == "short" else None
    if sign is None:
        return _unavailable(f"unknown position side {side!r}")
    if leg not in {"entry", "exit"}:
        return _unavailable(f"unknown leg {leg!r}")
    ref = _finite(reference_price)
    if ref is None:
        return _unavailable("reference price unavailable")
    act = _finite(actual_price)
    if act is None:
        return _unavailable("actual fill price unavailable")
    spec = instrument_tick_spec(root)
    if spec is None:
        return _unavailable(f"no tick config for instrument root {instrument_root(root) or '?'}")
    qty = _finite(quantity)
    qty = abs(qty) if qty is not None else None
    if not qty:
        return _unavailable("filled quantity unavailable")
    points = (act - ref) * sign if leg == "entry" else (ref - act) * sign
    ticks = points / spec["tick_size"]
    dollars = ticks * spec["tick_value"] * qty
    within = None
    if tolerance["status"] == "calibrated":
        within = ticks <= tolerance["ticks"]
    # ``+ 0.0`` normalizes IEEE negative zero so a zero drift never renders as "-0.00".
    return {"status": "available", "points": points + 0.0, "ticks": round(ticks, 6) + 0.0,
            "dollars": round(dollars, 6) + 0.0, "reason": None, "tolerance": tolerance,
            "within_tolerance": within}


def _excluded(reason: str) -> dict:
    return {"status": "excluded", "points": None, "ticks": None, "dollars": None,
            "reason": reason, "tolerance": None, "within_tolerance": None}


def _latency(start: Any, end: Any, start_label: str, end_label: str) -> dict:
    a, b = _utc_naive(start), _utc_naive(end)
    missing = [label for label, value in ((start_label, a), (end_label, b)) if value is None]
    if missing:
        return {"status": "unavailable", "seconds": None,
                "reason": f"{' and '.join(missing)} time unavailable"}
    return {"status": "available", "seconds": round((b - a).total_seconds(), 3), "reason": None}


def latency_breakdown(reference_time: Any, submit_time: Any, master_fill_time: Any,
                      follower_fill_time: Any) -> dict:
    """Latency segments in seconds; any missing endpoint is ``unavailable``, never 0."""
    return {
        "signal_to_submit": _latency(reference_time, submit_time, "reference signal", "order submit"),
        "submit_to_master_fill": _latency(submit_time, master_fill_time, "order submit", "master fill"),
        "signal_to_master_fill": _latency(reference_time, master_fill_time, "reference signal", "master fill"),
        "master_to_follower_fill": _latency(master_fill_time, follower_fill_time, "master fill", "follower fill"),
    }


# ── durable attribution ──────────────────────────────────────────────────

# A follower leg the copy-trade matcher selected by time window alone. It is
# counted in coverage and never contributes drift (Sol review, PR #2172).
UNRESOLVED_FOLLOWER_ATTRIBUTION = "unresolved_follower_attribution"
FOLLOWER_COVERAGE_KEYS = ("legs", "resolved", "ambiguous", "unresolved", UNRESOLVED_FOLLOWER_ATTRIBUTION)


def follower_leg_is_durable(follower: Mapping, source_position_id: Any) -> tuple[bool, str | None]:
    """A follower leg is durable only if EVERY fill links back to the source position.

    The link is ``matched_position_id == source position id`` on each follower
    fill. The copy-trade matcher assigns mirror fills by account/side/time
    window; that placement is not attribution, so absent a durable link the
    leg is reported as ``unresolved_follower_attribution``.
    """
    fills = [*(follower.get("entry_fills") or []), *(follower.get("exit_fills") or [])]
    if not fills:
        return False, "follower leg has no fills"
    try:
        source_id = int(source_position_id)
    except (TypeError, ValueError):
        return False, "source position id unavailable"
    unlinked = 0
    for fill in fills:
        try:
            linked = int(fill.get("matched_position_id")) == source_id
        except (TypeError, ValueError):
            linked = False
        unlinked += 0 if linked else 1
    if unlinked:
        return False, (f"{unlinked} of {len(fills)} follower fills lack a durable link to source "
                       f"position {source_id} (proximity-only copy-trade assignment)")
    return True, None

def _chain(status: str, reason: str | None, **fields) -> dict:
    out = {"status": status, "reason": reason, "decision_fingerprint": None,
           "candidate_time": None, "action": None, "submit_time": None,
           "order_ids": []}
    out.update(fields)
    return out


def resolve_entry_chain(entry_fills: Sequence[Mapping] | None,
                        orders_by_id: Mapping[Any, Mapping],
                        decisions_by_fingerprint: Mapping[str, Sequence[Mapping]]) -> dict:
    """Follow master entry fills -> live_orders -> live_signal_decisions by id only."""
    fills = list(entry_fills or [])
    if not fills:
        return _chain(
            "unresolved",
            "no master entry fill linked by matched_position_id (entry fills linked only by "
            "matched_order_id have no durable order->position link; not joined by proximity)",
        )
    # Every fill must carry the link: one unattested partial would otherwise put
    # its quantity into matched coverage and drift (Sol review, PR #2172).
    unlinked = sum(1 for f in fills if f.get("matched_order_id") in (None, ""))
    if unlinked == len(fills):
        return _chain("unresolved", "master entry fills carry no matched_order_id")
    if unlinked:
        return _chain("unresolved",
                      f"{unlinked} of {len(fills)} master entry fills carry no matched_order_id")
    try:
        order_ids = sorted({int(f["matched_order_id"]) for f in fills})
    except (TypeError, ValueError):
        return _chain("unresolved", "master entry fill has a malformed matched_order_id")
    orders = [orders_by_id.get(oid) for oid in order_ids]
    if any(order is None for order in orders):
        return _chain("unresolved", "matched_order_id not found in live_orders",
                      order_ids=order_ids)
    submit_out = min(
        (o.get("created_at") for o in orders if o.get("created_at") is not None),
        key=_utc_naive, default=None,
    )
    missing_fp = [o.get("id") for o in orders if not o.get("decision_fingerprint")]
    if missing_fp:
        return _chain("unresolved",
                      f"{len(missing_fp)} of {len(orders)} entry orders have no decision_fingerprint",
                      order_ids=order_ids, submit_time=submit_out)
    fingerprints = sorted({str(o.get("decision_fingerprint")) for o in orders})
    if len(fingerprints) > 1:
        return _chain("ambiguous", f"{len(fingerprints)} distinct decision fingerprints",
                      order_ids=order_ids, submit_time=submit_out)
    fingerprint = fingerprints[0]
    receipts = list(decisions_by_fingerprint.get(fingerprint) or [])
    identities = {(_utc_naive(r.get("candidate_time")), r.get("action")) for r in receipts}
    if not receipts:
        return _chain("unresolved", "no live_signal_decisions receipt for decision_fingerprint",
                      decision_fingerprint=fingerprint, order_ids=order_ids,
                      submit_time=submit_out)
    if len(identities) > 1:
        return _chain("ambiguous", f"{len(identities)} distinct receipts share the fingerprint",
                      decision_fingerprint=fingerprint, order_ids=order_ids,
                      submit_time=submit_out)
    receipt = receipts[0]
    if receipt.get("candidate_time") is None or receipt.get("action") not in {"Buy", "Sell"}:
        return _chain("unresolved", "decision receipt identity is malformed",
                      decision_fingerprint=fingerprint, order_ids=order_ids,
                      submit_time=submit_out)
    return _chain("resolved", None, decision_fingerprint=fingerprint,
                  candidate_time=receipt["candidate_time"], action=receipt["action"],
                  order_ids=order_ids, submit_time=submit_out)


# ── report ───────────────────────────────────────────────────────────────

def _drift_summary(values: list[dict], metric: str, roots: set[str]) -> dict:
    available = [v for v in values if v.get("status") == "available"]
    ticks = [float(v["ticks"]) for v in available]
    dollars = [float(v["dollars"]) for v in available]
    candidates = [fill_drift_tolerance(root, metric) for root in sorted(roots)] or [
        fill_drift_tolerance("", metric)
    ]
    tolerance = candidates[0]
    if any(c != tolerance for c in candidates[1:]):
        tolerance = {"status": "mixed", "ticks": None, "source": None,
                     "reason": "per-instrument tolerances differ; see per-trade records"}
    return {
        "n": len(available),
        "excluded": sum(1 for v in values if v.get("status") == "excluded"),
        "unavailable": sum(1 for v in values if v.get("status") == "unavailable"),
        "mean_ticks": round(sum(ticks) / len(ticks), 4) if ticks else None,
        "median_ticks": round(median(ticks), 4) if ticks else None,
        "max_adverse_ticks": round(max(ticks), 4) if ticks else None,
        "total_dollars": round(sum(dollars), 2) if dollars else None,
        "tolerance": tolerance,
        "outside_tolerance": (
            sum(1 for v in available if v.get("within_tolerance") is False)
            if tolerance.get("status") == "calibrated" else None
        ),
    }


def _latency_summary(values: list[dict]) -> dict:
    seconds = [float(v["seconds"]) for v in values if v.get("status") == "available"]
    return {
        "n": len(seconds),
        "unavailable": sum(1 for v in values if v.get("status") != "available"),
        "median_s": round(median(seconds), 3) if seconds else None,
        "max_s": round(max(seconds), 3) if seconds else None,
    }


def _reference_index(reference: Mapping | None) -> tuple[bool, str | None, dict]:
    if not reference or reference.get("status") != "available":
        reason = (reference or {}).get("reason") or "no reference signals for strategy"
        return False, reason, {}
    index: dict[tuple, list[int]] = {}
    for idx, entry in enumerate(reference.get("entries") or []):
        index.setdefault((_utc_naive(entry.get("time")), entry.get("action")), []).append(idx)
    return True, None, index


def _side_action(side: str) -> str | None:
    return {"long": "Buy", "short": "Sell"}.get(str(side or "").lower())


def _empty_coverage(reference_available: bool, reference_count: int | None) -> dict:
    return {
        "reference_signals": reference_count if reference_available else None,
        "live_trades": 0,
        "matched": 0,
        "missing": 0 if reference_available else None,
        "extra": 0 if reference_available else None,
        "unresolved": 0,
        "ambiguous": 0,
        "reference_unavailable": 0,
        "reference_signals_ambiguous": 0 if reference_available else None,
        "exit_attribution_unresolved": 0,
        "coverage_ratio": None,
    }


def build_execution_drift_report(trades: Sequence[Mapping],
                                 reference_by_strategy: Mapping[int, Mapping],
                                 strategy_ids: Iterable[int] | None = None) -> dict:
    """Attribute trades to reference signals and summarize drift/latency/coverage."""
    trades_by_sid: dict[int, list[Mapping]] = {}
    for trade in trades or []:
        trades_by_sid.setdefault(int(trade["strategy_id"]), []).append(trade)
    sids = sorted(set(int(s) for s in (strategy_ids or [])) | set(trades_by_sid))

    trade_records: list[dict] = []
    strategies: dict[int, dict] = {}
    for sid in sids:
        reference = reference_by_strategy.get(sid)
        ref_available, ref_reason, ref_index = _reference_index(reference)
        ref_entries = list((reference or {}).get("entries") or []) if ref_available else []
        sid_trades = trades_by_sid.get(sid, [])

        # Pass 1: which reference entry does each resolved trade claim (exact identity)?
        claims: dict[int, list[int]] = {}
        claim_of: dict[int, int | None] = {}
        for t_idx, trade in enumerate(sid_trades):
            chain = trade.get("entry_chain") or {}
            if chain.get("status") != "resolved" or not ref_available:
                continue
            hits = ref_index.get((_utc_naive(chain.get("candidate_time")), chain.get("action")), [])
            claim_of[t_idx] = hits[0] if len(hits) == 1 else None
            if len(hits) == 1:
                claims.setdefault(hits[0], []).append(t_idx)

        coverage = _empty_coverage(ref_available, len(ref_entries))
        decision = {"side_mismatches": 0}
        metric_values: dict[str, list[dict]] = {m: [] for m in DRIFT_METRICS}
        latency_values: dict[str, list[dict]] = {s: [] for s in LATENCY_SEGMENTS}
        follower_cov = {k: 0 for k in FOLLOWER_COVERAGE_KEYS}
        roots: set[str] = set()
        live_pnl = 0.0
        live_pnl_known = True

        for t_idx, trade in enumerate(sid_trades):
            coverage["live_trades"] += 1
            chain = trade.get("entry_chain") or {}
            side = str(trade.get("side") or "").lower()
            root = instrument_root(trade.get("instrument_root"))
            roots.add(root)
            pnl = _finite(trade.get("realized_pnl"))
            if pnl is None:
                live_pnl_known = False
            else:
                live_pnl += pnl

            reason = chain.get("reason")
            ref_entry = None
            if chain.get("status") == "ambiguous":
                outcome = "ambiguous"
            elif chain.get("status") != "resolved":
                outcome = "unresolved"
                reason = reason or "attribution chain incomplete"
            elif not ref_available:
                outcome = "reference_unavailable"
                reason = ref_reason
            else:
                hit = claim_of.get(t_idx)
                key = (_utc_naive(chain.get("candidate_time")), chain.get("action"))
                if hit is None and len(ref_index.get(key, [])) > 1:
                    outcome, reason = "ambiguous", "decision matches more than one reference signal"
                elif hit is None:
                    outcome, reason = "extra", "no reference signal at the decision's candidate time/action"
                elif len(claims.get(hit, [])) > 1:
                    outcome, reason = "ambiguous", "reference signal claimed by more than one live trade"
                else:
                    outcome, reason = "matched", None
                    ref_entry = ref_entries[hit]
            coverage[outcome] = coverage.get(outcome, 0) + 1

            side_mismatch = None
            if chain.get("status") == "resolved":
                side_mismatch = chain.get("action") != _side_action(side)
                if side_mismatch:
                    decision["side_mismatches"] += 1

            master_entry = weighted_average_fill(trade.get("master_entry_fills"))
            master_exit = weighted_average_fill(trade.get("master_exit_fills"))
            reference_price = (ref_entry or {}).get("reference_price")
            reference_time = (ref_entry or {}).get("reference_time")

            if outcome == "matched":
                entry_vs_ref = adverse_fill_drift(
                    side, "entry", reference_price, master_entry["price"],
                    master_entry["quantity"], root, "entry_master_vs_reference")
            elif outcome in {"ambiguous", "unresolved"}:
                entry_vs_ref = _excluded(f"attribution {outcome}: {reason}")
            else:
                entry_vs_ref = adverse_fill_drift(
                    side, "entry", None, master_entry["price"], master_entry["quantity"],
                    root, "entry_master_vs_reference")
                entry_vs_ref["reason"] = (
                    f"reference unavailable: {reason}" if outcome == "reference_unavailable"
                    else f"no reference signal ({outcome})"
                )
            metric_values["entry_master_vs_reference"].append(entry_vs_ref)

            intended_exit = trade.get("intended_exit") or {}
            if intended_exit.get("status") in {"unresolved", "ambiguous"}:
                # Bracket identity not attributable (e.g. recycled NT order id):
                # counted in coverage, never priced.
                coverage["exit_attribution_unresolved"] += 1
                exit_vs_intended = _excluded(
                    f"intended exit attribution unresolved: {intended_exit.get('reason') or 'unattested'}")
            else:
                exit_vs_intended = adverse_fill_drift(
                    side, "exit", intended_exit.get("price"), master_exit["price"],
                    master_exit["quantity"], root, "exit_master_vs_intended")
                if exit_vs_intended["status"] == "unavailable" and intended_exit.get("price") is None:
                    exit_vs_intended["reason"] = intended_exit.get("reason") or "intended exit price unavailable"
            metric_values["exit_master_vs_intended"].append(exit_vs_intended)

            signal_time = reference_time if outcome == "matched" else None
            submit_time = chain.get("submit_time") if chain.get("status") != "ambiguous" else None

            follower_records = []
            first_follower_time = None
            for follower in trade.get("followers") or []:
                follower_cov["legs"] += 1
                f_status = str(follower.get("status") or "unresolved")
                f_reason = follower.get("reason")
                if f_status == "resolved":
                    durable, why_not = follower_leg_is_durable(follower, trade.get("position_id"))
                    if not durable:
                        f_status, f_reason = UNRESOLVED_FOLLOWER_ATTRIBUTION, why_not
                follower = {**follower, "reason": f_reason}
                follower_cov[f_status if f_status in follower_cov else "unresolved"] += 1
                f_entry = weighted_average_fill(follower.get("entry_fills"))
                f_exit = weighted_average_fill(follower.get("exit_fills"))
                if f_status == "resolved":
                    e_vs_master = adverse_fill_drift(
                        side, "entry", master_entry["price"], f_entry["price"],
                        f_entry["quantity"], root, "entry_follower_vs_master")
                    e_vs_ref = (
                        adverse_fill_drift(side, "entry", reference_price, f_entry["price"],
                                           f_entry["quantity"], root, "entry_follower_vs_reference")
                        if outcome == "matched" else
                        _excluded(f"attribution {outcome}") if outcome in {"ambiguous", "unresolved"}
                        else adverse_fill_drift(side, "entry", None, f_entry["price"],
                                                f_entry["quantity"], root, "entry_follower_vs_reference")
                    )
                    x_vs_master = adverse_fill_drift(
                        side, "exit", master_exit["price"], f_exit["price"],
                        f_exit["quantity"], root, "exit_follower_vs_master")
                    f_latency = _latency(master_entry["first_time"], f_entry["first_time"],
                                         "master fill", "follower fill")
                    if f_entry["first_time"] is not None and (
                        first_follower_time is None or f_entry["first_time"] < first_follower_time
                    ):
                        first_follower_time = f_entry["first_time"]
                else:
                    why = f"follower attribution {f_status}: {follower.get('reason') or 'unattested'}"
                    e_vs_master = _excluded(why)
                    e_vs_ref = _excluded(why)
                    x_vs_master = _excluded(why)
                    f_latency = {"status": "excluded", "seconds": None, "reason": why}
                metric_values["entry_follower_vs_master"].append(e_vs_master)
                metric_values["entry_follower_vs_reference"].append(e_vs_ref)
                metric_values["exit_follower_vs_master"].append(x_vs_master)
                follower_records.append({
                    "account": follower.get("account"),
                    "attribution": f_status,
                    "attribution_reason": follower.get("reason"),
                    "entry_fill": f_entry,
                    "exit_fill": f_exit,
                    "entry_drift_vs_master": e_vs_master,
                    "entry_drift_vs_reference": e_vs_ref,
                    "exit_drift_vs_master": x_vs_master,
                    "latency_master_to_follower_fill": f_latency,
                })

            latency = latency_breakdown(signal_time, submit_time, master_entry["first_time"],
                                        first_follower_time)
            if not trade.get("followers"):
                latency["master_to_follower_fill"] = {
                    "status": "unavailable", "seconds": None, "reason": "no follower leg for this trade",
                }
            if outcome != "matched":
                for seg in ("signal_to_submit", "signal_to_master_fill"):
                    latency[seg]["reason"] = f"reference signal unavailable ({outcome})"
            for seg in LATENCY_SEGMENTS:
                latency_values[seg].append(latency[seg])

            trade_records.append({
                "strategy_id": sid,
                "position_id": trade.get("position_id"),
                "is_bench": bool(trade.get("is_bench")),
                "side": side,
                "quantity": trade.get("quantity"),
                "instrument_root": root,
                "realized_pnl": pnl,
                "decision": {
                    "outcome": outcome,
                    "reason": reason,
                    "side_mismatch": side_mismatch,
                    "decision_fingerprint": chain.get("decision_fingerprint"),
                    "candidate_time": chain.get("candidate_time"),
                    "action": chain.get("action"),
                    "order_ids": chain.get("order_ids") or [],
                },
                "reference": {
                    "price": reference_price,
                    "time": reference_time,
                    "basis": REFERENCE_PRICE_BASIS if ref_entry else None,
                },
                "master_entry_fill": master_entry,
                "master_exit_fill": master_exit,
                "intended_exit": dict(intended_exit),
                "entry_drift": {"master_vs_reference": entry_vs_ref},
                "exit_drift": {"master_vs_intended": exit_vs_intended},
                "latency": latency,
                "followers": follower_records,
            })

        if ref_available:
            claimed_singly = {idx for idx, owners in claims.items() if len(owners) == 1}
            claimed_multi = {idx for idx, owners in claims.items() if len(owners) > 1}
            coverage["reference_signals_ambiguous"] = len(claimed_multi)
            coverage["missing"] = len(ref_entries) - len(claimed_singly) - len(claimed_multi)
            coverage["coverage_ratio"] = f"{coverage['matched']}/{len(ref_entries)}"

        if not ref_available:
            status = "UNAVAILABLE"
        elif coverage["missing"] or coverage["extra"] or decision["side_mismatches"]:
            status = "DIVERGENT"
        elif coverage["unresolved"] or coverage["ambiguous"] or coverage["reference_signals_ambiguous"]:
            status = "INCOMPLETE"
        else:
            status = "MATCH"
        strategies[sid] = {
            "strategy_id": sid,
            "is_bench": any(bool(t.get("is_bench")) for t in sid_trades),
            "reference_status": "available" if ref_available else "unavailable",
            "reference_reason": ref_reason,
            "coverage": coverage,
            "live_pnl": round(live_pnl, 2) if live_pnl_known and sid_trades else (
                None if sid_trades else 0.0),
            "decision_parity": {
                "status": status,
                "reason": ref_reason if not ref_available else None,
                "side_mismatches": decision["side_mismatches"],
                "positive_pnl_does_not_excuse": bool(
                    status == "DIVERGENT" and live_pnl_known and live_pnl > 0
                ),
            },
            "fill_drift": {m: _drift_summary(metric_values[m], m, roots - {""}) for m in DRIFT_METRICS},
            "latency": {s: _latency_summary(latency_values[s]) for s in LATENCY_SEGMENTS},
            "follower_coverage": follower_cov,
            "_metric_values": metric_values,
            "_latency_values": latency_values,
            "_roots": roots,
        }

    overall = _overall(strategies)
    for summary in strategies.values():
        for key in ("_metric_values", "_latency_values", "_roots"):
            summary.pop(key, None)
    return {
        "trades": trade_records,
        "strategies": strategies,
        "overall": overall,
        "tolerance_calibration": {
            "status": "calibrated" if FILL_DRIFT_TOLERANCES else "uncalibrated",
            "source": sorted({str(v.get("source")) for v in FILL_DRIFT_TOLERANCES.values()}) or None,
            "reason": None if FILL_DRIFT_TOLERANCES else UNCALIBRATED_REASON,
        },
        "reference_price_basis": REFERENCE_PRICE_BASIS,
    }


def _overall(strategies: Mapping[int, dict]) -> dict:
    count_keys = ("live_trades", "matched", "unresolved", "ambiguous", "reference_unavailable",
                  "exit_attribution_unresolved")
    coverage: dict[str, Any] = {k: sum(s["coverage"][k] for s in strategies.values()) for k in count_keys}
    available = [s for s in strategies.values() if s["reference_status"] == "available"]
    unavailable = len(strategies) - len(available)
    for key in ("reference_signals", "missing", "extra", "reference_signals_ambiguous"):
        # Only sum where the reference exists; report None when NO strategy has one.
        coverage[key] = sum(s["coverage"][key] for s in available) if available else None
    coverage["strategies_reference_available"] = len(available)
    coverage["strategies_reference_unavailable"] = unavailable
    matched_on_available = sum(s["coverage"]["matched"] for s in available)
    coverage["coverage_ratio"] = (
        f"{matched_on_available}/{coverage['reference_signals']}" if available else None
    )
    statuses = [s["decision_parity"]["status"] for s in strategies.values()]
    if "DIVERGENT" in statuses:
        status = "DIVERGENT"
    elif "INCOMPLETE" in statuses:
        status = "INCOMPLETE"
    elif statuses and all(st == "UNAVAILABLE" for st in statuses):
        status = "UNAVAILABLE"
    elif "UNAVAILABLE" in statuses:
        status = "PARTIAL"
    else:
        status = "MATCH" if statuses else "UNAVAILABLE"
    pnls = [s["live_pnl"] for s in strategies.values()]
    live_pnl = None if any(p is None for p in pnls) else round(sum(pnls), 2)
    roots = set().union(*(s["_roots"] for s in strategies.values())) if strategies else set()
    follower_cov = {k: sum(s["follower_coverage"][k] for s in strategies.values())
                    for k in FOLLOWER_COVERAGE_KEYS}
    return {
        "coverage": coverage,
        "live_pnl": live_pnl,
        "decision_parity": {
            "status": status,
            "side_mismatches": sum(s["decision_parity"]["side_mismatches"] for s in strategies.values()),
            "divergent_strategy_ids": sorted(
                sid for sid, s in strategies.items() if s["decision_parity"]["status"] == "DIVERGENT"
            ),
            "positive_pnl_does_not_excuse": any(
                s["decision_parity"]["positive_pnl_does_not_excuse"] for s in strategies.values()
            ),
        },
        "fill_drift": {
            m: _drift_summary(
                [v for s in strategies.values() for v in s["_metric_values"][m]], m, roots - {""}
            )
            for m in DRIFT_METRICS
        },
        "latency": {
            seg: _latency_summary([v for s in strategies.values() for v in s["_latency_values"][seg]])
            for seg in LATENCY_SEGMENTS
        },
        "follower_coverage": follower_cov,
    }


# ── output ───────────────────────────────────────────────────────────────

def execution_drift_summary_payload(report: Mapping) -> dict:
    """Compact machine-readable summary (no per-trade rows)."""
    return {
        "overall": report["overall"],
        "strategies": {str(sid): s for sid, s in report["strategies"].items()},
        "tolerance_calibration": report["tolerance_calibration"],
        "reference_price_basis": report.get("reference_price_basis"),
    }


def _fmt_drift(summary: Mapping) -> str:
    if not summary["n"]:
        extra = []
        if summary["unavailable"]:
            extra.append(f"unavailable={summary['unavailable']}")
        if summary["excluded"]:
            extra.append(f"excluded={summary['excluded']}")
        return "n=0" + (f" ({', '.join(extra)})" if extra else "")
    tol = summary["tolerance"] or {}
    tol_s = (
        f"tol={tol['ticks']}t [{tol['source']}] outside={summary['outside_tolerance']}"
        if tol.get("status") == "calibrated" else f"tol={tol.get('status')}"
    )
    parts = [
        f"n={summary['n']}",
        f"mean={summary['mean_ticks']:+.2f}t",
        f"max={summary['max_adverse_ticks']:+.2f}t",
        f"total=${summary['total_dollars']:+,.2f}",
        tol_s,
    ]
    if summary["unavailable"]:
        parts.append(f"unavailable={summary['unavailable']}")
    if summary["excluded"]:
        parts.append(f"excluded={summary['excluded']}")
    return " ".join(parts)


def _fmt_latency(summary: Mapping) -> str:
    if not summary["n"]:
        return f"n=0 (unavailable={summary['unavailable']})"
    return (f"n={summary['n']} median={summary['median_s']:.1f}s max={summary['max_s']:.1f}s"
            + (f" unavailable={summary['unavailable']}" if summary["unavailable"] else ""))


def _fmt_coverage(cov: Mapping) -> str:
    if cov.get("reference_signals") is None:
        head = "reference unavailable"
    else:
        head = (f"matched {cov['matched']}/{cov['reference_signals']} reference signals "
                f"missing={cov['missing']} extra={cov['extra']}")
    return (f"{head} | live={cov['live_trades']} unresolved={cov['unresolved']} "
            f"ambiguous={cov['ambiguous']} reference_unavailable={cov['reference_unavailable']} "
            f"exit_attribution_unresolved={cov.get('exit_attribution_unresolved', 0)}")


def render_execution_drift_lines(report: Mapping) -> list[str]:
    """Human report section. Decision parity first; empirical fill drift second."""
    lines = ["", "=" * 80, "EXECUTION DRIFT & COVERAGE (#1901) — decision parity vs empirical fills", "=" * 80]
    overall = report["overall"]
    dp = overall["decision_parity"]
    lines.append(f"  DECISION PARITY (deterministic, zero tolerance): {dp['status']}")
    lines.append(f"    overall: {_fmt_coverage(overall['coverage'])}")
    if overall["coverage"].get("strategies_reference_unavailable"):
        lines.append(
            f"    reference unavailable for {overall['coverage']['strategies_reference_unavailable']} "
            f"strateg(ies) — not counted as matches"
        )
    if dp["positive_pnl_does_not_excuse"]:
        lines.append("    ⚠ positive live P&L on a DIVERGENT strategy — P&L does not excuse missing/extra trades")
    for sid, s in sorted(report["strategies"].items()):
        cov = s["coverage"]
        if not cov["live_trades"] and s["reference_status"] != "available":
            continue
        bench = " [bench]" if s["is_bench"] else ""
        pnl = "?" if s["live_pnl"] is None else f"${s['live_pnl']:+,.2f}"
        lines.append(
            f"    sid={sid}{bench} {s['decision_parity']['status']}: {_fmt_coverage(cov)} "
            f"side_mismatch={s['decision_parity']['side_mismatches']} live_pnl={pnl}"
        )
        if s["reference_status"] != "available":
            lines.append(f"      reference: {s['reference_reason']}")
    cal = report["tolerance_calibration"]
    lines.append(
        f"  FILL DRIFT (empirical; adverse=+; tolerance {cal['status']}"
        + (f" — {cal['reason']}" if cal.get("reason") else "") + ")"
    )
    labels = {
        "entry_master_vs_reference": "entry master vs reference",
        "exit_master_vs_intended": "exit master vs bracket",
        "entry_follower_vs_master": "entry follower vs master",
        "entry_follower_vs_reference": "entry follower vs ref",
        "exit_follower_vs_master": "exit follower vs master",
    }
    for metric, label in labels.items():
        lines.append(f"    {label:<26} {_fmt_drift(overall['fill_drift'][metric])}")
    for sid, s in sorted(report["strategies"].items()):
        if not s["coverage"]["live_trades"]:
            continue
        lines.append(
            f"    sid={sid} entry {_fmt_drift(s['fill_drift']['entry_master_vs_reference'])}"
            f" | exit {_fmt_drift(s['fill_drift']['exit_master_vs_intended'])}"
        )
    fc = overall["follower_coverage"]
    lines.append(
        f"  FOLLOWER ATTRIBUTION: legs={fc['legs']} resolved={fc['resolved']} "
        f"ambiguous={fc['ambiguous']} unresolved={fc['unresolved']} "
        f"unresolved_follower_attribution={fc[UNRESOLVED_FOLLOWER_ATTRIBUTION]} "
        "(only durably linked legs enter drift)"
    )
    lines.append("  LATENCY")
    for seg in LATENCY_SEGMENTS:
        lines.append(f"    {seg:<26} {_fmt_latency(overall['latency'][seg])}")
    return lines
