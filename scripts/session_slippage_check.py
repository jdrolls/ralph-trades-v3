#!/usr/bin/env python3
"""session_slippage_check.py — gate-3 instrument for the OVERLAP pilot.

EPIC #595 · P0.5 (#597). Before a live seat may trade a non-RTH session window,
adversarial-review gate #3 requires that realized CROSS-BROKER entry slippage in
that window is *measured and passing* — the backtest slippage model
(eta * ATR/price, no time-of-day term) under-charges thin pre-RTH hours, so the
gate cannot be assumed.

This tool measures realized cross-broker entry slippage for ONE live seat,
restricted to a session time-of-day window (default OVERLAP pre-RTH portion
08:00-09:30 ET), and applies the two copy-trade slippage floors from
docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md:

  Floor 1 (SL width vs median): winner sl_ticks >= 2 * median_slip_ticks
  Floor 2 (P95 single-trade risk vs DLL):
      p95_slip_ticks * tick_value * contract_size <= 0.5 * daily_loss_limit

Verdict (fail-CLOSED for deployment — the gate only clears on an explicit PASS):
  PASS              enough paired fills AND both floors hold        -> gate-3 may clear
  FAIL              a floor is violated                              -> seat stays sim-only
  INSUFFICIENT_DATA fewer than --min-pairs paired fills in window    -> cannot clear (no data)
  ERROR             resolve/query failure                            -> cannot clear (fail-closed)

Exit code: 0 only on PASS; 1 on FAIL / INSUFFICIENT_DATA / ERROR (so a CI/gate
wrapper treats anything but a clean PASS as "do not deploy").

READ-ONLY: issues SELECTs only, never writes. Intended to run on dora (where the
DB lives). It is a MEASUREMENT instrument — it changes no live seat. Identifying
*which* seat prefers OVERLAP is a separate concern (winners.best_session, #598).

LIMITATIONS (cross-vendor review, Forge — read before relying on a PASS):
  * No round-trip linkage. Precise entry-vs-exit separation would pair fills by
    nt_executions.matched_position_id, but VERIFIED on prod: the ENTRY fills this
    gate compares (sim 'matched_order', follower 'mirror') carry matched_position_id
    = 0 — only the sim EXIT class 'matched_position' has it. So entry-fill round-trip
    linkage is INFEASIBLE here; time+side proximity is the only available method.
  * Residual imprecision is CONSERVATIVE (fail-safe). The follower side ('mirror')
    is not entry/exit-split, so a coincident follower exit can fall in a sim entry's
    ±gap window, and dense-window assignment is approximate. BUT pairing keeps the
    MOST ADVERSE candidate, so a good-priced coincident exit is never selected to
    LOWER the measured slip — pollution/mis-assignment can only push the verdict
    toward FALSE FAIL (over-conservative, safe), never a FALSE PASS. The dangerous
    cross-instrument false-PASS path is closed by the per-root filter.
  * Therefore this is a CONSERVATIVE DIRECTIONAL pre-screen. A clean PASS is a strong
    signal; before a FUNDED non-RTH deploy, cross-check the worst pairs against
    execution_verify's round-trip data or a manual fill review (runbook gate E).

Usage:
  python scripts/session_slippage_check.py --strategy-id 243 \
      --session-start 08:00 --session-end 09:30 --days 30
  python scripts/session_slippage_check.py --strategy-id 243 --json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Engine on sys.path for the lazy `from src.database...` import inside DB helpers.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

ET = ZoneInfo("America/New_York")

# Tick size per instrument root — mirrors docs/prop-farming/12 (used only as a
# fallback when the instruments row lacks tick_size).
_TICK_SIZE_FALLBACK = {
    "SI": 0.005, "SIL": 0.005, "NG": 0.001, "MNG": 0.005,
    "HG": 0.0005, "MHG": 0.0005, "GC": 0.10, "MGC": 0.10,
    "CL": 0.01, "MCL": 0.01,
}
_DEFAULT_TICK_SIZE = 0.25

# A follower account is a real prop-firm copy target: NOT a CrossTrade sim master
# (SimCT-*) and NOT a forward-test bench sim (SimRalph-*). Mirrors docs/12 SQL.
_SIM_MASTER_PREFIX = "SimCT-"
_BENCH_PREFIX = "SimRalph-"


# --------------------------------------------------------------------------- #
# Pure helpers — stdlib-only, no DB. Unit-tested on Mac py3.9.
# --------------------------------------------------------------------------- #

def parse_hhmm(s: str) -> time:
    """Parse 'HH:MM' (24h) into a datetime.time. Raises ValueError on bad input."""
    parts = s.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"expected HH:MM, got {s!r}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"out-of-range time {s!r}")
    return time(h, m)


def _round_half_away(x: float) -> float:
    """Round half AWAY from zero — matches Postgres ROUND (docs/12 uses it) and is
    the conservative direction for a slippage gate (a +0.5-tick adverse fill rounds
    to 1, not 0). Python's built-in round() is banker's (half-to-even) and would
    under-report half-tick slippage toward leniency."""
    return math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)


def slip_ticks(side: str, sim_price: float, follower_price: float, tick_size: float) -> Optional[float]:
    """Cross-broker entry slippage in ticks, POSITIVE = follower filled WORSE.

    Long:  follower paid more  -> (follower - sim) / tick
    Short: follower sold lower  -> (sim - follower) / tick
    Mirrors docs/prop-farming/12. Returns None for an unknown side or a
    non-positive tick (so a bad row drops out rather than corrupting the metric).
    Rounds half-away-from-zero to match Postgres ROUND and stay conservative.
    """
    if tick_size is None or tick_size <= 0:
        return None
    s = (side or "").strip().lower()
    if s == "long":
        raw = (follower_price - sim_price) / tick_size
    elif s == "short":
        raw = (sim_price - follower_price) / tick_size
    else:
        return None
    return _round_half_away(raw)


def et_time_in_window(dt_utc: datetime, start_t: time, end_t: time) -> bool:
    """Is the entry's ET time-of-day inside [start, end)? Handles start>end wrap.

    `dt_utc` is a tz-aware (or naive-treated-as-UTC) timestamp; it is converted to
    America/New_York (the live executor's session timezone) before comparison.
    """
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    et = dt_utc.astimezone(ET).time()
    if start_t <= end_t:
        return start_t <= et < end_t
    # Overnight wrap (e.g. ASIA 19:00->04:00): in-window if after start OR before end.
    return et >= start_t or et < end_t


def percentile_cont(values: list[float], q: float) -> Optional[float]:
    """Continuous percentile with linear interpolation — matches Postgres
    percentile_cont (the function docs/12's floor query uses). q in [0,1]."""
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    pos = q * (len(xs) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return float(xs[lo] + (xs[hi] - xs[lo]) * frac)


@dataclass
class Entry:
    account: str
    side: str
    price: float
    nt_time: datetime  # tz-aware UTC
    root: str

    @property
    def is_sim_master(self) -> bool:
        return self.account.startswith(_SIM_MASTER_PREFIX)

    @property
    def is_eligible_follower(self) -> bool:
        return not self.account.startswith(_SIM_MASTER_PREFIX) and not self.account.startswith(_BENCH_PREFIX)


def pair_entries(entries: list[Entry], tick_size: float, max_gap_secs: float = 5.0) -> list[tuple[Entry, Entry, float]]:
    """Pair each SIM-master entry to the MOST ADVERSE eligible-follower entry
    (same side, same root, |Δt| < max_gap_secs), consuming each follower once.

    Conservative-by-design for a safety gate: among the candidate follower fills
    inside the copy-trade window we keep the WORST (largest positive slip), not the
    nearest-in-time — a fast good fill must not mask a delayed bad one (Forge #2).
    same-account-pair + same-root + same-side + the tight window keep candidates to
    the genuine copy of that entry; consuming each follower once avoids the
    many-to-many double-count (cf. the FixIssue nearest-match consume-once rule).

    `tick_size` is the seat's AUTHORITATIVE tick (instruments.tick_size), not a
    per-root guess — a wrong tick under-reports slippage toward a false PASS
    (Forge #3). Callers resolve it once for the single-root cohort.

    Returns (sim_entry, follower_entry, slip_ticks) per matched pair.
    """
    sims = [e for e in entries if e.is_sim_master]
    followers = [e for e in entries if e.is_eligible_follower]
    used: set[int] = set()
    pairs: list[tuple[Entry, Entry, float]] = []
    # Deterministic order: earliest sim first.
    for s in sorted(sims, key=lambda e: e.nt_time):
        worst_i: Optional[int] = None
        worst_slip: Optional[float] = None
        for i, f in enumerate(followers):
            if i in used:
                continue
            if f.side != s.side or f.root != s.root or f.account == s.account:
                continue
            if abs((s.nt_time - f.nt_time).total_seconds()) >= max_gap_secs:
                continue
            st = slip_ticks(s.side, float(s.price), float(f.price), tick_size)
            if st is None:
                continue
            if worst_slip is None or st > worst_slip:
                worst_i, worst_slip = i, st
        if worst_i is None:
            continue
        used.add(worst_i)
        pairs.append((s, followers[worst_i], worst_slip))
    return pairs


@dataclass
class FloorResult:
    name: str
    passed: Optional[bool]  # None = could not evaluate (missing input)
    detail: str


@dataclass
class SlippageVerdict:
    verdict: str  # PASS | FAIL | INSUFFICIENT_DATA | ERROR
    n_pairs: int
    median_ticks: Optional[float]
    p95_ticks: Optional[float]
    floors: list[FloorResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def evaluate_floors(
    *,
    n_pairs: int,
    median_ticks: Optional[float],
    p95_ticks: Optional[float],
    sl_ticks_val: Optional[int],
    tick_value: Optional[float],
    contract_size: Optional[float],
    daily_loss_limit: Optional[float],
    min_pairs: int,
) -> SlippageVerdict:
    """Apply the two docs/12 floors and derive a fail-closed verdict."""
    v = SlippageVerdict(verdict="ERROR", n_pairs=n_pairs, median_ticks=median_ticks, p95_ticks=p95_ticks)

    if n_pairs < min_pairs or median_ticks is None or p95_ticks is None:
        v.verdict = "INSUFFICIENT_DATA"
        v.notes.append(
            f"{n_pairs} paired fills < min {min_pairs} in the requested window — "
            f"cannot certify slippage (fail-closed; collect data via sim/test trades first)."
        )
        return v

    # Floor 1: SL width vs median slippage.
    if sl_ticks_val is None:
        v.floors.append(FloorResult("floor1_sl_vs_median", None,
                                    "sl_ticks unknown (winner.parameters missing 'sl_ticks' and no --sl-ticks)"))
    else:
        ok1 = float(sl_ticks_val) >= 2.0 * median_ticks
        v.floors.append(FloorResult(
            "floor1_sl_vs_median", ok1,
            f"sl_ticks={sl_ticks_val} {'>=' if ok1 else '<'} 2 x median({median_ticks})={2*median_ticks}"))

    # Floor 2: P95 single-trade $ risk vs DLL envelope.
    if tick_value is None or contract_size is None or daily_loss_limit is None or daily_loss_limit <= 0:
        v.floors.append(FloorResult("floor2_p95_vs_dll", None,
                                    f"missing/zero inputs (tick_value={tick_value}, "
                                    f"contract_size={contract_size}, dll={daily_loss_limit})"))
    else:
        p95_risk = p95_ticks * tick_value * contract_size
        cap = 0.5 * daily_loss_limit
        ok2 = p95_risk <= cap
        v.floors.append(FloorResult(
            "floor2_p95_vs_dll", ok2,
            f"p95_risk=${p95_risk:.2f} (p95={p95_ticks} x tick_value={tick_value} x "
            f"contract_size={contract_size}) {'<=' if ok2 else '>'} 0.5*DLL=${cap:.2f}"))

    evaluated = [f.passed for f in v.floors if f.passed is not None]
    if not evaluated or any(f.passed is None for f in v.floors):
        # A floor we could not evaluate cannot be waved through to PASS.
        v.verdict = "INSUFFICIENT_DATA"
        v.notes.append("at least one floor could not be evaluated (missing input) — fail-closed, not a PASS.")
    elif all(evaluated):
        v.verdict = "PASS"
    else:
        v.verdict = "FAIL"
        v.notes.append("a slippage floor is violated — seat stays sim-only for this window (docs/12 veto).")
    return v


# --------------------------------------------------------------------------- #
# DB layer — lazy imports so the pure helpers above are importable without
# SQLAlchemy (unit tests run on a depless Mac py3.9).
# --------------------------------------------------------------------------- #

@dataclass
class SeatSpec:
    strategy_id: int
    instrument_id: str
    root: str
    sim_account_name: Optional[str]
    follower_accounts: list[str]
    sl_ticks: Optional[int]
    contract_size: Optional[float]
    daily_loss_limit: Optional[float]
    tick_size: Optional[float]
    tick_value: Optional[float]


def resolve_seat(db, strategy_id: int) -> SeatSpec:
    """Resolve everything the floors need for one live_strategies row. READ-ONLY."""
    from sqlalchemy import text

    row = db.execute(text("""
        SELECT ls.id, ls.sim_account_id, ls.contract_size, ls.daily_loss_limit,
               w.instrument_id, w.parameters,
               sa.name AS sim_name,
               i.tick_size, i.tick_value
          FROM live_strategies ls
          JOIN winners w        ON w.id = ls.winner_id
          LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
          LEFT JOIN instruments i   ON i.id = w.instrument_id
         WHERE ls.id = :sid
    """), {"sid": strategy_id}).fetchone()
    if row is None:
        raise ValueError(f"no live_strategies row id={strategy_id}")

    params = row.parameters or {}
    sl = params.get("sl_ticks")
    instrument_id = row.instrument_id or ""
    root = instrument_id.split(".")[0].split(" ")[0]  # e.g. "MNQ.v.0" -> "MNQ"

    followers = [r[0] for r in db.execute(text("""
        SELECT pfa.account_name
          FROM prop_farm_accounts pfa
         WHERE pfa.sim_account_id = :sid
           AND pfa.account_name IS NOT NULL
           AND pfa.status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
    """), {"sid": row.sim_account_id}).fetchall()]

    return SeatSpec(
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        root=root,
        sim_account_name=row.sim_name,
        follower_accounts=followers,
        sl_ticks=int(sl) if sl is not None else None,
        contract_size=float(row.contract_size) if row.contract_size is not None else None,
        daily_loss_limit=float(row.daily_loss_limit) if row.daily_loss_limit is not None else None,
        tick_size=float(row.tick_size) if row.tick_size is not None else None,
        tick_value=float(row.tick_value) if row.tick_value is not None else None,
    )


def fetch_window_entries(db, seat: SeatSpec, days: int, start_t: time, end_t: time) -> list[Entry]:
    """Fetch nt_executions ENTRY fills for the seat's accounts over the last
    `days`, keep only those whose ET time-of-day is inside the session window,
    and return them as Entry rows for pairing. READ-ONLY."""
    from sqlalchemy import text

    accounts = list(filter(None, [seat.sim_account_name, *seat.follower_accounts]))
    if not accounts:
        return []
    rows = db.execute(text("""
        SELECT account, side, price, nt_time, instrument
          FROM nt_executions
         -- ENTRY fills only: sim-master entries are 'matched_order', followers are
         -- 'mirror'; the sim EXIT class 'matched_position' (#280) is EXCLUDED so an
         -- entry is never paired to an exit (verified vs prod nt_executions). The
         -- gate measures ENTRY slippage specifically.
         WHERE classification IN ('matched_order','mirror')
         -- the seat's ROOT only: without this, a multi-instrument account's clean
         -- (e.g. MNQ) pairs would pool into one median/p95 and be floor-checked with
         -- THIS seat's tick_value/DLL -> false PASS for a seat with no in-window data
         -- (Forge #1). Handles both 'MNQ 09-26' and 'MNQ.v.0' instrument forms.
           AND split_part(split_part(instrument, ' ', 1), '.', 1) = :root
           AND nt_time >= NOW() - make_interval(days => :days)
           AND account = ANY(:accounts)
    """), {"days": days, "accounts": accounts, "root": seat.root}).fetchall()

    out: list[Entry] = []
    for r in rows:
        nt = r.nt_time
        if nt is None or r.price is None:
            continue
        if not et_time_in_window(nt, start_t, end_t):
            continue
        root = (r.instrument or "").split(" ")[0].split(".")[0]
        out.append(Entry(account=r.account, side=r.side, price=float(r.price), nt_time=nt, root=root))
    return out


def run_check(strategy_id: int, start_t: time, end_t: time, days: int,
              min_pairs: int, sl_ticks_override: Optional[int],
              root_override: Optional[str] = None) -> tuple[SlippageVerdict, SeatSpec]:
    """Wire DB resolve + fetch + pure floors. Raises on DB/resolve failure (caller
    maps to an ERROR verdict so the gate fails closed)."""
    from src.database.connection import get_db  # lazy

    with get_db() as db:
        seat = resolve_seat(db, strategy_id)
        # A full->micro mapped seat trades a different root than the winner's
        # canonical instrument_id; without this the root filter would strand it on
        # a permanent fail-closed INSUFFICIENT_DATA (Forge MED).
        if root_override:
            seat.root = root_override.strip().upper()
        entries = fetch_window_entries(db, seat, days, start_t, end_t)

    # Resolve the seat's authoritative tick once for the single-root cohort; the
    # per-root fallback is a last resort only when instruments.tick_size is absent.
    tick = seat.tick_size if (seat.tick_size and seat.tick_size > 0) else _TICK_SIZE_FALLBACK.get(seat.root, _DEFAULT_TICK_SIZE)
    pairs = pair_entries(entries, tick_size=tick)
    slips = [p[2] for p in pairs]
    median = percentile_cont(slips, 0.5)
    p95 = percentile_cont(slips, 0.95)
    sl = sl_ticks_override if sl_ticks_override is not None else seat.sl_ticks
    verdict = evaluate_floors(
        n_pairs=len(pairs), median_ticks=median, p95_ticks=p95,
        sl_ticks_val=sl, tick_value=seat.tick_value, contract_size=seat.contract_size,
        daily_loss_limit=seat.daily_loss_limit, min_pairs=min_pairs,
    )
    return verdict, seat


def main() -> int:
    ap = argparse.ArgumentParser(description="Per-seat session cross-broker slippage gate-3 check (#597).")
    ap.add_argument("--strategy-id", type=int, required=True, help="live_strategies.id")
    ap.add_argument("--session-start", default="08:00", help="ET window start HH:MM (default 08:00 — OVERLAP pre-RTH)")
    ap.add_argument("--session-end", default="09:30", help="ET window end HH:MM (default 09:30 — RTH open)")
    ap.add_argument("--days", type=int, default=30, help="calendar-day lookback window (default 30)")
    ap.add_argument("--min-pairs", type=int, default=20, help="min paired fills to certify (default 20)")
    ap.add_argument("--sl-ticks", type=int, default=None, help="override winner sl_ticks for Floor 1")
    ap.add_argument("--root", default=None,
                    help="override the traded root (e.g. MNQ) for a full->micro mapped seat")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a human report")
    args = ap.parse_args()

    try:
        start_t = parse_hhmm(args.session_start)
        end_t = parse_hhmm(args.session_end)
    except ValueError as e:
        print(f"ERROR: bad session window: {e}", file=sys.stderr)
        return 1

    try:
        verdict, seat = run_check(args.strategy_id, start_t, end_t, args.days, args.min_pairs,
                                  args.sl_ticks, root_override=args.root)
    except Exception as e:  # fail-CLOSED: any resolve/query failure cannot clear the gate.
        err = SlippageVerdict(verdict="ERROR", n_pairs=0, median_ticks=None, p95_ticks=None,
                              notes=[f"resolve/query failure (fail-closed): {e!r}"])
        if args.json:
            print(json.dumps(asdict(err)))
        else:
            print(f"ERROR (fail-closed): {e!r}", file=sys.stderr)
        return 1

    if args.json:
        out = asdict(verdict)
        out["strategy_id"] = seat.strategy_id
        out["instrument_id"] = seat.instrument_id
        out["window_et"] = f"{args.session_start}-{args.session_end}"
        print(json.dumps(out, default=str))
    else:
        print(f"== session slippage gate-3 — strategy {seat.strategy_id} ({seat.instrument_id}) ==")
        print(f"   window:  {args.session_start}-{args.session_end} ET, last {args.days}d")
        print(f"   sim:     {seat.sim_account_name}   followers: {seat.follower_accounts or '(none)'}")
        print(f"   pairs:   n={verdict.n_pairs}  median={verdict.median_ticks}  p95={verdict.p95_ticks} ticks")
        for f in verdict.floors:
            mark = "PASS" if f.passed else ("n/a " if f.passed is None else "FAIL")
            print(f"   [{mark}] {f.name}: {f.detail}")
        for n in verdict.notes:
            print(f"   note: {n}")
        print(f"   VERDICT: {verdict.verdict}")

    return 0 if verdict.verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
