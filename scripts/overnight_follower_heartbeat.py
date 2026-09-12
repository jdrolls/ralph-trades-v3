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

  --- E3 (#652), DIRECT CrossTrade current-position reconciliation (--ct-probe) ---
  POSITION_DIVERGENT  master vs follower CURRENT CrossTrade net position disagree
                  for a root with no fill within max-lag -> a frozen Copier or a
                  stale/unmirrored follower position the bounded-fill model cannot
                  see (fill-INDEPENDENT). Closes the two known boundaries below.
  POSITION_MALFORMED  a current CT position with NULL qty / blank instrument ->
                  fail-CLOSED (never silently reconciled as agreement).
  COPIER_UNREACHABLE  the CrossTrade /positions read failed OR returned a degraded
                  body (204/error/malformed — raise_on_degraded=True forces a raise
                  rather than a fail-OPEN empty list) -> the NT Copier / CT API /
                  Windows-bridge liveness alarm (deduped, exit 0, E1 fill-check still
                  runs). The AC#3 "frozen Copier produces an alert even with no
                  trades" signal at the API layer, and the only fail-CLOSE for a
                  stale FOLLOWER position when the master is flat (no Ralph-side
                  follower ground truth exists).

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

    RESOLVED by E3 (#652): the --ct-probe direct CrossTrade current-position read
    reconciles each follower's LIVE position against the master's, independent of
    fill history -> POSITION_DIVERGENT closes both boundaries above, and a failed
    /positions read pages COPIER_UNREACHABLE (AC#3 liveness with no recent trades).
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

READ-ONLY except the canonical alert-dedup rows that track open heartbeat
incidents. Changes NO live seat, NEVER flattens, writes no live_positions /
live_strategies.

DORMANT-overnight today (RTH-only seats hold no overnight positions) but ACTIVE
present-day value: a periodic backstop to the event-driven #327 on the live
funded copy-trade seats during RTH, and it activates the moment a funded non-RTH
seat trades (gated by the #595 hard invariant).

Producer->consumer contract (overnight-follower-heartbeat-wrapper.sh greps these):
  * Always prints  `SUMMARY: seats_checked=N findings=M ok=O errors=E`.
  * Per surfaced (non-deduped) finding, one line:
      `🚨 ALARM: follower-propagation <TYPE> strategy_id=<id> sim=<m> follower=<f> ...`
  * Per cleared incident, one distinct non-alarm line:
      `✅ RESOLVED: follower-propagation subject=<subject>`
  * Findings exit 0 (the wrapper's ALARM grep pages even on exit 0, mirroring
    execution_verify); a hard ERROR prints an ALARM line AND exits 1 (so the
    wrapper's FAILED path also fires).

Usage:
  python scripts/overnight_follower_heartbeat.py
  python scripts/overnight_follower_heartbeat.py --lookback-minutes 60 --max-lag-minutes 10
  python scripts/overnight_follower_heartbeat.py --strategy-id 243 --dry-run --json
  python scripts/overnight_follower_heartbeat.py --no-ct-probe   # bounded-fill only (E1)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Engine on sys.path for the lazy `from src...` imports inside the DB helpers.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

# Dedup key namespace.
_ALERT_TYPE = "follower_propagation_heartbeat"
DEFAULT_DEDUP_MINUTES = 240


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
    source: str = "fill"  # 'fill' (E1 nt_executions delta) | 'position' (E3 direct CT read)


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


# --------------------------------------------------------------------------- #
# E3 (#652): DIRECT current-position reconciliation — independent of fill history.
#
# The bounded-fill model above closes the master-held SPOF, but two boundaries
# remain (documented in the module docstring + #652): a FOLLOWER holding a stale
# position whose opening fill predates the lookback window cannot be reconstructed
# from windowed fills. The fix is to read the follower's (and master's) CURRENT
# position directly from CrossTrade and reconcile net-per-root. This also delivers
# AC#3 — a frozen NT Copier produces an alert even with no RECENT fills, because a
# current-position mismatch is visible without any in-window fill event.
# --------------------------------------------------------------------------- #

@dataclass
class CtPos:
    """A single CURRENT CrossTrade position attributed to an account.

    net_pos is the signed current quantity (long=+, short=-, qty==0 already
    filtered out by CrossTradeTrader.get_positions). instrument is the NT-format
    symbol ('MES JUN26'); the traded root is parsed via root_of so a mini-mapped
    seat (NQ->MNQ) reconciles under the root it actually holds."""
    account: str
    instrument: Optional[str]
    net_pos: Optional[int]

    @property
    def root(self) -> str:
        return root_of(self.instrument)

    @property
    def is_malformed(self) -> bool:
        """A real position we cannot fold into a per-root net: missing signed qty
        or an empty/blank instrument (can't attribute to a root). Fail-CLOSED —
        surfaced as a finding, never silently reconciled."""
        return self.net_pos is None or not self.root


def evaluate_direct_positions(
    master_pos: list[CtPos],
    follower_pos: list[CtPos],
    follower: str,
    latest_fill_age_by_root: dict[str, datetime],
    now_utc: datetime,
    max_lag_secs: float,
) -> list[FollowerVerdict]:
    """Reconcile the master's vs one follower's CURRENT net position PER root,
    independent of fill history. Returns one verdict per root either side holds.

    Fail-CLOSED: any malformed position (NULL qty / empty root) on a root makes
    that root 'unverifiable' rather than summing survivors and declaring agreement.

    A net mismatch is DIVERGENT only once the propagation window has elapsed: if a
    fill landed on this root within max_lag (passed in latest_fill_age_by_root from
    the same run's nt_executions read), the Copier may still be mirroring (PENDING)
    — this is what stops a false page during active propagation. A root with NO
    recent fill whose current nets disagree is a settled divergence (the boundary
    case the bounded-fill model cannot see)."""
    by_root_master: dict[str, list[CtPos]] = defaultdict(list)
    by_root_follower: dict[str, list[CtPos]] = defaultdict(list)
    for p in master_pos:
        by_root_master[p.root].append(p)
    for p in follower_pos:
        by_root_follower[p.root].append(p)

    verdicts: list[FollowerVerdict] = []
    for root in sorted(set(by_root_master) | set(by_root_follower)):
        m_list = by_root_master.get(root, [])
        f_list = by_root_follower.get(root, [])
        malformed = [p for p in (m_list + f_list) if p.is_malformed]
        if malformed:
            verdicts.append(FollowerVerdict(
                follower=follower, root=root, status="unverifiable", source="position",
                detail=(f"root={root}: {len(malformed)} of {len(m_list)+len(f_list)} current "
                        f"positions malformed (NULL qty / blank instrument) — cannot reconcile "
                        f"net (fail-closed)"),
            ))
            continue
        master_net = sum(p.net_pos for p in m_list)
        follower_net = sum(p.net_pos for p in f_list)
        if master_net == follower_net:
            verdicts.append(FollowerVerdict(follower=follower, root=root, status="ok",
                                            source="position", master_net=master_net,
                                            follower_net=follower_net))
            continue
        latest = latest_fill_age_by_root.get(root)
        if latest is not None and (now_utc - _to_aware_utc(latest)).total_seconds() <= max_lag_secs:
            verdicts.append(FollowerVerdict(
                follower=follower, root=root, status="pending", source="position",
                master_net=master_net, follower_net=follower_net,
                detail=(f"root={root}: current position mismatch (master_net={master_net} "
                        f"follower_net={follower_net}) but a fill landed within max-lag — "
                        f"still propagating"),
            ))
            continue
        verdicts.append(FollowerVerdict(
            follower=follower, root=root, status="divergent", source="position",
            master_net=master_net, follower_net=follower_net,
            detail=(f"root={root}: DIRECT current-position divergence "
                    f"(master_net={master_net} vs follower_net={follower_net}) with no "
                    f"fill within max-lag — frozen Copier / unmirrored or stale follower "
                    f"position (fill-independent, #652)"),
        ))
    return verdicts


@dataclass
class SeatVerdict:
    strategy_id: int
    sim_account: str
    followers: list[str]
    per_follower: list[FollowerVerdict] = field(default_factory=list)

    @property
    def findings(self) -> list[tuple[str, str, str, str]]:
        """List of (type, follower, root, detail) page-worthy findings for this seat.
        Type is source-aware: a bounded-fill divergence (E1) and a direct
        current-position divergence (E3) page under distinct types so the operator
        can tell which signal fired and they dedup independently."""
        out: list[tuple[str, str, str, str]] = []
        for fv in self.per_follower:
            pos = fv.source == "position"
            if fv.status == "divergent":
                out.append(("POSITION_DIVERGENT" if pos else "DIVERGENT",
                            fv.follower, fv.root, fv.detail))
            elif fv.status == "unverifiable":
                out.append(("POSITION_MALFORMED" if pos else "MALFORMED_FILL",
                            fv.follower, fv.root, fv.detail))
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


async def _fetch_ct_positions_async(accounts: list[str]) -> dict[str, list[CtPos]]:
    """Read CURRENT CrossTrade positions for `accounts` in ONE REST call. The
    CrossTrade ?account= filter is broken (returns all), so a single unfiltered
    get_positions() returns every account's positions; we group client-side. Same
    instantiation clear_orphan.py / eval_threshold_monitor use. Raises on
    network/parse failure so the caller fail-CLOSES into a COPIER_UNREACHABLE
    liveness page (the AC#3 'frozen Copier with no trades' signal). READ-ONLY."""
    from src.crosstrade.auth import CrossTradeAuth
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    wanted = set(accounts)
    by_account: dict[str, list[CtPos]] = {a: [] for a in accounts}
    auth = CrossTradeAuth()
    client = CrossTradeClient(auth)
    trader = CrossTradeTrader(client)
    try:
        # raise_on_degraded=True: a malformed/204/error /positions body must RAISE
        # (-> COPIER_UNREACHABLE), NOT normalize to [] — otherwise a degraded read
        # reports every account flat and a stale FOLLOWER position (master flat, so
        # the live_positions cross-check can't see it) is silently CLEAN. There is no
        # Ralph-side ground truth for follower positions, so the read contract is the
        # only place to fail-CLOSE this (Forge re-verify HIGH, #677).
        positions = await trader.get_positions(raise_on_degraded=True)  # ALL accts
    finally:
        await client.close()
    for p in positions:
        acct = getattr(p, "account_name", "") or ""
        if acct in wanted:
            by_account[acct].append(
                CtPos(account=acct, instrument=p.instrument, net_pos=p.net_pos))
    return by_account


def fetch_current_ct_positions(accounts: list[str]) -> dict[str, list[CtPos]]:
    """Sync wrapper around the async CT read (one asyncio.run per heartbeat).

    Retries transient CT /positions failures up to three total attempts before
    re-raising into the caller's fail-CLOSED COPIER_UNREACHABLE path. Each attempt
    is capped at 25 seconds, so three attempts plus two retry sleeps remain below
    the wrapper's 120-second budget; wait_for cancellation unwinds the client's
    finally block and closes it. The dedup path used afterward is should_fire_sync
    (sync engine, no event-loop affinity), so it is safe to call after each
    fresh-loop asyncio.run. Module-level so tests monkeypatch it (mirrors the
    load_funded_seats / check_seat injection pattern).
    """
    import asyncio

    # Keep this bounded beneath the wrapper's 120s FOLLOWER_HEARTBEAT_TIMEOUT;
    # #1868 leaves the E1 fill phase enough time to complete after CT retries.
    deadline = time.monotonic() + 75
    for attempt in range(1, 4):
        try:
            async def _bounded() -> dict[str, list[CtPos]]:
                return await asyncio.wait_for(
                    _fetch_ct_positions_async(accounts), timeout=25,
                )

            return asyncio.run(_bounded())
        except Exception as e:
            # Do not begin another sleep/retry after consuming the CT portion of
            # the wrapper budget: re-raise into COPIER_UNREACHABLE immediately.
            if attempt == 3 or time.monotonic() >= deadline:
                raise
            print(f"note: CT /positions read failed (attempt {attempt}/3), retrying: {e}",
                  file=sys.stderr)
            time.sleep(5)

    raise AssertionError("unreachable: CT retry loop exhausted")


def _latest_fill_age_by_root(fills: list[Fill]) -> dict[str, datetime]:
    """Most-recent well-formed fill time PER root, for the direct-position PENDING
    check (a current-position mismatch on a root with a fill inside max-lag is
    still propagating, not a settled divergence). The caller passes ONE follower's
    own fills — never the shared master stream — so a master fill cannot grace a
    different follower's settled divergence (Forge HIGH, #677)."""
    latest: dict[str, datetime] = {}
    for f in fills:
        if f.nt_time is None or not f.root:
            continue
        t = _to_aware_utc(f.nt_time)
        if f.root not in latest or t > latest[f.root]:
            latest[f.root] = t
    return latest


def _master_has_open_position(db, strategy_id: int) -> bool:
    """True if the sim-master has an OPEN live_positions row (Ralph's own ground
    truth). Used to fail-CLOSED when the CT probe attributes ZERO positions to a
    master Ralph believes is holding: client.get_positions() returns [] (does NOT
    raise) for a 204 / non-raising error body lacking a 'positions' key
    (crosstrade/client.py:256), and an account-name mismatch likewise yields []
    — either would otherwise reconcile the seat as falsely CLEAN
    (silent-failure-hunter HIGH + MEDIUM, #677). Module-level so tests inject it."""
    from sqlalchemy import text
    return bool(db.execute(text(
        "SELECT EXISTS(SELECT 1 FROM live_positions "
        "WHERE live_strategy_id = :sid AND closed_at IS NULL)"
    ), {"sid": strategy_id}).scalar())


def _seat_ct_attribution_trusted(db, strategy_id: int,
                                  master_ct_positions: list[CtPos]) -> bool:
    """Whether CT's master attribution can prove absent roots are flat for a seat.

    At least one well-formed master position is positive attribution. Otherwise
    query Ralph's master ground truth: an open row with only malformed or no CT
    master positions is degraded attribution and must fail closed (#677, #1868).
    This deliberately avoids the live_positions query on the common well-formed
    position path.
    """
    if any(not position.is_malformed for position in master_ct_positions):
        return True
    return not _master_has_open_position(db, strategy_id)


def check_seat(db, seat: SeatSpec, now_utc: datetime, lookback_minutes: int,
               max_lag_secs: float,
               ct_positions: Optional[dict[str, list[CtPos]]] = None,
               ct_attribution_trusted: Optional[bool] = None) -> SeatVerdict:
    """Resolve one seat's fills and reconcile per-follower, per-root net. When
    ct_positions is provided (E3 --ct-probe), ALSO reconcile each follower's CURRENT
    CrossTrade position against the master's — fill-independent, closing the stale-
    follower boundaries E1 cannot. READ-ONLY."""
    master_fills, by_follower = fetch_seat_fills(db, seat, now_utc, lookback_minutes)
    sv = SeatVerdict(strategy_id=seat.strategy_id, sim_account=seat.sim_account_name,
                     followers=seat.follower_accounts)
    master_ct_positions = [] if ct_positions is None else ct_positions.get(
        seat.sim_account_name, [])
    if ct_positions is not None:
        if ct_attribution_trusted is None:
            ct_attribution_trusted = _seat_ct_attribution_trusted(
                db, seat.strategy_id, master_ct_positions)
        # The predicate can only be false when Ralph has an open master row:
        # only malformed/no CT attribution reached the database fallback.
        master_has_open_position = not ct_attribution_trusted
    else:
        ct_attribution_trusted = False
        master_has_open_position = False

    for follower in seat.follower_accounts:
        f_fills = by_follower.get(follower, [])
        e1_verdicts = evaluate_follower_propagation(
            master_fills, f_fills, follower, now_utc, max_lag_secs,
        )
        if ct_positions is None:
            # No successful current-position truth exists: preserve the E1
            # fail-CLOSED signal exactly as-is.
            sv.per_follower.extend(e1_verdicts)
            continue

        # PENDING grace is driven by THIS follower's OWN recent fills only. A
        # master fill is shared across a seat's followers and may be for a
        # DIFFERENT position change — crediting it would downgrade a 2nd
        # follower's settled POSITION_DIVERGENT to PENDING and mask it
        # indefinitely while the master keeps trading (Forge HIGH, #677). A
        # current mismatch with no recent FOLLOWER fill IS the frozen-Copier
        # signal -> page (fail-closed).
        latest_by_root = _latest_fill_age_by_root(f_fills)
        e3_verdicts = evaluate_direct_positions(
            master_ct_positions, ct_positions.get(follower, []),
            follower, latest_by_root, now_utc, max_lag_secs,
        )
        e3_by_root = {verdict.root: verdict for verdict in e3_verdicts}
        for e1 in e1_verdicts:
            e3 = e3_by_root.get(e1.root)
            if e1.status == "divergent":
                if e3 is None and ct_attribution_trusted:
                    print(f"note: E1 replay mismatch on {follower}/{e1.root} suppressed: "
                          "E3 root absent under trusted CT attribution, so both sides are "
                          "currently flat (stale replay history, #1868)", file=sys.stderr)
                    continue
                if e3 is not None and e3.status == "ok" and e3.master_net == e3.follower_net:
                    print(f"note: E1 replay mismatch on {follower}/{e1.root} suppressed: "
                          "E3 positions aligned (stale replay history, #1868)",
                          file=sys.stderr)
                    continue
                if e3 is not None and e3.status == "divergent":
                    # E3's POSITION_DIVERGENT is the same current incident; do
                    # not turn one propagation failure into two pages (#1868).
                    continue
            # PENDING and UNVERIFIABLE E1 verdicts remain fail-CLOSED. An absent
            # E3 root is aligned only under trusted CT attribution; the #677
            # zero-attribution case keeps E1 fail-CLOSED and pageable.
            sv.per_follower.append(e1)
        sv.per_follower.extend(e3_verdicts)

    # Positive-attribution fail-CLOSE: if Ralph holds an OPEN master position but the
    # CT read attributed ZERO positions to the master account, the empty per-seat
    # reconcile above is NOT proof of agreement — it is a degraded /positions read
    # (client returns [] without raising) or an account-name mismatch. Page it once
    # per seat rather than report falsely CLEAN (silent-failure-hunter HIGH+MEDIUM
    # #677). A genuinely-flat master (no open row) needs no confirmation -> no false
    # page on a normally-empty fleet.
    if ct_positions is not None and not master_ct_positions and master_has_open_position:
        sv.per_follower.append(FollowerVerdict(
            follower="(master)", root="*", status="divergent", source="position",
            detail=(f"master {seat.sim_account_name} has an OPEN live_positions row but "
                    f"CrossTrade attributed ZERO positions to it — degraded /positions "
                    f"read (empty/204/non-raising error body) or account-name mismatch; "
                    f"cannot confirm follower liveness (fail-closed, #677)")))
    return sv


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _is_clear_eligible(subject: str, checked_strategy_ids: set[int], ct_probe: bool,
                       ct_ok: bool) -> bool:
    """Whether this run observed enough scope and CT truth to clear `subject`.

    Position-derived findings require a successful CT read; Copier liveness keeps
    its existing probe-enabled eligibility rule.
    """
    parts = subject.split(":", 3)
    strategy_id_token = parts[0] if parts else ""
    finding_type = parts[3] if len(parts) == 4 else ""

    if finding_type == "COPIER_UNREACHABLE":
        # With the CT probe disabled, this run never checked Copier liveness, so
        # a prior unreachable incident cannot be truthfully resolved (case c).
        return ct_probe

    if finding_type in {"POSITION_DIVERGENT", "POSITION_MALFORMED"} and not ct_ok:
        # A failed or disabled CT probe did not observe current positions, so an
        # absent E3 finding is not evidence that a prior position incident cleared.
        return False

    try:
        strategy_id = int(strategy_id_token)
    except ValueError:
        # A malformed subject cannot be confidently tied to an observed seat;
        # preserve it rather than risking a false RESOLVED notification.
        return False

    # A --strategy-id run and an operator-disabled seat both narrow `seats`.
    # Only a strategy checked in this run was observable enough to clear (a, b).
    return strategy_id in checked_strategy_ids


def run(strategy_id: Optional[int], lookback_minutes: int, max_lag_minutes: int,
        dedup_minutes: int, dry_run: bool, ct_probe: bool = False,
        now_utc: Optional[datetime] = None) -> tuple[int, dict]:
    """Wire DB load + per-seat reconcile + dedup. Returns (exit_code, json_payload).

    Raises on DB failure so main() maps it to a fail-CLOSED ERROR (page + exit 1).

    ct_probe (E3 #652): when True, read CURRENT CrossTrade positions ONCE (all
    seats' accounts in a single REST call) and reconcile each follower's live
    position against the master's, independent of fill history. A CT read failure
    does NOT crash the run — it fail-CLOSES into a deduped COPIER_UNREACHABLE
    liveness page and the bounded-fill (E1) reconciliation still runs."""
    from src.database.connection import get_db
    from src.live._alert_dedup import (
        acknowledge_sync,
        classify_fire_sync,
        list_open_subjects_sync,
        record_fire_sync,
    )
    from src.live.session import cme_globex_open

    max_lag_secs = float(max_lag_minutes) * 60.0
    now_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ZoneInfo("America/New_York"))
    market_open = cme_globex_open(now_et)

    surfaced: list[dict] = []     # findings that passed dedup (paged)
    suppressed = 0                # findings deduped this run
    current_subjects: set[str] = set()
    cleared: list[str] = []
    seats_checked = 0
    ok_seats = 0

    def _emit(ftype, strategy_id_, sim, follower, root, detail) -> None:
        """Classify and record a finding under the edge-triggered page policy.

        New incidents always fire; only persisting incidents are market-gated.
        Shared by per-seat reconciliation and the global Copier liveness alarm.
        """
        nonlocal suppressed
        subject = f"{strategy_id_}:{follower}:{root}:{ftype}"
        if dry_run:
            # Dry-runs surface every finding but never touch dedup state.
            current_subjects.add(subject)
            surfaced.append({"type": ftype, "strategy_id": strategy_id_, "sim": sim,
                             "follower": follower, "root": root, "detail": detail})
            return

        if ftype == "COPIER_UNREACHABLE" and not market_open:
            # Still add to current_subjects even though we don't page: an
            # observed-but-log-only finding must protect its existing dedup row
            # from the post-loop clear-detection sweep below. Without this, a
            # genuinely-still-down copier that recurs while the market is closed
            # would be wrongly reported as RESOLVED and its dedup row deleted —
            # a false "recovered" signal to the operator (verification finding).
            current_subjects.add(subject)
            print("note: COPIER_UNREACHABLE is log-only while CME Globex is closed",
                  file=sys.stderr)
            return

        # Track every observed, dedup-eligible divergence before deciding whether
        # to page it: a suppressed persistent incident is still open, not cleared.
        current_subjects.add(subject)
        classification = classify_fire_sync(_ALERT_TYPE, subject, dedup_minutes)
        if classification == "new":
            surfaced.append({"type": ftype, "strategy_id": strategy_id_, "sim": sim,
                             "follower": follower, "root": root, "detail": detail})
            record_fire_sync(_ALERT_TYPE, subject)
        elif classification == "reminder" and market_open:
            surfaced.append({"type": ftype, "strategy_id": strategy_id_, "sim": sim,
                             "follower": follower, "root": root, "detail": detail})
            record_fire_sync(_ALERT_TYPE, subject)
        else:
            suppressed += 1

    with get_db() as db:
        seats = load_funded_seats(db, strategy_id)
        checked_strategy_ids = {seat.strategy_id for seat in seats}

        # E3: one CT read for every account across all seats (the broken ?account=
        # filter means a single unfiltered call already returns everything). A
        # failure here is the liveness signal itself -> fail-CLOSED page, NOT crash.
        ct_positions: Optional[dict[str, list[CtPos]]] = None
        if ct_probe and seats:
            accounts = sorted({a for s in seats
                               for a in (s.sim_account_name, *s.follower_accounts)})
            try:
                ct_positions = fetch_current_ct_positions(accounts)
            except Exception as e:  # CT / NT-Copier bridge unreachable -> AC#3 liveness
                _emit("COPIER_UNREACHABLE", 0, "-", "all", "-",
                      f"CrossTrade /positions read failed: {e!r} — cannot prove follower "
                      f"liveness this run (frozen NT Copier / CT API / Windows bridge down)")
                ct_positions = None  # skip per-seat position checks; E1 fill check still runs

        # A position-derived incident is clearable only after a successful CT read
        # whose master attribution is trusted for EVERY checked seat. A 200 with
        # empty/account-mismatched (or malformed-only) master positions is not
        # evidence an existing per-root incident resolved (#677, #1868).
        ct_ok = ct_probe and ct_positions is not None

        for seat in seats:
            ct_attribution_trusted: Optional[bool] = None
            if ct_positions is not None:
                master_ct_positions = ct_positions.get(seat.sim_account_name, [])
                ct_attribution_trusted = _seat_ct_attribution_trusted(
                    db, seat.strategy_id, master_ct_positions)
                if not ct_attribution_trusted:
                    # One degraded seat makes clearing position-derived subjects
                    # unsafe for the whole run: preserve frozen-Copier signals.
                    ct_ok = False
            seats_checked += 1
            sv = check_seat(
                db, seat, now_utc, lookback_minutes, max_lag_secs, ct_positions,
                ct_attribution_trusted,
            )
            seat_findings = sv.findings
            if not seat_findings:
                ok_seats += 1
                continue
            for ftype, follower, root, detail in seat_findings:
                _emit(ftype, seat.strategy_id, seat.sim_account_name, follower, root, detail)

    if not dry_run:
        open_subjects = list_open_subjects_sync(_ALERT_TYPE)
        for subject in open_subjects:
            if (subject not in current_subjects
                    and _is_clear_eligible(subject, checked_strategy_ids, ct_probe, ct_ok)):
                # #1846 proved cooldown acknowledges suppress flap re-pages in
                # account_snapshot_liveness; apply the same shape for #1868.
                acknowledge_sync(_ALERT_TYPE, subject, cooldown_minutes=dedup_minutes)
                cleared.append(subject)

    payload = {
        "seats_checked": seats_checked,
        "findings": len(surfaced),
        "suppressed": suppressed,
        "ok": ok_seats,
        "errors": 0,  # a DB error raises before here -> ERROR path in main()
        "ct_probe": ct_probe,
        "market_open": market_open,
        "lookback_minutes": lookback_minutes,
        "max_lag_minutes": max_lag_minutes,
        "surfaced": surfaced,
        "cleared": cleared,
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
    ap.add_argument("--dedup-minutes", type=int, default=DEFAULT_DEDUP_MINUTES,
                    help="page-dedup window per (seat,follower,type) (default 240)")
    ap.add_argument("--dry-run", action="store_true",
                    help="detect + report but write no dedup row (no page suppression)")
    ap.add_argument("--ct-probe", action=argparse.BooleanOptionalAction, default=True,
                    help="E3 (#652): ALSO read CURRENT CrossTrade positions and reconcile "
                         "each follower's live position against the master's, independent of "
                         "fill history (closes the stale-follower boundaries E1 cannot, and "
                         "delivers the AC#3 frozen-Copier-with-no-trades liveness signal). "
                         "Default ON; --no-ct-probe disables (env kill-switch in the wrapper).")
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
                         args.dedup_minutes, args.dry_run, args.ct_probe)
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

    for subject in payload["cleared"]:
        print(f"✅ RESOLVED: follower-propagation subject={subject}")

    print(f"SUMMARY: seats_checked={payload['seats_checked']} "
          f"findings={payload['findings']} ok={payload['ok']} errors={payload['errors']}"
          + (f" (suppressed={payload['suppressed']})" if payload['suppressed'] else "")
          + (f" (cleared={len(payload['cleared'])})" if payload['cleared'] else ""))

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
