#!/usr/bin/env python3
"""session_slippage_record.py — EPIC #595 P2 · Gate C (#635).

The RECORD PRODUCER the #599 foundation reads. It measures per-seat, per-session,
**survivorship-aware**, **ET-hour-stratified** cross-broker slippage for a candidate
non-RTH window and writes a `session_slippage_records` row that:

  * engine/src/core/session_deploy_gate.py  consults via the SlippageRecord Protocol
  * scripts/refresh_bench.ts                 reads to release a held_rth_only candidate
  * scripts/live-trading-check.sh  Gate 13   reads to allow a verified non-RTH live seat

Until a PASS row lands here, all three fail-closed (every non-RTH seat blocked).

WHY survivorship matters (the 2026-05-07 silver killer): the #597 both-filled-within-5s
pairing only sees signals that BOTH the sim master and the follower filled cleanly. The
worst thin-hour outcomes are invisible to it — a signal the follower never filled, or one
that filled then instantly stopped on a terrible fill. Counting ONLY survivors biases the
verdict toward a false PASS. This producer folds the survivors' adverse cousins back in.

PREMISE CORRECTION (verified against the live schema, 2026-06-15): the issue says "join
`signal_emit` -> `nt_executions`", but **there is no `signal_emit` table** — `signal_emit:`
is a journalctl log marker (post_market_audit.py parses it), not durable queryable data.
The durable, queryable survivorship sources are:
  * UNFILLED signals       -> nt_rejection_events  (a follower rejection = a signal that
                              never reached a real fill — the worst thin-hour case).
  * FILL-THEN-INSTANT-STOP -> live_positions where (closed_at - opened_at) is tiny AND the
                              position closed at a loss (a bad fill the bracket stopped out
                              almost immediately).

Survivorship rate = (n_unfilled + n_instant_stop) / n_total. A high rate fails the gate even
when the surviving clean pairs look good — thin-hour execution is unreliable there.

Floors are applied PER ET HOUR (docs/prop-farming/12; the silver-calibrated ~35t floors do
NOT apply to thin hours). Any populated hour that violates a floor OR exceeds the survivorship
cap fails the whole window. Verdict carries sample size + confidence; n<30 or missing inputs
= fail-closed (no record persisted -> consumers stay blocked).

READ-mostly: SELECTs to measure, one UPSERT to persist (skip with --dry-run). Intended to run
on dora. It is a MEASUREMENT instrument — it changes no live seat and ENABLES no deployment;
it only records whether a window's slippage is safe to deploy. The actual cutover is gated
elsewhere (#600). Exit code 0 ONLY on a clean PASS (or a --dry-run); a measured FAIL still
persists its record but exits 1, as do INSUFFICIENT_DATA/ERROR, so a CI wrapper gating on
exit status treats anything but a PASS as "did not certify". (Consumers read the DB
`passing` column, never the exit code — `passing` is CHECK-tied to `verdict='PASS'`.)

Usage:
  python scripts/session_slippage_record.py --strategy-id 243 --session-name OVERLAP \\
      --session-start 08:00 --session-end 09:30 --days 30
  python scripts/session_slippage_record.py --strategy-id 243 --session-name OVERLAP --dry-run --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Siblings on path: reuse the proven #597 pure helpers + DB resolvers (DRY — do NOT
# reimplement slip_ticks / pairing / floors / seat resolution).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))

from session_slippage_check import (  # noqa: E402
    Entry,
    SeatSpec,
    _DEFAULT_TICK_SIZE,
    _TICK_SIZE_FALLBACK,
    evaluate_floors,
    fetch_window_entries,
    pair_entries,
    parse_hhmm,
    percentile_cont,
    resolve_seat,
)

ET = ZoneInfo("America/New_York")

DEFAULT_MIN_TOTAL = 30          # issue: >=30 in-window samples or fail-closed
DEFAULT_MAX_SURVIVORSHIP = 0.20  # >20% unfilled/instant-stop in a window or hour -> FAIL
DEFAULT_MIN_HOUR_PAIRS = 5       # clean pairs needed to floor-check an ET hour
DEFAULT_INSTANT_STOP_SECS = 30.0  # opened+closed within this AND at a loss = instant stop


# --------------------------------------------------------------------------- #
# Pure core — stdlib-only, no DB. Unit-tested depless.
# --------------------------------------------------------------------------- #

def et_hour(dt_utc: datetime) -> int:
    """ET hour-of-day (0-23) for a tz-aware (or naive-as-UTC) timestamp."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(ET).hour


