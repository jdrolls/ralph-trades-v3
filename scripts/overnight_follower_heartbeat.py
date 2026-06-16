#!/usr/bin/env python3
"""overnight_follower_heartbeat.py — overnight follower-propagation heartbeat.

EPIC #595 · P3-E (#645), E1 increment. The Ralph -> CrossTrade -> NT-Copier
(Windows) -> follower -> IBKR chain is an unattended overnight SPOF. #327's
follower-divergence detection is EVENT-DRIVEN (executor `_post_bracket_follower_check`
fires only T+5s/T+15s after a sim bracket fills) and compares LIVE CrossTrade
positions in-process — so while a funded position sits open overnight (no fill
events), or the NT Copier freezes / the Windows box reboots, a sim-master vs
funded-follower divergence goes UNDETECTED.

This is the non-RTH extension of #327: a PERIODIC heartbeat that, for every funded
(role='live') seat with active copy-trade followers, proves each sim-master fill
in a recent window was MIRRORED by a same-side follower fill within N minutes —
reading `nt_executions` ground truth (the data path AC#1 names). It pages on:

  STALE_PROPAGATION  a sim-master fill OLDER than --max-lag-minutes has NO
                     same-side follower echo  ->  frozen Copier / Windows reboot /
                     side divergence (the same-side pairing catches a wrong-side
                     mirror too). This is the literal AC#1 "fills agree within N
                     minutes" signal AND the queryable frozen-Copier detection of AC#3.
  MALFORMED_FILL     a sim-master fill with NULL side/qty/time — a real fill whose
                     propagation cannot be verified  ->  fail-CLOSED finding, never
                     silently dropped.
  ERROR              any resolve/query failure  ->  fail-CLOSED (cannot prove
                     agreement = page); exits non-zero.

Why a standalone periodic script (not an in-executor loop): zero money-path /
live-executor change, no restart, independently testable, and a timer is exactly
what covers the no-fill-events overnight gap an event-driven in-executor check
cannot. Mirrors the established P2/P3 pattern (session_slippage_check.py,
execution_verify.py).

READ-ONLY except the canonical `should_fire_sync` page-dedup row (the same
mechanism #327 uses for `follower_divergence`). Changes NO live seat, NEVER
flattens, writes no live_positions / live_strategies.

DORMANT-overnight today (RTH-only seats hold no overnight positions) but ACTIVE
present-day value: a periodic backstop to the event-driven #327 on the live
funded copy-trade seats during RTH, and it activates the moment a funded non-RTH
seat trades (gated by the #595 hard invariant).

Producer->consumer contract (overnight-follower-heartbeat-wrapper.sh greps these):
  * Always prints  `SUMMARY: seats_checked=N findings=M ok=O errors=E`.
  * Per surfaced (non-deduped) finding, one line:
      `🚨 ALARM: follower-propagation <TYPE> strategy_id=<id> sim=<m> follower=<f> ...`
  * Findings exit 0 (the wrapper's ALARM grep pages even on exit 0, mirroring
    execution_verify); a hard ERROR prints an ALARM line AND exits 1 (so the
    wrapper's FAILED path also fires).

Usage:
  python scripts/overnight_follower_heartbeat.py
  python scripts/overnight_follower_heartbeat.py --lookback-minutes 60 --max-lag-minutes 10
  python scripts/overnight_follower_heartbeat.py --strategy-id 243 --dry-run --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Optional

# Engine on sys.path for the lazy `from src...` imports inside the DB helpers.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

# Account taxonomy — mirrors session_slippage_check.py / docs/12.
_SIM_MASTER_PREFIX = "SimCT-"
_BENCH_PREFIX = "SimRalph-"

# Dedup keys.
_ALERT_TYPE = "follower_propagation_heartbeat"


# --------------------------------------------------------------------------- #
# Pure helpers — stdlib-only, no DB. Unit-tested on a depless Mac py3.x.
# --------------------------------------------------------------------------- #

def normalize_side(side: Optional[str]) -> Optional[str]:
    """Normalize a fill side to 'long' | 'short'. nt_executions records side as
    the ORDER direction in Long/Short vocabulary (verified on prod: a master
    `matched_order` Long entry is mirrored by a follower `mirror` Long fill, and
    both legs of a round trip carry the order's own side). Returns None for an
    unknown/empty side so a malformed fill is treated as unverifiable, never
    silently coerced to a matchable value."""
    if side is None:
        return None
    s = side.strip().lower()
    if s in ("long", "buy"):
        return "long"
    if s in ("short", "sell"):
        return "short"
    return None


@dataclass
class Fill:
    """A single nt_executions row, already attributed to master/follower."""
    account: str
    side: Optional[str]      # raw side string (may be None/garbage)
    quantity: Optional[int]
    nt_time: Optional[datetime]  # tz-aware UTC (or None if missing)

    @property
    def norm_side(self) -> Optional[str]:
        return normalize_side(self.side)

    @property
    def is_malformed(self) -> bool:
        """A real fill we cannot verify the propagation of: missing side, qty,
        or timestamp. Fail-CLOSED — surfaced as a finding, never dropped."""
        return self.norm_side is None or self.quantity is None or self.nt_time is None


@dataclass
class FollowerVerdict:
    follower: str
    matched: int = 0                       # master fills with a same-side echo within max_lag
    stale: list[Fill] = field(default_factory=list)       # unmatched master fills older than max_lag
    pending: int = 0                       # unmatched but younger than max_lag (not yet stale — no page)


def _to_aware_utc(dt: datetime) -> datetime:
    """nt_executions.nt_time is `timestamp with time zone` (tz-aware UTC), but a
    naive value is treated as UTC defensively (mirrors session_slippage_check)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def evaluate_follower_propagation(
    master_fills: list[Fill],
    follower_fills: list[Fill],
    follower: str,
    now_utc: datetime,
    max_lag_secs: float,
) -> FollowerVerdict:
    """Pair each well-formed sim-master fill to a same-side follower fill within
    `max_lag_secs` (consume-once), and classify the unmatched master fills.

    Consume-once: each follower fill can satisfy at most one master fill — N
    distinct master fills require N distinct follower echoes (ISC-8). Pairing is
    by (same normalized side, |Δt| <= max_lag); qty is NOT a hard match criterion
    because the Copier may split a master order into follower partials — requiring
    exact qty would false-page on a legitimate partial fill. A master fill with no
    same-side follower echo is the propagation-failure signal.

    A master fill is STALE only when unmatched AND older than max_lag (propagation
    SHOULD have completed). An unmatched master fill younger than max_lag is
    PENDING (still inside the propagation window) — never paged (ISC-5).

    Malformed master fills are handled by the caller (counted as findings); here
    they are skipped from pairing so a NULL side/time can't corrupt the matcher.
    """
    v = FollowerVerdict(follower=follower)

    # Only well-formed follower fills are usable echoes; index by normalized side.
    usable_followers = [
        (i, f) for i, f in enumerate(follower_fills) if not f.is_malformed
    ]
    used: set[int] = set()

    # Deterministic: oldest master fill first.
    wellformed_master = sorted(
        (m for m in master_fills if not m.is_malformed),
        key=lambda m: _to_aware_utc(m.nt_time),
    )

    for m in wellformed_master:
        m_time = _to_aware_utc(m.nt_time)
        m_side = m.norm_side
        match_i: Optional[int] = None
        best_dt: Optional[float] = None
        for idx, f in usable_followers:
            if idx in used:
                continue
            if f.norm_side != m_side:
                continue
            dt = abs((m_time - _to_aware_utc(f.nt_time)).total_seconds())
            if dt > max_lag_secs:
                continue
            if best_dt is None or dt < best_dt:
                best_dt, match_i = dt, idx
        if match_i is not None:
            used.add(match_i)
            v.matched += 1
        else:
            age = (now_utc - m_time).total_seconds()
            if age > max_lag_secs:
                v.stale.append(m)   # propagation should have completed -> page
            else:
                v.pending += 1      # still inside the propagation window
    return v


@dataclass
class SeatVerdict:
    strategy_id: int
    sim_account: str
    followers: list[str]
    per_follower: list[FollowerVerdict] = field(default_factory=list)
    malformed_master: list[Fill] = field(default_factory=list)
    master_fill_count: int = 0

    @property
    def findings(self) -> list[tuple[str, str, str]]:
        """List of (type, follower, detail) findings for this seat."""
        out: list[tuple[str, str, str]] = []
        for fv in self.per_follower:
            for m in fv.stale:
                out.append((
                    "STALE_PROPAGATION", fv.follower,
                    f"master {m.side} qty={m.quantity} at {_to_aware_utc(m.nt_time).isoformat()} "
                    f"had no same-side follower echo within max-lag",
                ))
        # Malformed master fills can't be attributed to a single follower; surface once.
        for m in self.malformed_master:
            out.append((
                "MALFORMED_FILL", ",".join(self.followers) or "(none)",
                f"unverifiable sim-master fill (side={m.side!r} qty={m.quantity!r} "
                f"time={m.nt_time!r}) — cannot prove propagation (fail-closed)",
            ))
        return out


# --------------------------------------------------------------------------- #
# DB layer — lazy imports so the pure helpers above are importable without
# SQLAlchemy (unit tests run depless).
# --------------------------------------------------------------------------- #

@dataclass
class SeatSpec:
    strategy_id: int
    sim_account_name: str
    follower_accounts: list[str]


def load_funded_seats(db, strategy_id: Optional[int]) -> list[SeatSpec]:
    """Funded (role='live', enabled) seats with >=1 ACTIVE copy-trade follower.
    READ-ONLY. Mirrors the executor follower query (active prop_farm_accounts
    statuses; terminal 'blown'/'closed' excluded)."""
    from sqlalchemy import text

    clause = "AND ls.id = :sid" if strategy_id is not None else ""
    rows = db.execute(text(f"""
        SELECT ls.id AS strategy_id, sa.name AS sim_name,
               COALESCE(ARRAY(
                   SELECT DISTINCT pfa.account_name
                     FROM prop_farm_accounts pfa
                    WHERE pfa.sim_account_id = sa.id
                      AND pfa.account_name IS NOT NULL
                      AND pfa.status IN ('eval','eval_passed','pa_pending',
                                         'pa_active','funded','payout_received')
               ), ARRAY[]::text[]) AS followers
          FROM live_strategies ls
          JOIN sim_accounts sa ON sa.id = ls.sim_account_id
         WHERE ls.role = 'live' AND ls.is_enabled = true {clause}
         ORDER BY ls.id
    """), ({"sid": strategy_id} if strategy_id is not None else {})).fetchall()

    seats: list[SeatSpec] = []
    for r in rows:
        followers = [a for a in (r.followers or []) if a]
        if not followers:
            continue  # no real-money follower -> nothing to verify propagation against
        if not r.sim_name:
            continue
        seats.append(SeatSpec(strategy_id=r.strategy_id,
                              sim_account_name=r.sim_name,
                              follower_accounts=followers))
    return seats


def fetch_seat_fills(db, seat: SeatSpec, lookback_minutes: int) -> tuple[list[Fill], dict[str, list[Fill]]]:
    """Fetch every fill on the seat's sim-master + follower accounts in the
    lookback window. Selection is by ACCOUNT membership, NOT classification — any
    fill on the master account is a master action that must be mirrored, so an
    odd unclassified master fill is still checked (fail-closed). READ-ONLY.

    Returns (master_fills, {follower_account: [fills]})."""
    from sqlalchemy import text

    accounts = [seat.sim_account_name, *seat.follower_accounts]
    rows = db.execute(text("""
        SELECT account, side, quantity, nt_time
          FROM nt_executions
         WHERE account = ANY(:accounts)
           AND nt_time >= NOW() - make_interval(mins => :mins)
    """), {"accounts": accounts, "mins": lookback_minutes}).fetchall()

    master: list[Fill] = []
    by_follower: dict[str, list[Fill]] = {a: [] for a in seat.follower_accounts}
    for r in rows:
        f = Fill(account=r.account, side=r.side,
                 quantity=int(r.quantity) if r.quantity is not None else None,
                 nt_time=r.nt_time)
        if r.account == seat.sim_account_name:
            master.append(f)
        elif r.account in by_follower:
            by_follower[r.account].append(f)
    return master, by_follower


def check_seat(db, seat: SeatSpec, now_utc: datetime, lookback_minutes: int,
               max_lag_secs: float) -> SeatVerdict:
    """Resolve one seat's fills and evaluate per-follower propagation. READ-ONLY."""
    master_fills, by_follower = fetch_seat_fills(db, seat, lookback_minutes)
    sv = SeatVerdict(strategy_id=seat.strategy_id, sim_account=seat.sim_account_name,
                     followers=seat.follower_accounts, master_fill_count=len(master_fills))
    sv.malformed_master = [m for m in master_fills if m.is_malformed]
    for follower in seat.follower_accounts:
        sv.per_follower.append(evaluate_follower_propagation(
            master_fills, by_follower.get(follower, []), follower, now_utc, max_lag_secs,
        ))
    return sv


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run(strategy_id: Optional[int], lookback_minutes: int, max_lag_minutes: int,
        dedup_minutes: int, dry_run: bool) -> tuple[int, dict]:
    """Wire DB load + per-seat check + dedup. Returns (exit_code, json_payload).

    Raises on DB failure so main() maps it to a fail-CLOSED ERROR (page + exit 1).
    """
    from src.database.connection import get_db
    from src.live._alert_dedup import should_fire_sync

    max_lag_secs = float(max_lag_minutes) * 60.0
    now_utc = datetime.now(timezone.utc)

    surfaced: list[dict] = []     # findings that passed dedup (paged)
    suppressed = 0                # findings deduped this run
    seats_checked = 0
    ok_seats = 0

    with get_db() as db:
        seats = load_funded_seats(db, strategy_id)
        for seat in seats:
            seats_checked += 1
            sv = check_seat(db, seat, now_utc, lookback_minutes, max_lag_secs)
            seat_findings = sv.findings
            if not seat_findings:
                ok_seats += 1
                continue
            for ftype, follower, detail in seat_findings:
                subject = f"{seat.strategy_id}:{follower}:{ftype}"
                # Page-dedup (canonical #327 mechanism). Skipped in dry-run so a
                # dry-run never writes a dedup row that would suppress a real page.
                fire = True if dry_run else should_fire_sync(_ALERT_TYPE, subject, dedup_minutes)
                if fire:
                    surfaced.append({
                        "type": ftype, "strategy_id": seat.strategy_id,
                        "sim": seat.sim_account, "follower": follower, "detail": detail,
                    })
                else:
                    suppressed += 1

    findings = len(surfaced)
    errors = 0  # a DB error raises before here -> ERROR path in main()
    payload = {
        "seats_checked": seats_checked,
        "findings": findings,
        "suppressed": suppressed,
        "ok": ok_seats,
        "errors": errors,
        "lookback_minutes": lookback_minutes,
        "max_lag_minutes": max_lag_minutes,
        "surfaced": surfaced,
    }
    return 0, payload


def main() -> int:
    ap = argparse.ArgumentParser(description="Overnight follower-propagation heartbeat (#645).")
    ap.add_argument("--strategy-id", type=int, default=None,
                    help="restrict to one live_strategies.id (default: all funded seats)")
    ap.add_argument("--lookback-minutes", type=int, default=60,
                    help="window of master fills to verify (default 60)")
    ap.add_argument("--max-lag-minutes", type=int, default=10,
                    help="a master fill unmirrored beyond this is STALE (default 10)")
    ap.add_argument("--dedup-minutes", type=int, default=30,
                    help="page-dedup window per (seat,follower,type) (default 30)")
    ap.add_argument("--dry-run", action="store_true",
                    help="detect + report but write no dedup row (no page suppression)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a human report")
    args = ap.parse_args()

    if args.lookback_minutes <= 0 or args.max_lag_minutes <= 0 or args.dedup_minutes <= 0:
        print("🚨 ALARM: follower-propagation ERROR config=invalid "
              "(lookback/max-lag/dedup minutes must be > 0)", file=sys.stderr)
        print("SUMMARY: seats_checked=0 findings=0 ok=0 errors=1")
        return 1

    try:
        _, payload = run(args.strategy_id, args.lookback_minutes, args.max_lag_minutes,
                         args.dedup_minutes, args.dry_run)
    except Exception as e:  # fail-CLOSED: cannot prove agreement -> page + exit 1.
        msg = (f"🚨 ALARM: follower-propagation ERROR (fail-closed): {e!r} — "
               f"could not verify follower propagation this run")
        print(msg, file=sys.stderr)
        print(msg)
        print("SUMMARY: seats_checked=0 findings=0 ok=0 errors=1")
        return 1

    # Per-finding ALARM lines (the wrapper greps `^🚨 ALARM`).
    for f in payload["surfaced"]:
        print(f"🚨 ALARM: follower-propagation {f['type']} "
              f"strategy_id={f['strategy_id']} sim={f['sim']} follower={f['follower']} "
              f"detail={f['detail']}")

    print(f"SUMMARY: seats_checked={payload['seats_checked']} "
          f"findings={payload['findings']} ok={payload['ok']} errors={payload['errors']}"
          + (f" (suppressed={payload['suppressed']})" if payload['suppressed'] else ""))

    if args.json:
        print(json.dumps(payload, default=str))

    if payload["seats_checked"] == 0:
        print("note: 0 funded seats with active followers loaded — no-op run "
              "(expected when no role='live' seat has a copy-trade follower).")

    # Findings exit 0 — the wrapper's ALARM grep pages even on exit 0 (mirrors
    # execution_verify). A hard ERROR already returned 1 above.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
