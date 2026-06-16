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
(role='live') seat with active copy-trade followers, reconciles the CURRENT NET
POSITION of the sim master against each follower, PER traded instrument root —
reading `nt_executions` ground truth (the data path AC#1 names). It pages on:

  DIVERGENT       master_net != follower_net for a root AND the mismatch has
                  persisted past --max-lag-minutes (no fill landed within the lag)
                  ->  frozen Copier / Windows reboot / a follower that didn't
                  mirror (or acted without) the master. This is the literal AC#1
                  "agree within N minutes" signal AND the queryable frozen-Copier
                  detection of AC#3.
  MALFORMED_FILL  a sim-master or follower fill with NULL side/qty/time — a real
                  fill whose net contribution cannot be computed -> the whole
                  reconciliation fail-CLOSES (we do NOT sum the survivors and
                  pretend agreement); never silently dropped.
  ERROR           any resolve/query failure -> fail-CLOSED (cannot prove
                  agreement = page); exits non-zero.

CURRENT-POSITION reconciliation (not windowed fill deltas, not per-fill pairing):
  * Net = signed-qty sum (long=+qty buy, short=-qty sell, verified on prod). This
    mirrors what #327 actually compares — net position — and is immune to follower
    entry/exit ambiguity (follower 'mirror' fills carry no entry/exit or order-id
    linkage, so a side+time match could mis-pair a follower EXIT to a same-side
    master ENTRY and hide a divergence; net is immune). It also catches the reverse
    case (a follower fill with no corresponding master fill).
  * The reconciliation window is ANCHORED back to the MASTER's OLDEST still-open
    live_positions row, so a MASTER-held position open for hours/overnight never
    "ages out" of the window and self-clears (Forge cross-vendor CRITICAL). The
    --lookback-minutes baseline (default 48h) is the floor; the anchor only ever
    extends it further back.

    KNOWN BOUNDARY (handed to the E3 direct-Copier-liveness follow-up): the anchor
    extends for MASTER open positions only — followers have no live_positions row.
    A FOLLOWER holding a stale position with NO master position whose opening fill
    predates the 48h baseline (and with no recent follower fills) fetches no fills
    and reconciles as flat. This is detected WHEN IT OCCURS (the divergence is in
    the window at that time -> pages every run) and only ages out if left
    unresolved for >48h. Proving a follower's CURRENT position independent of fills
    needs a live CrossTrade /positions read — the E3 increment. The bounded-fill
    model here is correct for the master-held SPOF this issue targets ("while a
    funded position is open").
  * Fills are grouped by their ACTUAL traded root (parsed from nt_executions.
    instrument), NOT the winner's instrument_id. A contract_size<1 seat is
    translated by the executor to the mini (NQ->MNQ, GC->MGC via MINI_INSTRUMENT_MAP)
    and logs fills under the mini root; filtering by the winner root would exclude
    them and report false-clean (Forge cross-vendor CRITICAL). Per-root reconcile
    observes whatever actually traded.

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
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

# Engine on sys.path for the lazy `from src...` imports inside the DB helpers.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

# Dedup key namespace.
_ALERT_TYPE = "follower_propagation_heartbeat"


# --------------------------------------------------------------------------- #
# Pure helpers — stdlib-only, no DB. Unit-tested on a depless py3.x.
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


def root_of(instrument: Optional[str]) -> str:
    """Parse the instrument ROOT from an nt_executions.instrument string. Handles
    both 'MNQ 09-26' (space-delimited month) and 'MNQ.v.0' (continuous) forms.
    Empty/None -> '' (an empty-root fill groups under '' and is reconciled like
    any other root, never silently dropped)."""
    return (instrument or "").strip().split(" ")[0].split(".")[0]


@dataclass
class Fill:
    """A single nt_executions row, already attributed to master/follower."""
    account: str
    side: Optional[str]          # raw side string (may be None/garbage)
    quantity: Optional[int]
    nt_time: Optional[datetime]  # tz-aware UTC (or None if missing)
    root: str = ""               # traded instrument root (parsed from instrument)

    @property
    def norm_side(self) -> Optional[str]:
        return normalize_side(self.side)

    @property
    def is_malformed(self) -> bool:
        """A real fill we cannot fold into the per-root net: missing side, qty,
        timestamp, OR an empty root (NULL/blank instrument — can't be attributed
        to an instrument, so two unknown-root nets must NOT silently reconcile).
        Fail-CLOSED — surfaced as a finding, never dropped."""
        return (self.norm_side is None or self.quantity is None
                or self.nt_time is None or not self.root)


def signed_qty(fill: "Fill") -> Optional[int]:
    """Signed net contribution to position: +qty for long(buy), -qty for
    short(sell). None if malformed (caller must fail-closed, never treat None
    as 0 — that would drop a real observation)."""
    s = fill.norm_side
    if s is None or fill.quantity is None:
        return None
    return fill.quantity if s == "long" else -fill.quantity


def _to_aware_utc(dt: datetime) -> datetime:
    """nt_executions.nt_time is `timestamp with time zone` (tz-aware UTC), but a
    naive value is treated as UTC defensively (mirrors session_slippage_check)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@dataclass
class FollowerVerdict:
    follower: str
    root: str = ""
    status: str = "ok"   # 'ok' | 'divergent' | 'pending' | 'unverifiable'
    master_net: Optional[int] = None
    follower_net: Optional[int] = None
    detail: str = ""


def _reconcile_root(master_fills: list[Fill], follower_fills: list[Fill],
                    follower: str, root: str, now_utc: datetime,
                    max_lag_secs: float) -> FollowerVerdict:
    """Reconcile the net position of the master vs one follower for ONE root.

    Fail-CLOSED on malformed input: if ANY relevant fill has a NULL/garbage side,
    qty, or timestamp, return 'unverifiable' rather than summing the survivors and
    declaring agreement (which would fail OPEN).

    A net mismatch is DIVERGENT only once the propagation window has elapsed — if
    the most recent fill landed within max_lag the follower may still be mirroring
    (PENDING). Otherwise the mismatch has settled (DIVERGENT)."""
    relevant = master_fills + follower_fills
    malformed = [f for f in relevant if f.is_malformed]
    if malformed:
        return FollowerVerdict(
            follower=follower, root=root, status="unverifiable",
            detail=(f"root={root}: {len(malformed)} of {len(relevant)} fills malformed "
                    f"(NULL side/qty/time) — cannot reconcile net (fail-closed)"),
        )

    master_net = sum(signed_qty(f) for f in master_fills)      # all well-formed
    follower_net = sum(signed_qty(f) for f in follower_fills)

    if master_net == follower_net:
        return FollowerVerdict(follower=follower, root=root, status="ok",
                               master_net=master_net, follower_net=follower_net)

    latest = max(_to_aware_utc(f.nt_time) for f in relevant)   # mismatch => >=1 fill
    if (now_utc - latest).total_seconds() <= max_lag_secs:
        return FollowerVerdict(
            follower=follower, root=root, status="pending",
            master_net=master_net, follower_net=follower_net,
            detail=(f"root={root}: net mismatch (master_net={master_net} "
                    f"follower_net={follower_net}) but a fill landed within max-lag — "
                    f"still propagating"),
        )
    return FollowerVerdict(
        follower=follower, root=root, status="divergent",
        master_net=master_net, follower_net=follower_net,
        detail=(f"root={root}: net mismatch persisted past max-lag: "
                f"master_net={master_net} vs follower_net={follower_net}"),
    )


def evaluate_follower_propagation(
    master_fills: list[Fill],
    follower_fills: list[Fill],
    follower: str,
    now_utc: datetime,
    max_lag_secs: float,
) -> list[FollowerVerdict]:
    """Reconcile the master vs one follower PER traded root (grouped by the fill's
    actual instrument root, so a mini-mapped seat's MNQ/MGC fills are reconciled
    under the root they actually traded — not the winner's instrument_id). Returns
    one verdict per root that has any master-or-follower fill. A root with no fills
    on either side contributes nothing (correctly flat)."""
    by_root_master: dict[str, list[Fill]] = defaultdict(list)
    by_root_follower: dict[str, list[Fill]] = defaultdict(list)
    for f in master_fills:
        by_root_master[f.root].append(f)
    for f in follower_fills:
        by_root_follower[f.root].append(f)

    verdicts: list[FollowerVerdict] = []
    for root in sorted(set(by_root_master) | set(by_root_follower)):
        verdicts.append(_reconcile_root(
            by_root_master.get(root, []), by_root_follower.get(root, []),
            follower, root, now_utc, max_lag_secs,
        ))
    if not verdicts:
        # No fills at all for this follower on any root -> trivially balanced.
        verdicts.append(FollowerVerdict(follower=follower, status="ok",
                                        master_net=0, follower_net=0))
    return verdicts


@dataclass
class SeatVerdict:
    strategy_id: int
    sim_account: str
    followers: list[str]
    per_follower: list[FollowerVerdict] = field(default_factory=list)

    @property
    def findings(self) -> list[tuple[str, str, str, str]]:
        """List of (type, follower, root, detail) page-worthy findings for this seat."""
        out: list[tuple[str, str, str, str]] = []
        for fv in self.per_follower:
            if fv.status == "divergent":
                out.append(("DIVERGENT", fv.follower, fv.root, fv.detail))
            elif fv.status == "unverifiable":
                out.append(("MALFORMED_FILL", fv.follower, fv.root, fv.detail))
        return out


# --------------------------------------------------------------------------- #
# DB layer — lazy imports so the pure helpers above are importable without
# SQLAlchemy (unit tests run depless).
# --------------------------------------------------------------------------- #

@dataclass
class SeatSpec:
    strategy_id: int
    sim_account_name: str   # EFFECTIVE master account (broker_account_name override applied)
    follower_accounts: list[str]


def load_funded_seats(db, strategy_id: Optional[int]) -> list[SeatSpec]:
    """Funded (role='live', enabled) seats with >=1 ACTIVE copy-trade follower.
    READ-ONLY. Mirrors the executor follower query (active prop_farm_accounts
    statuses; terminal 'blown'/'closed' excluded).

    The EFFECTIVE sim-master account is `COALESCE(sa.broker_account_name, sa.name)`
    — the same resolution the executor uses (executor.py:671). Critical: a seat
    with a broker_account_name override (e.g. sa.name='SimCT-Apex-3' but
    broker_account_name='SimCT-Apex3', the documented name quirk) records its
    master fills in nt_executions under the BROKER name; matching on sa.name
    would load ZERO master fills and report the seat falsely CLEAN (a fail-OPEN)."""
    from sqlalchemy import text

    clause = "AND ls.id = :sid" if strategy_id is not None else ""
    rows = db.execute(text(f"""
        SELECT ls.id AS strategy_id,
               COALESCE(sa.broker_account_name, sa.name) AS sim_name,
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
        seats.append(SeatSpec(strategy_id=r.strategy_id, sim_account_name=r.sim_name,
                              follower_accounts=followers))
    return seats


def fetch_seat_fills(db, seat: SeatSpec, now_utc: datetime,
                     lookback_minutes: int) -> tuple[list[Fill], dict[str, list[Fill]]]:
    """Fetch every fill on the seat's sim-master + follower accounts since the
    reconciliation window start. Selection is by ACCOUNT membership across ALL
    roots (NOT filtered to the winner's instrument) — fills are grouped by their
    actual traded root downstream, so a mini-mapped seat (NQ->MNQ) is reconciled
    under the root it really traded. Selection is also classification-agnostic —
    any fill on the master account is a master action that must be mirrored, so an
    odd unclassified master fill is still counted (fail-closed). READ-ONLY.

    Window: NOW()-lookback, but EXTENDED back to the master's oldest still-open
    live_positions.opened_at so a held-open position's entry never ages out of the
    window (which would let a real divergence self-clear — fail-closed on horizon).

    Returns (master_fills, {follower_account: [fills]})."""
    from sqlalchemy import text

    # Anchor the window to the oldest still-open master position (if any).
    anchor = db.execute(text("""
        SELECT MIN(opened_at) FROM live_positions
         WHERE live_strategy_id = :sid AND closed_at IS NULL
    """), {"sid": seat.strategy_id}).scalar()
    since = now_utc - timedelta(minutes=lookback_minutes)
    if anchor is not None:
        anchor_utc = anchor if anchor.tzinfo is not None else anchor.replace(tzinfo=timezone.utc)
        since = min(since, anchor_utc)

    accounts = [seat.sim_account_name, *seat.follower_accounts]
    rows = db.execute(text("""
        SELECT account, side, quantity, nt_time, instrument
          FROM nt_executions
         WHERE account = ANY(:accounts)
           AND nt_time >= :since
    """), {"accounts": accounts, "since": since}).fetchall()

    master: list[Fill] = []
    by_follower: dict[str, list[Fill]] = {a: [] for a in seat.follower_accounts}
    for r in rows:
        f = Fill(account=r.account, side=r.side,
                 quantity=int(r.quantity) if r.quantity is not None else None,
                 nt_time=r.nt_time, root=root_of(r.instrument))
        if r.account == seat.sim_account_name:
            master.append(f)
        elif r.account in by_follower:
            by_follower[r.account].append(f)
    return master, by_follower


def check_seat(db, seat: SeatSpec, now_utc: datetime, lookback_minutes: int,
               max_lag_secs: float) -> SeatVerdict:
    """Resolve one seat's fills and reconcile per-follower, per-root net. READ-ONLY."""
    master_fills, by_follower = fetch_seat_fills(db, seat, now_utc, lookback_minutes)
    sv = SeatVerdict(strategy_id=seat.strategy_id, sim_account=seat.sim_account_name,
                     followers=seat.follower_accounts)
    for follower in seat.follower_accounts:
        sv.per_follower.extend(evaluate_follower_propagation(
            master_fills, by_follower.get(follower, []), follower, now_utc, max_lag_secs,
        ))
    return sv


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run(strategy_id: Optional[int], lookback_minutes: int, max_lag_minutes: int,
        dedup_minutes: int, dry_run: bool) -> tuple[int, dict]:
    """Wire DB load + per-seat reconcile + dedup. Returns (exit_code, json_payload).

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
            for ftype, follower, root, detail in seat_findings:
                subject = f"{seat.strategy_id}:{follower}:{root}:{ftype}"
                # Page-dedup (canonical #327 mechanism). Skipped in dry-run so a
                # dry-run never writes a dedup row that would suppress a real page.
                fire = True if dry_run else should_fire_sync(_ALERT_TYPE, subject, dedup_minutes)
                if fire:
                    surfaced.append({
                        "type": ftype, "strategy_id": seat.strategy_id,
                        "sim": seat.sim_account_name, "follower": follower,
                        "root": root, "detail": detail,
                    })
                else:
                    suppressed += 1

    payload = {
        "seats_checked": seats_checked,
        "findings": len(surfaced),
        "suppressed": suppressed,
        "ok": ok_seats,
        "errors": 0,  # a DB error raises before here -> ERROR path in main()
        "lookback_minutes": lookback_minutes,
        "max_lag_minutes": max_lag_minutes,
        "surfaced": surfaced,
    }
    return 0, payload


def main() -> int:
    ap = argparse.ArgumentParser(description="Overnight follower-propagation heartbeat (#645).")
    ap.add_argument("--strategy-id", type=int, default=None,
                    help="restrict to one live_strategies.id (default: all funded seats)")
    ap.add_argument("--lookback-minutes", type=int, default=2880,
                    help="baseline position-history horizon in minutes (default 2880=48h); "
                         "auto-extended back to the master's oldest open position so a "
                         "held-open divergence never ages out")
    ap.add_argument("--max-lag-minutes", type=int, default=10,
                    help="a net mismatch persisting beyond this is DIVERGENT (default 10)")
    ap.add_argument("--dedup-minutes", type=int, default=30,
                    help="page-dedup window per (seat,follower,type) (default 30)")
    ap.add_argument("--dry-run", action="store_true",
                    help="detect + report but write no dedup row (no page suppression)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a human report")
    args = ap.parse_args()

    if args.lookback_minutes <= 0 or args.max_lag_minutes <= 0 or args.dedup_minutes <= 0:
        print("🚨 ALARM: follower-propagation ERROR config=invalid "
              "(lookback/max-lag/dedup minutes must be > 0)", file=sys.stderr)
        print("🚨 ALARM: follower-propagation ERROR config=invalid "
              "(lookback/max-lag/dedup minutes must be > 0)")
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