def survivorship_rate(n_pairs: int, n_unfilled: int, n_instant_stop: int) -> Optional[float]:
    """Adverse fraction over a DISJOINT signal universe.

    A fill-then-instant-stop trade ALSO produced an entry fill, so it is ALREADY inside
    `n_pairs` (`nt_executions` entry fills) — counting it AGAIN additively in the
    denominator understates the rate and can certify an unsafe window (CRITICAL, Forge).
    Treat instant-stops as a SUBSET of the filled pairs: clean survivors =
    max(0, n_pairs - n_instant_stop); the universe = clean + unfilled + instant_stop, and
    each adverse class is counted ONCE. Conservative: if some instant-stops never paired,
    clean is under-counted -> rate OVER-stated (fail-closed), never under-stated.
    """
    n_clean = max(0, n_pairs - n_instant_stop)
    total = n_clean + n_unfilled + n_instant_stop
    if total <= 0:
        return None
    return (n_unfilled + n_instant_stop) / total


@dataclass
class HourResult:
    hour: int
    n_pairs: int
    n_unfilled: int
    n_instant_stop: int
    survivorship: Optional[float]
    median_ticks: Optional[float]
    p95_ticks: Optional[float]
    floor_ok: bool        # floors PASS on the observed clean fills (or hour had no fills)
    survivorship_ok: bool  # survivorship within cap (or no adverse signals)
    passed: bool
    detail: str


@dataclass
class SessionSlippageRecord:
    """The persisted Gate-C record. `passing` is the contract the foundation reads."""
    verdict: str  # PASS | FAIL | INSUFFICIENT_DATA | ERROR
    passing: bool
    n_pairs: int
    n_unfilled: int
    n_instant_stop: int
    n_total: int
    median_ticks: Optional[float]
    p95_ticks: Optional[float]
    survivorship_rate: Optional[float]
    confidence: str  # low | medium | high  (low only on non-persisted verdicts)
    per_hour: list[HourResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _confidence(n_total: int, min_total: int) -> str:
    if n_total < min_total:
        return "low"
    return "high" if n_total >= 100 else "medium"


def evaluate_session_record(
    *,
    slips_by_hour: dict[int, list[float]],
    unfilled_by_hour: dict[int, int],
    instant_stop_by_hour: dict[int, int],
    sl_ticks_val: Optional[int],
    tick_value: Optional[float],
    contract_size: Optional[float],
    daily_loss_limit: Optional[float],
    min_total: int = DEFAULT_MIN_TOTAL,
    max_survivorship: float = DEFAULT_MAX_SURVIVORSHIP,
    min_hour_pairs: int = DEFAULT_MIN_HOUR_PAIRS,
) -> SessionSlippageRecord:
    """Fail-closed, survivorship-aware, per-ET-hour verdict.

    PASS requires ALL of: n_total >= min_total (over a DISJOINT signal universe — a
    fill-then-instant-stop is counted once as adverse, not also as a clean survivor),
    overall survivorship <= cap, the pooled clean-pair floors PASS, AND every populated ET
    hour passes (its floors hold on the fills observed there AND its survivorship is within
    cap). Any shortfall fails closed.
    """
    hours = sorted(set(slips_by_hour) | set(unfilled_by_hour) | set(instant_stop_by_hour))
    n_pairs = sum(len(v) for v in slips_by_hour.values())
    n_unfilled = sum(unfilled_by_hour.values())
    n_instant = sum(instant_stop_by_hour.values())
    # DISJOINT universe (CRITICAL fix): instant-stops are a subset of n_pairs (each has
    # an entry fill), so clean survivors exclude them and n_total counts each signal once.
    n_clean = max(0, n_pairs - n_instant)
    n_total = n_clean + n_unfilled + n_instant
    overall_surv = survivorship_rate(n_pairs, n_unfilled, n_instant)
    all_slips = [s for v in slips_by_hour.values() for s in v]
    overall_median = percentile_cont(all_slips, 0.5)
    overall_p95 = percentile_cont(all_slips, 0.95)
    confidence = _confidence(n_total, min_total)

    rec = SessionSlippageRecord(
        verdict="INSUFFICIENT_DATA", passing=False,
        n_pairs=n_pairs, n_unfilled=n_unfilled, n_instant_stop=n_instant, n_total=n_total,
        median_ticks=overall_median, p95_ticks=overall_p95,
        survivorship_rate=overall_surv, confidence=confidence,
    )

    # --- Per-ET-hour breakdown (computed regardless, for the persisted record) ---
    for h in hours:
        slips = slips_by_hour.get(h, [])
        u = unfilled_by_hour.get(h, 0)
        s = instant_stop_by_hour.get(h, 0)
        hsurv = survivorship_rate(len(slips), u, s)
        hmed = percentile_cont(slips, 0.5)
        hp95 = percentile_cont(slips, 0.95)
        # Floor-check EVERY hour that has >=1 clean fill — its median/p95 ARE measured, so
        # a thin hour with 1-4 TERRIBLE fills must not skip the floor and PASS (HIGH, Forge:
        # a safety gate fails-closed on "I can't tell", not passes). min_pairs=1 here: the
        # sample-size adequacy lives in the overall n_total>=min_total gate + the per-hour
        # survivorship leg, NOT in waiving the floor on the fills we DID observe.
        if len(slips) >= 1:
            hfloor = evaluate_floors(
                n_pairs=len(slips), median_ticks=hmed, p95_ticks=hp95,
                sl_ticks_val=sl_ticks_val, tick_value=tick_value,
                contract_size=contract_size, daily_loss_limit=daily_loss_limit,
                min_pairs=1,
            )
            floor_ok = hfloor.verdict == "PASS"
            floor_detail = hfloor.verdict
        else:
            floor_ok = True  # no clean fills at all; the survivorship leg governs this hour
            floor_detail = "no_clean_fills"
        # An hour with adverse signals must stay within the survivorship cap; an hour
        # with none (rate 0 or None) is fine.
        surv_ok = hsurv is None or hsurv <= max_survivorship
        passed = floor_ok and surv_ok
        rec.per_hour.append(HourResult(
            hour=h, n_pairs=len(slips), n_unfilled=u, n_instant_stop=s,
            survivorship=hsurv, median_ticks=hmed, p95_ticks=hp95,
            floor_ok=floor_ok, survivorship_ok=surv_ok, passed=passed,
            detail=f"floor={floor_detail} surv={None if hsurv is None else round(hsurv, 3)}",
        ))

    # --- Top-level fail-closed gates ---
    if n_total < min_total:
        rec.notes.append(
            f"n_total={n_total} < min {min_total} in-window samples — cannot certify "
            f"(fail-closed; sim/bench-deploy the window to accumulate >={min_total} first)."
        )
        return rec  # INSUFFICIENT_DATA, not persisted

    # Need floor inputs and SOME clean fills to measure slippage at all.
    floor_inputs_present = (
        sl_ticks_val is not None and tick_value is not None
        and contract_size is not None and daily_loss_limit is not None and daily_loss_limit > 0
    )
    if not floor_inputs_present:
        rec.notes.append("missing floor inputs (sl_ticks / tick_value / contract_size / DLL) — fail-closed.")
        return rec  # INSUFFICIENT_DATA
    if n_clean < min_hour_pairs:
        rec.notes.append(
            f"only {n_clean} clean (non-instant-stop) survivors (< {min_hour_pairs}) despite "
            f"n_total={n_total} — too few survivors to measure slippage; high survivorship. Fail-closed."
        )
        # This is a genuine FAIL (enough total signals, but almost none filled cleanly).
        rec.verdict = "FAIL"
        rec.passing = False
        return rec

    overall_floor = evaluate_floors(
        n_pairs=n_pairs, median_ticks=overall_median, p95_ticks=overall_p95,
        sl_ticks_val=sl_ticks_val, tick_value=tick_value,
        contract_size=contract_size, daily_loss_limit=daily_loss_limit,
        min_pairs=min_hour_pairs,
    )
    failing_hours = [hr.hour for hr in rec.per_hour if not hr.passed]
    surv_breach = overall_surv is not None and overall_surv > max_survivorship

    if overall_floor.verdict == "PASS" and not failing_hours and not surv_breach:
        rec.verdict = "PASS"
        rec.passing = True
        rec.notes.append(
            f"PASS: n_total={n_total}, survivorship={round(overall_surv or 0.0, 3)} <= {max_survivorship}, "
            f"all {len(rec.per_hour)} populated ET hour(s) within floors+survivorship."
        )
    else:
        rec.verdict = "FAIL"
        rec.passing = False
        if surv_breach:
            rec.notes.append(
                f"survivorship={round(overall_surv or 0.0, 3)} > cap {max_survivorship} "
                f"({n_unfilled} unfilled + {n_instant} instant-stop of {n_total})."
            )
        if overall_floor.verdict != "PASS":
            rec.notes.append(f"pooled floors {overall_floor.verdict}: " +
                             "; ".join(f.detail for f in overall_floor.floors))
        if failing_hours:
            rec.notes.append(f"ET hour(s) failed floors/survivorship: {failing_hours}.")
    return rec


# --------------------------------------------------------------------------- #
# DB layer — lazy imports so the pure core above is importable depless.
# --------------------------------------------------------------------------- #

def fetch_unfilled_by_hour(db, seat: SeatSpec, days: int, start_t: time, end_t: time) -> dict[int, int]:
    """Count follower-rejection events (unfilled signals) for the seat in-window, per ET
    hour. nt_rejection_events.strategy_id keys the seat; detected_at is the timestamp."""
    from sqlalchemy import text
    from session_slippage_check import et_time_in_window

    rows = db.execute(text("""
        SELECT detected_at, instrument
          FROM nt_rejection_events
         WHERE strategy_id = :sid
           -- 'entry_rejection' is the UNFILLED-signal class (the follower could not fill
           -- the entry order). Other event_types (position_mismatch, follower_divergence,
           -- *_fill_*_divergence, auto_flatten_attempt) are divergences/flattens of
           -- trades that DID fill — counting them would over-state survivorship (code-reviewer).
           AND event_type = 'entry_rejection'
           AND detected_at >= NOW() - make_interval(days => :days)
           AND split_part(split_part(instrument, ' ', 1), '.', 1) = :root
    """), {"sid": seat.strategy_id, "days": days, "root": seat.root}).fetchall()
    out: dict[int, int] = {}
    for r in rows:
        dt = r.detected_at
        if dt is None or not et_time_in_window(dt, start_t, end_t):
            continue
        out[et_hour(dt)] = out.get(et_hour(dt), 0) + 1
    return out


def fetch_instant_stops_by_hour(
    db, seat: SeatSpec, days: int, start_t: time, end_t: time, instant_secs: float,
) -> dict[int, int]:
    """Count fill-then-instant-stop live_positions for the seat in-window, per ET hour:
    opened then closed within `instant_secs` AND at a loss (realized_pnl < 0)."""
    from sqlalchemy import text
    from session_slippage_check import et_time_in_window

    rows = db.execute(text("""
        SELECT opened_at, closed_at, realized_pnl
          FROM live_positions
         WHERE live_strategy_id = :sid
           AND opened_at IS NOT NULL AND closed_at IS NOT NULL
           AND opened_at >= NOW() - make_interval(days => :days)
           AND closed_at >= opened_at  -- guard: a negative duration is not an instant-stop
           AND EXTRACT(EPOCH FROM (closed_at - opened_at)) <= :secs
           AND realized_pnl < 0
    """), {"sid": seat.strategy_id, "days": days, "secs": instant_secs}).fetchall()
    out: dict[int, int] = {}
    for r in rows:
        dt = r.opened_at
        if dt is None or not et_time_in_window(dt, start_t, end_t):
            continue
        out[et_hour(dt)] = out.get(et_hour(dt), 0) + 1
    return out


def slips_by_hour_from_pairs(pairs: list[tuple[Entry, Entry, float]]) -> dict[int, list[float]]:
    """Group clean-pair slip ticks by the sim entry's ET hour."""
    out: dict[int, list[float]] = {}
    for sim_entry, _follower, slip in pairs:
        h = et_hour(sim_entry.nt_time)
        out.setdefault(h, []).append(slip)
    return out


def measure(
    strategy_id: int, session_name: str, start_t: time, end_t: time, days: int,
    *, min_total: int, max_survivorship: float, min_hour_pairs: int,
    instant_secs: float, sl_ticks_override: Optional[int], root_override: Optional[str],
) -> tuple[SessionSlippageRecord, SeatSpec]:
    """Resolve seat + fetch all three sample classes + evaluate. Raises on DB failure
    (caller maps to ERROR -> fail-closed, no record)."""
    from sqlalchemy import text
    from src.database.connection import get_db  # lazy

    with get_db() as db:
        seat = resolve_seat(db, strategy_id)
        if root_override:
            seat.root = root_override.strip().upper()
        # Denormalize the winner UUID onto the seat so refresh_bench can match a
        # promotion candidate by (winner_id, session_name). SeatSpec has no winner_id
        # field; resolve it here rather than widening the #597 resolver.
        wid_row = db.execute(
            text("SELECT winner_id FROM live_strategies WHERE id = :sid"),
            {"sid": strategy_id},
        ).fetchone()
        seat.winner_id = str(wid_row.winner_id) if wid_row and wid_row.winner_id else None
        entries = fetch_window_entries(db, seat, days, start_t, end_t)
        unfilled = fetch_unfilled_by_hour(db, seat, days, start_t, end_t)
        instant_stops = fetch_instant_stops_by_hour(db, seat, days, start_t, end_t, instant_secs)

    tick = seat.tick_size if (seat.tick_size and seat.tick_size > 0) \
        else _TICK_SIZE_FALLBACK.get(seat.root, _DEFAULT_TICK_SIZE)
    pairs = pair_entries(entries, tick_size=tick)
    slips_by_hour = slips_by_hour_from_pairs(pairs)
    sl = sl_ticks_override if sl_ticks_override is not None else seat.sl_ticks
    rec = evaluate_session_record(
        slips_by_hour=slips_by_hour, unfilled_by_hour=unfilled, instant_stop_by_hour=instant_stops,
        sl_ticks_val=sl, tick_value=seat.tick_value, contract_size=seat.contract_size,
        daily_loss_limit=seat.daily_loss_limit, min_total=min_total,
        max_survivorship=max_survivorship, min_hour_pairs=min_hour_pairs,
    )
    return rec, seat


def persist_record(seat: SeatSpec, session_name: str, start_t: time, end_t: time,
                   days: int, rec: SessionSlippageRecord) -> None:
    """UPSERT the terminal verdict (PASS/FAIL only). INSUFFICIENT/ERROR persist nothing
    so 'no record -> blocked' holds. Latest measurement for a (seat, window) wins."""
    from sqlalchemy import text
    from src.database.connection import get_db

    if rec.verdict not in ("PASS", "FAIL"):
        return
    per_hour_json = json.dumps([
        {
            "hour": hr.hour, "n_pairs": hr.n_pairs, "n_unfilled": hr.n_unfilled,
            "n_instant_stop": hr.n_instant_stop, "survivorship": hr.survivorship,
            "median_ticks": hr.median_ticks, "p95_ticks": hr.p95_ticks,
            "passed": hr.passed, "detail": hr.detail,
        }
        for hr in rec.per_hour
    ])
    # confidence is constrained to medium|high in the table; a terminal verdict always
    # has n_total >= min_total so _confidence() never returns "low" here.
    with get_db() as db:
        db.execute(text("""
            INSERT INTO session_slippage_records
                (strategy_id, winner_id, session_name, session_start_et, session_end_et,
                 n_pairs, n_unfilled, n_instant_stop, n_total, median_ticks, p95_ticks,
                 survivorship_rate, verdict, passing, confidence, per_hour, days_lookback, notes)
            VALUES
                (:sid, :wid, :sname, :sstart, :send,
                 :np, :nu, :nis, :nt, :med, :p95,
                 :surv, :verdict, :passing, :conf, CAST(:ph AS jsonb), :days, :notes)
            ON CONFLICT (strategy_id, session_start_et, session_end_et)
            DO UPDATE SET
                winner_id = EXCLUDED.winner_id, session_name = EXCLUDED.session_name,
                n_pairs = EXCLUDED.n_pairs, n_unfilled = EXCLUDED.n_unfilled,
                n_instant_stop = EXCLUDED.n_instant_stop, n_total = EXCLUDED.n_total,
                median_ticks = EXCLUDED.median_ticks, p95_ticks = EXCLUDED.p95_ticks,
                survivorship_rate = EXCLUDED.survivorship_rate, verdict = EXCLUDED.verdict,
                passing = EXCLUDED.passing, confidence = EXCLUDED.confidence,
                per_hour = EXCLUDED.per_hour, days_lookback = EXCLUDED.days_lookback,
                measured_at = now(), notes = EXCLUDED.notes
        """), {
            "sid": seat.strategy_id, "wid": getattr(seat, "winner_id", None),
            "sname": session_name, "sstart": start_t, "send": end_t,
            "np": rec.n_pairs, "nu": rec.n_unfilled, "nis": rec.n_instant_stop, "nt": rec.n_total,
            "med": rec.median_ticks, "p95": rec.p95_ticks, "surv": rec.survivorship_rate,
            "verdict": rec.verdict, "passing": rec.passing, "conf": rec.confidence,
            "ph": per_hour_json, "days": days, "notes": " | ".join(rec.notes)[:2000],
        })
        db.commit()


def main() -> int:
    ap = argparse.ArgumentParser(description="Gate C — survivorship-aware per-session slippage record producer (#635).")
    ap.add_argument("--strategy-id", type=int, required=True, help="live_strategies.id measured (a sim/bench seat)")
    ap.add_argument("--session-name", required=True, help="candidate session label (e.g. OVERLAP, NY_EXT)")
    ap.add_argument("--session-start", required=True, help="ET window start HH:MM")
    ap.add_argument("--session-end", required=True, help="ET window end HH:MM")
    ap.add_argument("--days", type=int, default=30, help="lookback days (default 30)")
    ap.add_argument("--min-total", type=int, default=DEFAULT_MIN_TOTAL, help="min in-window samples (default 30)")
    ap.add_argument("--max-survivorship", type=float, default=DEFAULT_MAX_SURVIVORSHIP,
                    help="max unfilled+instant-stop fraction (default 0.20)")
    ap.add_argument("--min-hour-pairs", type=int, default=DEFAULT_MIN_HOUR_PAIRS,
                    help="clean pairs needed to floor-check an ET hour (default 5)")
    ap.add_argument("--instant-stop-secs", type=float, default=DEFAULT_INSTANT_STOP_SECS,
                    help="open->close seconds for a fill-then-instant-stop (default 30)")
    ap.add_argument("--sl-ticks", type=int, default=None, help="override winner sl_ticks for Floor 1")
    ap.add_argument("--root", default=None, help="override traded root for a full->micro mapped seat")
    ap.add_argument("--dry-run", action="store_true", help="measure + print, write NO record")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    args = ap.parse_args()

    try:
        start_t = parse_hhmm(args.session_start)
        end_t = parse_hhmm(args.session_end)
    except ValueError as e:
        print(f"ERROR: bad session window: {e}", file=sys.stderr)
        return 1

    try:
        rec, seat = measure(
            args.strategy_id, args.session_name, start_t, end_t, args.days,
            min_total=args.min_total, max_survivorship=args.max_survivorship,
            min_hour_pairs=args.min_hour_pairs, instant_secs=args.instant_stop_secs,
            sl_ticks_override=args.sl_ticks, root_override=args.root,
        )
    except Exception as e:  # fail-CLOSED: any failure cannot certify the gate.
        err = {"verdict": "ERROR", "passing": False, "notes": [f"measure failure (fail-closed): {e!r}"]}
        print(json.dumps(err) if args.json else f"ERROR (fail-closed): {e!r}", file=sys.stderr)
        return 1

    wrote = False
    if not args.dry_run:
        try:
            persist_record(seat, args.session_name, start_t, end_t, args.days, rec)
            wrote = rec.verdict in ("PASS", "FAIL")
        except Exception as e:  # a persist failure must NOT look like a clean certify.
            print(f"ERROR persisting record (fail-closed): {e!r}", file=sys.stderr)
            return 1

    if args.json:
        out = asdict(rec)
        out.update({"strategy_id": seat.strategy_id, "instrument_id": seat.instrument_id,
                    "session_name": args.session_name,
                    "window_et": f"{args.session_start}-{args.session_end}",
                    "wrote_record": wrote})
        print(json.dumps(out, default=str))
    else:
        print(f"== Gate C session slippage record — strategy {seat.strategy_id} ({seat.instrument_id}) ==")
        print(f"   session: {args.session_name}  window {args.session_start}-{args.session_end} ET, last {args.days}d")
        print(f"   samples: pairs={rec.n_pairs} unfilled={rec.n_unfilled} instant_stop={rec.n_instant_stop} "
              f"-> n_total={rec.n_total}  survivorship={rec.survivorship_rate}")
        print(f"   slippage: median={rec.median_ticks}  p95={rec.p95_ticks} ticks  confidence={rec.confidence}")
        for hr in rec.per_hour:
            print(f"   ET {hr.hour:02d}:00  pairs={hr.n_pairs} unfilled={hr.n_unfilled} "
                  f"stop={hr.n_instant_stop}  {'PASS' if hr.passed else 'FAIL'}  ({hr.detail})")
        for n in rec.notes:
            print(f"   note: {n}")
        print(f"   VERDICT: {rec.verdict}  passing={rec.passing}  "
              f"{'(record written)' if wrote else '(NO record — blocked)' if not args.dry_run else '(dry-run)'}")

    # Exit 0 ONLY on a clean PASS (or any dry-run, which writes nothing). A measured FAIL
    # writes its record but exits non-zero so a CI/cron wrapper gating on exit status can
    # never read a measured-UNSAFE window as a clean certify (Forge MED / silent-failure).
    return 0 if (args.dry_run or rec.verdict == "PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
