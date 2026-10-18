#!/usr/bin/env python3
"""Rotating copy-path canary (#1268).

Proves the sim-master -> Apex Copier -> real prop account leg once per trading
morning, on one leader/follower pair per day, round-robin across the mapped
pairs. `PreMarketCheck` already exercises Ralph -> CrossTrade -> NinjaTrader on
`SimRalph-Test`; that stops exactly where the #1243 outage lived.

Ships inert: real orders require `COPY_PATH_CANARY_ENABLED=1`. Every gate is
fail-closed and downgrades to SKIP rather than trading late or trading blind.

Pure selection//gating helpers take no database or network, so the whole
decision surface is unit-testable without touching the money path.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Sequence

# abspath, not dirname: the wrapper invokes this by absolute path but a manual
# `python3 scripts/copy_path_canary.py --dry-run` from the repo root would put a
# RELATIVE entry on sys.path, which stops resolving the moment anything chdirs.
_SCRIPT_DIR = os.path.abspath(os.path.dirname(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

# The copier tab vocabulary is imported, never re-implemented: a second parser
# that disagreed with copier_coverage_reconcile (#1380) about which route is
# armed would let the hourly reconciler and the canary reach opposite verdicts
# about the same tab.
# #2200: broker reject vocabulary is owned by firm_configs; the reconciler's
# import has already put engine/ on sys.path.
from copier_coverage_reconcile import (
    CopierTab,
    _same_contract,
    normalize_account,
    parse_copier_tabs,
    symbol_root_from_copier_instrument,
)
from src.core.firm_configs import is_known_rejection_error  # noqa: E402

# --- Verdicts -------------------------------------------------------------
# PASS / FAIL_NO_MIRROR are copier verdicts. LAYER1_NO_LEADER_FILL is a
# DIFFERENT alarm: Ralph never reached NinjaTrader, so the copier was never
# exercised and no copier claim may be made. Conflating them is how a monitor
# stops being trusted (#1268).
VERDICT_PASS = "PASS"
VERDICT_FAIL_NO_MIRROR = "FAIL_NO_MIRROR"
VERDICT_FAIL_PARITY = "FAIL_MIRROR_PARITY"
# #2200: the follower leg reached the broker and was REJECTED (e.g. Rithmic RMS
# "Product code not permissioned"). The copier did its job; the operator must
# look at entitlement, not the copier tab.
VERDICT_FAIL_FOLLOWER_REJECTED = "FAIL_FOLLOWER_REJECTED"
VERDICT_LAYER1 = "LAYER1_NO_LEADER_FILL"
VERDICT_LAYER1_UNOBSERVED = "LAYER1_NO_LEADER_FILL_OBSERVED"
VERDICT_SKIP = "SKIP"
VERDICT_SKIP_NO_ROUTE = "SKIP_NO_COPIER_ROUTE"
VERDICT_SKIP_ROUTE_UNKNOWN = "SKIP_ROUTE_UNVERIFIABLE"
VERDICT_ERROR = "ERROR"

ROUTE_ARMED = "armed"
ROUTE_NO_TAB = "no_tab"
ROUTE_FOLLOWER_OFF = "follower_off"

# Goat deducts profit on holds under 2 minutes, and Lucid prohibits
# HFT/microscalping. On an otherwise-idle account the canary could be ~100% of
# activity, so the floor is a rule-compliance boundary, not a tuning knob.
HOLD_FLOOR_SECONDS = 120
_DEFAULT_HOLD_SECONDS = 150

CANARY_MIRROR_CLASSIFICATION = "copy_path_canary_mirror"
_MAX_TAGGABLE_MIRROR_FILLS = 4
# A canary round trip is exactly TWO follower legs — the mirrored entry and the
# mirrored exit. The old cap was derived from the leader fill count sampled at
# entry-poll time, which is 1 by construction (the exit fill has not happened
# yet), so every completed run exceeded its own cap and tagged nothing. Four
# consecutive runs (2026-08-05/06/07/10) logged "refused to tag 2 follower rows
# ... expected <= 1" before this was fixed (#1538).
_CANARY_ROUND_TRIP_LEGS = 2
# The incident's lag was reconciler lag, not fill lag: its webhook rows arrived
# 60ms and 43ms after execution. Once detection does not wait on classification,
# these 30s/60s windows are ample.
_DEFAULT_MIRROR_WAIT_SECONDS = 60
_DEFAULT_LEADER_WAIT_SECONDS = 30
_DEFAULT_FLAT_SETTLE_SECONDS = 30
_DEFAULT_MARGIN_SECONDS = 120
# The exit webhook row lands ~1s after execution (measured 43-60ms on the
# 2026-08-10 incident rows); 15s is generous without stretching the run.
_DEFAULT_EXPOSURE_SETTLE_SECONDS = 15
_POLL_INTERVAL_SECONDS = 3

# Everything must be flat and reconciled before the 13:30 UTC session open.
COMPLETION_DEADLINE_UTC = time(13, 30)

# --- Ownership lease (#1538) ---------------------------------------------
# The executor's position reconciler flattens any broker position it cannot
# explain from live_strategies/live_positions state. A canary hold is exactly
# that shape, so on 2026-08-10 the reconciler flattened a canary GC position
# 53s into its 150s hold — mirroring the close onto the funded follower — and
# paged a strategy-attributed mismatch for a seat that had not traded.
#
# The lease is the shared ownership protocol. It is deliberately SMALL: one row,
# keyed by the exact (account, symbol root) the reconciler compares against, with
# a hard expiry. Everything about it fails closed — an absent, released, expired,
# malformed or mismatched lease leaves orphan flattening exactly as it was.
LEASE_MAX_SECONDS = 600
# Post-entry work the lease must still cover: leader-fill poll + mirror poll +
# two flatten/verify settle rounds, plus slack for CrossTrade round trips.
_LEASE_OVERHEAD_SECONDS = 120

_ACTIVE_FOLLOWER_STATUSES = ("eval", "eval_passed", "pa_pending", "pa_active", "funded")
# Measured reconciler lag, 2026-07-28..08-04: matched_position 0.08s–5m11s
# (median 32.4s), matched_order 0.46s–1m05s (37.7s), mirror 0.65s–1m04s
# (35.2s), and pre_session_test 5m01s–6m03s (5m23s). Classification is NULL
# at webhook insert and later reconciled. Canary Sim-master fills before 13:30
# UTC are always pre_session_test, so an allowlist can never detect them.
# Keep this subtractive: an allowlist silently drops classes added later.
LEADER_EXCLUDED_CLASSIFICATIONS: tuple[str, ...] = ("mirror",)
# Still empty, but the argument that makes it safe CHANGED with #1428. It used to
# rest on assert_instrument_disjoint() — no live seat traded the probe symbol, so
# any follower fill on it was necessarily ours. That gate is gone (it forbade
# exactly the routed instruments). What holds now: the follower is a prop account
# whose ONLY inbound flow is the copier mirroring this leader; the leader is a Sim
# master the executor does not trade before the 13:30 UTC open; has_open_canary_
# position() requires a clean start; and the window opens at THIS run's start.
MIRROR_EXCLUDED_CLASSIFICATIONS: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pair:
    """One mapped leader -> follower copy relationship."""
    leader: str          # COALESCE(broker_account_name, name) — the nt_executions key
    follower: str
    firm: str
    sim_account_id: int
    instrument_root: str
    point_value: float
    tick_value: float
    slippage_pessimistic_ticks: float


@dataclass(frozen=True)
class RoundTripReceipt:
    """Execution-window cash flow for the canary's known Buy-then-flatten route."""

    entry_quantity: float
    exit_quantity: float
    realized_pnl: float
    fills: int


@dataclass(frozen=True)
class CanaryOutcome:
    verdict: str
    reason: str
    pair: Optional[Pair] = None
    instrument: Optional[str] = None
    leader_fills: int = 0
    mirror_fills: int = 0
    held_seconds: int = 0
    flat_verified: bool = False
    orders_placed: int = 0
    mirror_fills_tagged: int = 0
    tagging_note: str = ""
    # #1538: `held_seconds` is the script's own wall clock — on 2026-08-10 it
    # reported 150s for a position the broker actually held for 53s, because the
    # executor had already flattened it. These three come from the leader's
    # nt_executions rows, so they describe what the BROKER did, not what the
    # script slept through.
    broker_entry_at: Optional[str] = None
    broker_exit_at: Optional[str] = None
    broker_exposure_seconds: Optional[float] = None
    exposure_note: str = ""
    lease_run_id: str = ""
    leader_entry_quantity: Optional[float] = None
    leader_exit_quantity: Optional[float] = None
    mirror_entry_quantity: Optional[float] = None
    mirror_exit_quantity: Optional[float] = None
    leader_realized_pnl: Optional[float] = None
    mirror_realized_pnl: Optional[float] = None
    pnl_divergence: Optional[float] = None
    pnl_tolerance: Optional[float] = None
    parity_verified: bool = False
    # #1875: this run was a supervised --recovery-after-open recovery, which
    # bypassed the 13:30 UTC deadline only after the live-position and
    # working-order guards passed. The wrapper/timer can never set this.
    recovery_after_open: bool = False


def _to_aware_utc(value: datetime) -> datetime:
    """Treat defensive naive database timestamps as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def base_symbol(nt_instrument: str) -> str:
    """'MES SEP26' -> 'MES'.

    nt_executions stores the resolved contract (`MES SEP26`) while the webhook
    takes `MES 09-26`. Only the base symbol is stable across both, so every
    match in this module keys on it.
    """
    return nt_instrument.split(" ", 1)[0].strip().upper()


# --- Pure selection & gating ---------------------------------------------

def select_pair_for_date(pairs: Sequence[Pair], day: date) -> Pair:
    """Deterministic round-robin: the same date always selects the same pair.

    Sorting by the complete route makes the rotation independent of database row
    order, including a leader that trades more than one instrument.
    """
    if not pairs:
        raise ValueError("no mapped leader/follower pairs available")
    ordered = sorted(pairs, key=lambda p: (p.leader, p.follower, p.instrument_root))
    return ordered[day.toordinal() % len(ordered)]


def resolve_hold_seconds(requested: Optional[int]) -> int:
    """Clamp-by-refusal: below the floor is a rule violation, not a preference."""
    hold = _DEFAULT_HOLD_SECONDS if requested is None else requested
    if hold < HOLD_FLOOR_SECONDS:
        raise ValueError(
            f"hold of {hold}s is below the {HOLD_FLOOR_SECONDS}s floor "
            "(Goat deducts profit on sub-2-minute holds; Lucid prohibits microscalping)"
        )
    return hold


def resolve_lease_seconds(
    hold_seconds: int, leader_wait_seconds: int, mirror_wait_seconds: int,
) -> int:
    """Bound the ownership lease to the run it is meant to cover (#1538).

    Two rules, and they point the same way:

      * the lease may never exceed `LEASE_MAX_SECONDS`, because a lease that
        outlives its run suppresses real orphan remediation;
      * it must still cover the whole hold, because a lease that expires
        mid-hold hands the position back to the reconciler and re-creates the
        2026-08-10 collision for the tail of the run.

    A hold too long to satisfy both is a configuration that cannot be run
    safely, so it is refused here — loudly, before any order — rather than
    quietly half-covered. Such a hold is already unrunnable anyway: the wrapper
    kills the canary at its 420s budget.

    The database enforces its own 15-minute ceiling independently. This is the
    polite bound; the CHECK constraint is the one that cannot be regressed.
    """
    if hold_seconds <= 0:
        raise ValueError("copy-path-canary lease needs a positive hold")
    if hold_seconds > LEASE_MAX_SECONDS:
        raise ValueError(
            f"hold of {hold_seconds}s cannot be covered by an ownership lease bounded at "
            f"{LEASE_MAX_SECONDS}s — refusing to trade a position the lease would outlive"
        )
    needed = hold_seconds + leader_wait_seconds + mirror_wait_seconds + _LEASE_OVERHEAD_SECONDS
    return max(hold_seconds, min(LEASE_MAX_SECONDS, needed))


def copier_route_status(
    tabs: Sequence[CopierTab], master: str, follower: str, symbol: str,
    recent_contract: Optional[str] = None,
) -> tuple[str, str]:
    """Return the armed state for one exact copier route without performing I/O.

    `recent_contract` is the master's most recently traded contract for this root
    (e.g. 'MYM SEP26'). Matching on the ROOT alone is not sufficient: the order
    goes out as `<root>.v.0`, which CrossTrade resolves to the front month, while
    a copier tab is pinned to a literal contract. A tab left on a rolled-off month
    routes nothing, and without this check the canary would place a real order and
    then page FAIL_NO_MIRROR — blaming the copy path for what is contract drift.
    That is exactly the attribution error #1428 exists to remove, so drift is its
    own detail on ROUTE_NO_TAB, never a copier verdict. Passing None skips the
    comparison (no observed contract to compare against).
    """
    matches = [
        tab for tab in tabs
        if normalize_account(tab.master) == normalize_account(master)
        and symbol_root_from_copier_instrument(tab.instrument) == symbol.upper()
    ]
    detail = f"master={master} symbol={symbol.upper()} follower={follower}"
    if not matches:
        return ROUTE_NO_TAB, f"{detail}: no matching copier tab"
    if recent_contract and recent_contract.strip():
        if not any(_same_contract(tab.instrument, recent_contract) for tab in matches):
            return ROUTE_NO_TAB, (
                f"{detail}: copier tab is on {matches[0].instrument!r} but the master last "
                f"traded {recent_contract!r} — contract-month drift, not a copier failure"
            )
    if any(item.account == follower and item.on for tab in matches for item in tab.followers):
        return ROUTE_ARMED, f"{detail}: copier route armed"
    return ROUTE_FOLLOWER_OFF, f"{detail}: matching copier tab has follower off or absent"


def latest_contract_for(db: object, account: str, symbol: str) -> Optional[str]:
    """The account's most recent nt_executions contract for this root, or None.

    None on a first-ever probe is correct: with nothing observed there is no drift
    claim to make, and refusing on absence would gate the canary on trade history
    it may legitimately not have yet.
    """
    row = db.execute(_text("""
        SELECT instrument
          FROM nt_executions
         WHERE account = :account
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
           AND nt_time >= NOW() - INTERVAL '30 days'
         ORDER BY nt_time DESC
         LIMIT 1
    """), {"account": account, "symbol": symbol.upper()}).fetchone()
    if row is None:
        return None
    value = _row_value(row, "instrument")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("copy-path-canary read a blank recent contract")
    return value.strip()


def read_copier_tabs(nt_host: str = "nt-windows") -> list[CopierTab]:
    """Read and parse the live workspace; an unreadable route is never assumed armed."""
    command = [
        "ssh", nt_host,
        "Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'",
    ]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"SSH fetch from {nt_host} failed: {exc}") from exc
    return parse_copier_tabs(result.stdout)


def completion_deadline_for(now_utc: datetime) -> datetime:
    """The 13:30 UTC boundary on the same UTC day as `now_utc`."""
    now = _to_aware_utc(now_utc)
    return datetime.combine(now.date(), COMPLETION_DEADLINE_UTC, tzinfo=timezone.utc)


def fits_completion_deadline(
    now_utc: datetime, hold_seconds: int, margin_seconds: int = _DEFAULT_MARGIN_SECONDS
) -> bool:
    """True when entry + hold + margin still lands before the session open."""
    now = _to_aware_utc(now_utc)
    finish = now + timedelta(seconds=hold_seconds + margin_seconds)
    return finish <= completion_deadline_for(now)


def classify_verdict(
    leader_fills: int, mirror_fills: int, follower_reject: Optional[str] = None,
) -> str:
    """No leader fill is a Layer-1 failure and never a copier verdict.

    With no mirror fill, an observed broker reject on the follower leg (#2200)
    is FAIL_FOLLOWER_REJECTED rather than FAIL_NO_MIRROR.
    """
    if leader_fills <= 0:
        return VERDICT_LAYER1
    if mirror_fills > 0:
        return VERDICT_PASS
    return VERDICT_FAIL_FOLLOWER_REJECTED if follower_reject else VERDICT_FAIL_NO_MIRROR


def follower_reject_reason(
    db: object, follower: str, symbol: str, since: datetime,
) -> Optional[str]:
    """The follower's most recent broker reject for this root since `since`, else None.

    Reads the authoritative NT order-event feed (``nt_order_events``). A reject row
    with no native text still counts — the order was refused — and says so.
    """
    row = db.execute(_text("""
        SELECT native_reason, order_state
          FROM nt_order_events
         WHERE account = :account
           AND UPPER(SPLIT_PART(BTRIM(instrument), ' ', 1)) = :symbol
           AND order_state IN ('Rejected', 'Reject')
           AND nt_time >= :since
         ORDER BY nt_time DESC, id DESC
         LIMIT 1
    """), {"account": follower, "symbol": symbol.upper(), "since": since}).fetchone()
    if row is None:
        return None
    native = _row_value(row, "native_reason")
    if isinstance(native, str) and native.strip():
        return native.strip()
    return f"order {_row_value(row, 'order_state')} (no native reason recorded)"


def _follower_rejected_reason(pair: "Pair", native: str) -> str:
    known = is_known_rejection_error(native, firm=pair.firm) or is_known_rejection_error(native)
    kind = "known broker reject" if known else "unclassified broker reject"
    return (
        f"leader filled but {pair.follower} ({pair.firm}) order was REJECTED by the broker — "
        f"{kind}; check account entitlement, not the copier: reason={native}"
    )


def assess_roundtrip_parity(
    leader: RoundTripReceipt,
    mirror: RoundTripReceipt,
    expected_quantity: float,
    pnl_tolerance: float,
    direct_follower_flatten: bool = False,
) -> tuple[bool, str]:
    """Prove every source/follower leg and bounded final realized-P&L parity.

    Final flatness alone is insufficient: on 2026-08-24 the follower entered two
    GC contracts, recorded only one copier exit, and was later flat.  Requiring
    exact entry/exit quantities catches that shape.  The P&L comparison allows
    only the instrument's configured round-trip slippage budget.
    """
    quantities = (
        leader.entry_quantity, leader.exit_quantity,
        mirror.entry_quantity, mirror.exit_quantity,
    )
    if any(not math.isfinite(value) or value < 0 for value in quantities):
        return False, "round-trip receipt contains invalid quantities"
    if any(abs(value - expected_quantity) > 1e-9 for value in quantities):
        return False, (
            "round-trip quantity mismatch: "
            f"leader entry/exit={leader.entry_quantity:g}/{leader.exit_quantity:g}, "
            f"mirror entry/exit={mirror.entry_quantity:g}/{mirror.exit_quantity:g}, "
            f"expected={expected_quantity:g}"
        )
    if direct_follower_flatten:
        return False, "copier exit unproven: canary had to flatten the follower directly"
    divergence = abs(leader.realized_pnl - mirror.realized_pnl)
    if not math.isfinite(divergence) or divergence > pnl_tolerance + 1e-9:
        return False, (
            f"realized P&L divergence ${divergence:.2f} exceeds "
            f"round-trip tolerance ${pnl_tolerance:.2f}"
        )
    return True, (
        f"all entry/exit quantities matched and realized P&L divergence "
        f"${divergence:.2f} <= ${pnl_tolerance:.2f}"
    )


# --- Database layer (lazily imported so the pure half tests bare) ---------

def _text(sql: str) -> object:
    from sqlalchemy import text
    return text(sql)


def _get_db() -> object:
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
    from src.database.connection import get_db
    return get_db()


def _row_value(row: object, field: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"copy-path-canary query returned malformed row: missing {field}")
    return mapping[field]


def load_pairs(db: object) -> list[Pair]:
    """Mapped leader/follower pairs that carry at least one enabled live seat.

    The leader key is COALESCE(broker_account_name, name): matching on `name`
    alone reads zero fills for accounts whose broker name differs (e.g.
    SimCT-Apex-3 / SimCT-Apex3) and would silently exclude them forever.
    """
    statuses = ", ".join(f"'{s}'" for s in _ACTIVE_FOLLOWER_STATUSES)
    rows = db.execute(_text(f"""
        SELECT DISTINCT
               COALESCE(sa.broker_account_name, sa.name) AS leader,
               pfa.account_name AS follower,
               COALESCE(pfa.firm, 'unknown') AS firm,
               pfa.sim_account_id AS sim_account_id,
               i.symbol AS instrument,
               i.point_value AS point_value,
               i.tick_value AS tick_value,
               i.slippage_pessimistic_ticks AS slippage_pessimistic_ticks
          FROM live_strategies ls
          JOIN sim_accounts sa ON sa.id = ls.sim_account_id
          JOIN prop_farm_accounts pfa ON pfa.sim_account_id = sa.id
          JOIN winners w ON w.id = ls.winner_id
          JOIN instruments i ON i.id = w.instrument_id
         WHERE ls.is_enabled = TRUE
           AND ls.role = 'live'
           AND pfa.status IN ({statuses})
           AND pfa.account_name IS NOT NULL
           AND pfa.account_name <> ''
         ORDER BY leader
    """)).fetchall()
    pairs = []
    for row in rows:
        leader = _row_value(row, "leader")
        follower = _row_value(row, "follower")
        firm = _row_value(row, "firm")
        sim_account_id = _row_value(row, "sim_account_id")
        instrument = _row_value(row, "instrument")
        try:
            point_value = float(_row_value(row, "point_value"))
            tick_value = float(_row_value(row, "tick_value"))
            slippage_ticks = float(_row_value(row, "slippage_pessimistic_ticks"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("copy-path-canary read invalid instrument P&L config") from exc
        if not isinstance(leader, str) or not leader:
            raise RuntimeError("copy-path-canary read a blank leader name")
        if not isinstance(follower, str) or not follower:
            raise RuntimeError("copy-path-canary read a blank follower name")
        if not isinstance(sim_account_id, int) or isinstance(sim_account_id, bool):
            raise RuntimeError("copy-path-canary read an invalid sim_account_id")
        if not isinstance(instrument, str) or not instrument.strip():
            raise RuntimeError("copy-path-canary read a blank instrument symbol")
        if not all(math.isfinite(v) and v > 0 for v in (point_value, tick_value, slippage_ticks)):
            raise RuntimeError("copy-path-canary requires positive finite instrument P&L config")
        pairs.append(Pair(
            leader, follower, str(firm), sim_account_id,
            base_symbol(instrument).split(".", 1)[0].upper(),
            point_value, tick_value, slippage_ticks,
        ))
    return pairs


def follower_is_active(db: object, follower: str) -> bool:
    """Never trade a blown/closed account, whatever the pair table said."""
    statuses = ", ".join(f"'{s}'" for s in _ACTIVE_FOLLOWER_STATUSES)
    row = db.execute(_text(f"""
        SELECT EXISTS(
            SELECT 1 FROM prop_farm_accounts
             WHERE account_name = :follower AND status IN ({statuses})
        ) AS active
    """), {"follower": follower}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary follower-status query returned no row")
    value = _row_value(row, "active")
    if not isinstance(value, bool):
        raise RuntimeError("copy-path-canary returned invalid follower status")
    return value


def has_open_canary_position(db: object, sim_account_id: int, symbol: str) -> bool:
    """An open position on the canary instrument means a prior run left state."""
    row = db.execute(_text("""
        SELECT EXISTS(
            SELECT 1
              FROM live_positions lp
              JOIN live_strategies ls ON ls.id = lp.live_strategy_id
              JOIN winners w ON w.id = ls.winner_id
              JOIN instruments i ON i.id = w.instrument_id
             WHERE ls.sim_account_id = :sim_account_id
               AND lp.closed_at IS NULL
               AND UPPER(SPLIT_PART(i.symbol, '.', 1)) = :symbol
        ) AS has_open
    """), {"sim_account_id": sim_account_id, "symbol": symbol.upper()}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary open-position query returned no row")
    value = _row_value(row, "has_open")
    if not isinstance(value, bool):
        raise RuntimeError("copy-path-canary returned invalid open-position flag")
    return value


# The recovery guards must match live_positions.contract_symbol / live_orders.
# contract_symbol, whatever the executor wrote, root-normalized: bare root
# ("NQ"), the Tradovate glued name ("NQH6", "MESM6"), or the instrument_id
# fallback ("NQ.v.0"). This mirrors instrument_root() in
# engine/src/live/_flatten_recovery.py (#898): strip a ".v.0" suffix, take the
# first whitespace token, strip a trailing month-code/abbrev + 1-4 digit year
# IFF that leaves a non-empty root. Verified against the live DB (issue #1875):
# every distinct contract_symbol in live_positions reduces to its expected root.
_CONTRACT_ROOT_SQL = (
    "UPPER(REGEXP_REPLACE("
    "REPLACE(SPLIT_PART({column}, ' ', 1), '.v.0', ''),"
    " '^(.+?)(?:[FGHJKMNQUVXZ]|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[0-9]{{1,4}}$',"
    " '\\1'))"
)


def _contract_root_of(column: str) -> str:
    return _CONTRACT_ROOT_SQL.format(column=column)


def _exc_text(exc: BaseException) -> str:
    """Bound exception text before it reaches a refusal → SUMMARY → Telegram.

    CT errors carry response bodies, SQLAlchemy/httpx errors can carry
    hostnames and internal URLs; all of it otherwise lands unescaped in the
    run log and operator pages. Collapse whitespace, cap at 200 chars —
    long enough to keep the diagnostic, short enough to stay a one-line page.
    """
    return " ".join(str(exc).split())[:200]


async def _recovery_broker_guards_clear(pair: Pair, instrument_id: str) -> Optional[str]:
    """Broker-side recovery guards: CrossTrade /positions and /orders must be clear
    on BOTH legs — leader AND follower.

    Replicates clear_orphan.broker_position_for / broker_working_orders_for
    (engine/src/live/clear_orphan.py) — that module is NOT imported here because
    its top level has side effects (logging.basicConfig) and eager engine
    imports, and this script deliberately keeps the engine layer lazy. The two
    matchers ARE imported (lazily) from src.live._flatten_recovery, which
    clear_orphan itself uses, so root-matching cannot drift.

    The follower leg is not optional (#1875): after 13:30 the canary symbol is
    the live seat's real instrument on the prop follower, and a leader-flat /
    follower-open state (copier lag, second armed master, leftover Globex size)
    must refuse — _flatten_and_verify's closeposition would clear ALL follower
    size on that instrument, not just the canary's 1-lot.

    A position or working order whose row carries no instrument key is
    unattributable and REFUSES: the shared matcher skips such rows by design
    (#1475, fail-open for its own symbol-matching purpose), but a row we
    cannot attribute to any instrument must never read as clear on this path.

    Fail-closed: any exception from any of the four reads is a refusal, never an
    assumption of flat (#1875).
    """
    from src.live._flatten_recovery import (
        instrument_matches,
        working_orders_with_remaining_qty,
    )

    base_symbol = instrument_id.split(".")[0]
    trader = _build_trader()
    try:
        for account, unverifiable_suffix in (
            (pair.leader, ""),
            (pair.follower, f" for follower {pair.follower}"),
        ):
            try:
                positions = await trader.get_positions(
                    account_name=account, raise_on_degraded=True,
                )
            except Exception as exc:
                return f"broker position unverifiable{unverifiable_suffix}: {_exc_text(exc)}"
            # /positions is qty-filtered upstream (clear_orphan.py relies on the
            # same contract), so ANY root-matching row is an open position. A row
            # with no instrument key is unattributable and REFUSES: a qty>0
            # position we cannot match to a symbol must never read as flat
            # (#1875 security review — same shape as the orders guard below).
            for position in positions:
                try:
                    position_instrument = getattr(position, "instrument", "") or ""
                except AttributeError:
                    position_instrument = ""
                if not position_instrument.strip():
                    return (
                        "broker position unverifiable: open position on "
                        f"{account} has no instrument key"
                    )
                if instrument_matches(position_instrument, base_symbol):
                    return f"open broker position on {account} {instrument_id}"
            try:
                orders = await trader.get_orders(
                    account_name=account, raise_on_degraded=True,
                )
            except Exception as exc:
                return f"broker orders unverifiable{unverifiable_suffix}: {_exc_text(exc)}"
            for order in orders:
                try:
                    order_instrument = order.get("instrument", "") or ""
                except AttributeError:
                    order_instrument = ""
                if not order_instrument.strip():
                    return (
                        "broker orders unverifiable: working order on "
                        f"{account} has no instrument key"
                    )
            if working_orders_with_remaining_qty(orders, base_symbol):
                return f"working broker orders on {account} {instrument_id}"
        return None
    finally:
        await trader.client.close()


def recovery_refusal_reason(
    db: object, pair: Pair, symbol: str, instrument_id: str,
) -> Optional[str]:
    """All-clear returns None; any trip returns a refusal reason. Fail-closed: an
    unverifiable broker check is a refusal, never an assumption of flat.

    Runs only on the supervised --recovery-after-open path (#1875), which
    deliberately trades AFTER the 13:30 UTC open. The executor's mid-signal
    state is in-memory and not durably observable from a separate process; the
    open-position, working-order and mid-signal guards below are the durable
    boundary a supervised recovery can actually prove (issue #1875).

    The mid-signal check is the DURABLE PROXY for that in-memory state: a live
    strategy whose last_signal_time is inside 15 minutes may be between signal
    and entry, and its entry→flatten cycle would be mirrored onto live prop
    size. 15 minutes covers the whole signal→entry→flatten cycle; much longer
    would refuse every active seat for the entire session.
    """
    symbol = symbol.upper()
    # (a) Defensive re-check. run() gates on this before the deadline gate too;
    # keeping both closes the race where a position lands between the two reads.
    if has_open_canary_position(db, pair.sim_account_id, symbol):
        return f"open live position on {pair.leader} {symbol} (canary position gate)"
    # (b) ANY open live_positions row carried on the leader identity, whatever
    # strategy owns it. effective_account is COALESCE'd to the leader string in
    # _create_position, so the bound param is exactly the account the broker knows.
    try:
        row = db.execute(_text(f"""
            SELECT EXISTS(
                SELECT 1
                  FROM live_positions lp
                 WHERE lp.closed_at IS NULL
                   AND lp.effective_account = :leader
                   AND {_contract_root_of('lp.contract_symbol')} = :symbol
            ) AS has_open
        """), {"leader": pair.leader, "symbol": symbol}).fetchone()
        value = _row_value(row, "has_open")
        if not isinstance(value, bool):
            raise RuntimeError("copy-path-canary returned invalid open-position flag")
    except Exception as exc:
        return f"live position state unverifiable: {_exc_text(exc)}"
    if value:
        return f"open live position on {pair.leader} {symbol} (effective_account)"
    # (c) In-flight live_orders on any strategy of this sim account. Deliberately
    # WITHOUT 'Filled': a filled row is a position, covered by (a)/(b), not a
    # working order. (Status set per executor.py's in-flight vocabulary.)
    try:
        row = db.execute(_text(f"""
            SELECT EXISTS(
                SELECT 1
                  FROM live_orders lo
                  JOIN live_strategies ls ON ls.id = lo.live_strategy_id
                 WHERE ls.sim_account_id = :sim_account_id
                   AND lo.status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')
                   AND {_contract_root_of('lo.contract_symbol')} = :symbol
            ) AS has_working
        """), {"sim_account_id": pair.sim_account_id, "symbol": symbol}).fetchone()
        value = _row_value(row, "has_working")
        if not isinstance(value, bool):
            raise RuntimeError("copy-path-canary returned invalid working-order flag")
    except Exception as exc:
        return f"working live_orders state unverifiable: {_exc_text(exc)}"
    if value:
        return f"working live_orders on {pair.leader} {symbol}"
    # (d) Mid-signal durable proxy: an enabled live strategy of this sim account
    # that signalled within 15 minutes may be between signal and entry — its
    # entry would be followed by a closeposition that mirrors onto live prop
    # size once the canary's own hold is running. Durable, DB-visible stand-in
    # for the executor's in-memory mid-signal state (#1875).
    try:
        row = db.execute(_text("""
            SELECT last_signal_time
              FROM live_strategies
             WHERE sim_account_id = :sim_account_id
               AND is_enabled
               AND last_signal_time >= NOW() - INTERVAL '15 minutes'
             ORDER BY last_signal_time DESC
             LIMIT 1
        """), {"sim_account_id": pair.sim_account_id}).fetchone()
        if row is not None:
            value = _row_value(row, "last_signal_time")
            return f"live strategy mid-signal on {pair.leader} (last_signal_time {value})"
    except Exception as exc:
        return f"live strategy state unverifiable: {_exc_text(exc)}"
    # (e)/(f) Broker-side truth on BOTH legs, each read fail-closed inside the
    # helper.
    return asyncio.run(_recovery_broker_guards_clear(pair, instrument_id))


def acquire_canary_lease(
    db: object, run_id: str, account: str, symbol: str, lease_seconds: int,
) -> str:
    """Register bounded ownership of the position this run is about to open.

    Called BEFORE the entry order, never after: a lease taken after the fill
    leaves exactly the window #1538 is about to close.

    `db.commit()` is load-bearing and NOT redundant. `get_db()` commits only when
    its context manager exits, and this script holds ONE session open for the
    whole run — so without an explicit commit the lease row would stay invisible
    to the executor's separate session for the entire canary hold, i.e. for
    precisely the period it exists to cover.
    """
    if not run_id or not account or not symbol:
        raise ValueError("copy-path-canary lease needs run_id, account and symbol")
    if lease_seconds <= 0 or lease_seconds > LEASE_MAX_SECONDS:
        raise ValueError(
            f"copy-path-canary lease of {lease_seconds}s is outside (0, {LEASE_MAX_SECONDS}]"
        )
    db.execute(_text("""
        INSERT INTO copy_path_canary_leases (run_id, account, symbol_root, expires_at)
        VALUES (:run_id, :account, :symbol, NOW() + make_interval(secs => :secs))
    """), {
        "run_id": run_id, "account": account,
        "symbol": symbol.upper(), "secs": lease_seconds,
    })
    db.commit()
    return run_id


def release_canary_lease(db: object, run_id: str, note: str) -> None:
    """Hand ownership back to orphan reconciliation.

    Released on EVERY exit path once flatten-and-verify has run — including the
    could-not-verify-flat path. Holding the lease open on a position we failed to
    close would suppress the only automatic remediation that position has, which
    is strictly worse than the bounded double-handling a release can cause. The
    release note records which of the two happened.
    """
    if not run_id:
        return
    db.execute(_text("""
        UPDATE copy_path_canary_leases
           SET released_at = COALESCE(released_at, NOW()),
               release_note = :note
         WHERE run_id = :run_id
    """), {"run_id": run_id, "note": note[:500]})
    db.commit()


def leader_fill_window(
    db: object, account: str, excluded: Sequence[str], symbol: str, since: datetime,
) -> tuple[Optional[datetime], Optional[datetime], int]:
    """First fill, last fill and count for this run's leader rows.

    The broker's own record of when exposure started and ended. Returning
    (None, None, 0) means "nothing observed" — never "zero exposure".
    """
    classification_predicate = ""
    if excluded:
        classification_predicate = (
            "\n           AND (classification IS NULL OR classification NOT IN "
            f"({_quoted_literals(excluded)}))"
        )
    row = db.execute(_text(f"""
        SELECT MIN(nt_time) AS first_fill,
               MAX(nt_time) AS last_fill,
               COUNT(*)::integer AS fills
          FROM nt_executions
         WHERE account = :account{classification_predicate}
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
           AND nt_time >= :since
    """), {"account": account, "symbol": symbol.upper(), "since": since}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary fill-window query returned no row")
    fills = _row_value(row, "fills")
    if not isinstance(fills, int) or isinstance(fills, bool) or fills < 0:
        raise RuntimeError("copy-path-canary returned an invalid fill-window count")
    if fills == 0:
        return None, None, 0
    first = _row_value(row, "first_fill")
    last = _row_value(row, "last_fill")
    if not isinstance(first, datetime) or not isinstance(last, datetime):
        raise RuntimeError("copy-path-canary returned an invalid fill-window timestamp")
    return _to_aware_utc(first), _to_aware_utc(last), fills


def _quoted_literals(values: Sequence[str]) -> str:
    """Quote internal SQL literals, refusing values that could escape them."""
    if any("'" in value for value in values):
        raise ValueError("copy-path-canary classification literal contains a single quote")
    return ", ".join(f"'{value}'" for value in values)


def count_fills(
    db: object, account: str, excluded: Sequence[str], symbol: str, since: datetime
) -> int:
    """Count webhook-written fills, excluding only the other leg's rows."""
    classification_predicate = ""
    if excluded:
        classification_predicate = (
            "\n           AND (classification IS NULL OR classification NOT IN "
            f"({_quoted_literals(excluded)}))"
        )
    row = db.execute(_text(f"""
        SELECT COUNT(*)::integer AS fills
          FROM nt_executions
         WHERE account = :account{classification_predicate}
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
           AND nt_time >= :since
    """), {"account": account, "symbol": symbol.upper(), "since": since}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary fill-count query returned no row")
    value = _row_value(row, "fills")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError("copy-path-canary returned an invalid fill count")
    return value


def roundtrip_receipt(
    db: object, account: str, symbol: str, since: datetime, point_value: float,
) -> RoundTripReceipt:
    """Reconstruct the canary's Buy/flatten quantities and realized cash flow."""
    row = db.execute(_text("""
        SELECT COALESCE(SUM(CASE WHEN LOWER(side) IN ('long','buy')
                                 THEN quantity ELSE 0 END), 0) AS entry_quantity,
               COALESCE(SUM(CASE WHEN LOWER(side) IN ('short','sell')
                                 THEN quantity ELSE 0 END), 0) AS exit_quantity,
               COALESCE(SUM(CASE WHEN LOWER(side) IN ('long','buy')
                                 THEN -quantity * price
                                 WHEN LOWER(side) IN ('short','sell')
                                 THEN quantity * price ELSE 0 END), 0) AS cash_flow_points,
               COUNT(*)::integer AS fills,
               COUNT(*) FILTER (
                 WHERE LOWER(side) NOT IN ('long','buy','short','sell')
                    OR quantity IS NULL OR quantity <= 0 OR price IS NULL
               )::integer AS invalid_fills
          FROM nt_executions
         WHERE account = :account
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
           AND nt_time >= :since
    """), {"account": account, "symbol": symbol.upper(), "since": since}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary round-trip receipt query returned no row")
    try:
        entry = float(_row_value(row, "entry_quantity"))
        exit_qty = float(_row_value(row, "exit_quantity"))
        cash_flow = float(_row_value(row, "cash_flow_points"))
        fills = int(_row_value(row, "fills"))
        invalid = int(_row_value(row, "invalid_fills"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("copy-path-canary round-trip receipt was malformed") from exc
    if invalid or fills <= 0 or not all(math.isfinite(v) for v in (entry, exit_qty, cash_flow)):
        raise RuntimeError(
            f"copy-path-canary round-trip receipt unusable: fills={fills} invalid={invalid}"
        )
    return RoundTripReceipt(entry, exit_qty, cash_flow * point_value, fills)


async def _poll_for_roundtrip_receipts(
    db: object, pair: Pair, symbol: str, since: datetime,
    timeout_seconds: int = _DEFAULT_EXPOSURE_SETTLE_SECONDS,
) -> tuple[RoundTripReceipt, RoundTripReceipt]:
    """Wait for both exit webhooks; return the final receipts even if incomplete."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        leader = roundtrip_receipt(db, pair.leader, symbol, since, pair.point_value)
        mirror = roundtrip_receipt(db, pair.follower, symbol, since, pair.point_value)
        complete = all(
            abs(value - 1.0) <= 1e-9
            for value in (
                leader.entry_quantity, leader.exit_quantity,
                mirror.entry_quantity, mirror.exit_quantity,
            )
        )
        if complete or loop.time() >= deadline:
            return leader, mirror
        await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, max(deadline - loop.time(), 0.1)))


def tag_canary_mirror_fills(
    db: object, follower: str, symbol: str, since: datetime, until: datetime, max_rows: int,
) -> tuple[int, str]:
    """Re-stamp this bounded run's follower fills outside the audit's mirror predicate.

    This is what replaced assert_instrument_disjoint(). The old gate bought audit
    isolation by refusing every routed instrument — i.e. by never running. Now the
    canary trades the seat's real instrument and hides its OWN follower rows from
    `build_copy_trade_parity_records`, whose loader is an exact-match
    `classification = 'mirror'` (post_market_audit.py). A distinct literal is
    therefore excluded with zero change to money-path audit code.

    The exposure this closes is narrow but real: the canary must be flat by 13:30
    UTC, which is the RTH open, so a live position entering at 13:30:00 sits inside
    the audit's 120s/300s pairing window around a canary fill at 13:29:00.

    Bounded and fail-loud by design. Over the row cap it stamps NOTHING: silently
    re-classifying a genuine live mirror fill would hide it from the audit, which is
    strictly worse than the spurious F_COPY_TRADE_PNL_DIVERGENCE this prevents.
    """
    if max_rows < 0:
        raise ValueError("copy-path-canary max_rows must be non-negative")
    # Deliberately narrow. `matched_*` and `pre_session_test` are excluded so a row
    # the reconciler has attributed to real strategy flow can never be swept up.
    predicate = """
        account = :follower
        AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
        AND nt_time >= :since AND nt_time <= :until
        AND (classification IS NULL OR classification IN ('mirror', 'copy_path_canary_mirror'))
    """
    params = {"follower": follower, "symbol": symbol.upper(), "since": since, "until": until}
    row = db.execute(_text(f"SELECT COUNT(*)::integer AS fills FROM nt_executions WHERE {predicate}"), params).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary tagging count returned no row")
    count = _row_value(row, "fills")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise RuntimeError("copy-path-canary tagging count was invalid")
    if count == 0:
        return 0, ""
    if count > max_rows:
        return 0, (
            f"refused to tag {count} follower rows on {follower}/{symbol}, expected <= {max_rows} "
            "— left untagged rather than risk re-classifying a real mirror fill; today's "
            "copy-trade parity records for this account may carry a spurious divergence"
        )
    result = db.execute(_text(f"""
        UPDATE nt_executions
           SET classification = '{CANARY_MIRROR_CLASSIFICATION}',
               reconciled_at = COALESCE(reconciled_at, NOW())
         WHERE {predicate}
    """), params)
    affected = getattr(result, "rowcount", count)
    if not isinstance(affected, int) or affected < 0:
        affected = count
    return affected, ""


def net_fill_position(
    db: object, account: str, symbol: str, since: datetime
) -> Optional[int]:
    """Return the signed webhook net, or None when the netting cannot prove flat.

    None means "unusable evidence", NEVER "flat". Two cases return it, and both
    are fail-closed on the only path that can strand a real position:

      * an unrecognised `side` — the SQL's `ELSE 0` would silently fabricate a
        zero net, i.e. manufacture "flat" out of a row it could not read;
      * ZERO fill rows in the window — absence of fills is absence of evidence,
        not evidence of absence. A follower whose position poll says OPEN while
        its webhook rows have not landed yet would otherwise net 0 and be
        rescued as "flat", turning this cross-check into a fail-open bypass of
        the SYSTEM-CRITICAL page it exists to double-check.

    Only a window that actually contains fills AND nets to zero is proof.
    """
    row = db.execute(_text("""
        SELECT COALESCE(SUM(CASE WHEN LOWER(side) IN ('long','buy') THEN quantity
                                 WHEN LOWER(side) IN ('short','sell') THEN -quantity
                                 ELSE 0 END), 0)::integer AS net,
               COUNT(*)::integer AS fills,
               COUNT(*) FILTER (
                 WHERE LOWER(side) NOT IN ('long','buy','short','sell')
               )::integer AS unknown_sides
          FROM nt_executions
         WHERE account = :account
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = :symbol
           AND nt_time >= :since
    """), {"account": account, "symbol": symbol.upper(), "since": since}).fetchone()
    if row is None:
        raise RuntimeError("copy-path-canary netting query returned no row")
    net = _row_value(row, "net")
    fills = _row_value(row, "fills")
    unknown_sides = _row_value(row, "unknown_sides")
    if not isinstance(net, int) or isinstance(net, bool):
        raise RuntimeError("copy-path-canary returned an invalid fill net")
    if not isinstance(fills, int) or isinstance(fills, bool) or fills < 0:
        raise RuntimeError("copy-path-canary returned an invalid netting fill count")
    if not isinstance(unknown_sides, int) or isinstance(unknown_sides, bool) or unknown_sides < 0:
        raise RuntimeError("copy-path-canary returned an invalid unknown-side count")
    if unknown_sides > 0 or fills == 0:
        return None
    return net


# --- Execution ------------------------------------------------------------

def _tag_outcome(
    db: object, pair: Pair, symbol: str, started: datetime, outcome: CanaryOutcome,
    tag_guard: Optional[str] = None,
) -> CanaryOutcome:
    """Preserve the trading verdict when audit isolation itself cannot be proven.

    Three refusals guard the UPDATE, because the predicate has no per-row key back
    to this run — nt_executions carries no canary marker, so attribution rests on
    (follower, symbol root, window) plus these bounds:

      * `tag_guard` — the caller knows this follower's inbound flow on this symbol
        is not exclusively our leader (e.g. a second armed copier tab routes it),
        so no row in the window can be attributed to us.
      * no orders placed — nothing of ours can be in the window, so anything there
        belongs to someone else.
      * more follower rows than the leader's round trip can explain — the cap is
        two legs (mirrored entry + mirrored exit) per observed leader fill, so a
        surplus beyond that is foreign traffic and the whole set is unsafe.
        Before #1538 the cap was ONE leg per observed leader fill, and since the
        leader count is sampled at entry-poll time it is 1 by construction: every
        completed round trip therefore refused to tag its own two rows.

    Every refusal leaves rows UNTAGGED and says so. That direction is deliberate:
    an untagged canary fill costs one spurious F_COPY_TRADE_PNL_DIVERGENCE, while a
    wrongly-tagged real fill vanishes from the money-path audit and from #1371's
    unmatched-mirror alarm.
    """
    if tag_guard:
        return replace(outcome, mirror_fills_tagged=0, tagging_note=tag_guard)
    if outcome.orders_placed <= 0:
        return outcome
    try:
        tagged, note = tag_canary_mirror_fills(
            db, pair.follower, symbol, started, datetime.now(timezone.utc),
            min(
                _MAX_TAGGABLE_MIRROR_FILLS,
                _CANARY_ROUND_TRIP_LEGS * max(outcome.leader_fills, 1),
            ),
        )
    except Exception as exc:
        tagged, note = 0, f"tagging failed: {exc}"
    return replace(outcome, mirror_fills_tagged=tagged, tagging_note=note)


async def _measure_broker_exposure(
    db: object, outcome: CanaryOutcome, account: str, symbol: str, started: datetime,
    settle_seconds: int = _DEFAULT_EXPOSURE_SETTLE_SECONDS,
) -> CanaryOutcome:
    """Replace the slept-through hold with what the broker actually held (#1538).

    Webhook rows land ~1s after execution, so the exit leg is usually still in
    flight when the flatten returns; poll briefly for it rather than reporting a
    one-sided window. Anything we cannot observe is reported as unknown with a
    note — never silently as zero, and never by falling back to the sleep
    duration, which is the number that lied on 2026-08-10.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle_seconds
    first = last = None
    fills = 0
    while True:
        try:
            first, last, fills = leader_fill_window(
                db, account, LEADER_EXCLUDED_CLASSIFICATIONS, symbol, started,
            )
        except Exception as exc:
            return replace(outcome, exposure_note=f"exposure unmeasured: {exc}")
        if fills >= _CANARY_ROUND_TRIP_LEGS or loop.time() >= deadline:
            break
        await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, max(deadline - loop.time(), 0.1)))

    if fills == 0 or first is None or last is None:
        return replace(
            outcome, exposure_note="exposure unmeasured: no leader fills observed in window",
        )
    if fills < _CANARY_ROUND_TRIP_LEGS:
        # One leg only: the entry is on the record but the exit fill never
        # arrived within the settle budget. Report the entry and say plainly that
        # the exit is unknown — an open-ended exposure is the alarming case, so
        # it must not be rendered as a duration at all.
        return replace(
            outcome, broker_entry_at=first.isoformat(),
            exposure_note=(
                f"exposure open-ended: entry observed at {first.isoformat()} but no exit "
                f"fill landed within {settle_seconds}s"
            ),
        )
    return replace(
        outcome,
        broker_entry_at=first.isoformat(),
        broker_exit_at=last.isoformat(),
        broker_exposure_seconds=round((last - first).total_seconds(), 3),
    )


async def _poll_for_fills(
    db: object, account: str, excluded: Sequence[str], symbol: str,
    since: datetime, timeout_seconds: int,
) -> int:
    """Poll until a fill lands or the window closes; return the observed count."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        fills = count_fills(db, account, excluded, symbol, since)
        if fills > 0 or loop.time() >= deadline:
            return fills
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


async def _verify_flat(
    trader: object, accounts: Sequence[str], symbol: str,
    settle_seconds: int = _DEFAULT_FLAT_SETTLE_SECONDS,
) -> list[str]:
    """Return accounts still open after the CrossTrade position-settle budget.

    `raise_on_degraded=True` is load-bearing: a malformed/204 read must raise
    rather than normalise to [], or a degraded API would read as "confirmed
    flat" on the single most dangerous path in this script.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle_seconds
    while True:
        still_open = []
        for account in accounts:
            positions = await trader.get_positions(account_name=account, raise_on_degraded=True)
            for position in positions:
                if base_symbol(position.instrument) == symbol.upper() and position.net_pos != 0:
                    still_open.append(account)
                    break
        if not still_open or loop.time() >= deadline:
            return still_open
        await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, deadline - loop.time()))


async def _flatten_and_verify(
    trader: object, pair: Pair, instrument_id: str, symbol: str,
    db: object = None, since: Optional[datetime] = None,
    settle_seconds: int = _DEFAULT_FLAT_SETTLE_SECONDS,
) -> tuple[bool, str, int]:
    """Flatten the leader (the copier mirrors it), then prove BOTH legs flat.

    Runs on every exit path including exceptions and timeouts. An
    un-flattenable real position is SYSTEM-CRITICAL and must page loudly
    rather than be swallowed.
    """
    notes = []
    # Counted BEFORE the await: a flatten that raises may still have reached the
    # broker, and under-counting orders is how `orders_placed=1` was reported for
    # a run that had placed two (#1427).
    orders_placed = 1
    try:
        await trader.flatten_position(pair.leader, instrument_id)
    except Exception as exc:
        notes.append(f"leader flatten raised: {exc}")

    still_open = await _verify_flat(
        trader, [pair.leader, pair.follower], symbol, settle_seconds,
    )
    if pair.follower in still_open:
        # The copier normally mirrors the flatten; if it did not, try the
        # follower directly. It may not be in CrossTrade's place allowlist.
        orders_placed += 1
        try:
            await trader.flatten_position(pair.follower, instrument_id)
        except Exception as exc:
            notes.append(f"direct follower flatten raised: {exc}")
        still_open = await _verify_flat(
            trader, [pair.leader, pair.follower], symbol, settle_seconds,
        )

    # Second, independent surface. The 2026-08-04 incident's position poll raced
    # its own flatten fill and reported NOT FLAT while nt_executions already held
    # a Long+Short pair netting zero. Only a net that is BOTH usable and exactly
    # zero rescues an account — net_fill_position() returns None for "cannot
    # prove", so SYSTEM-CRITICAL still fires whenever either surface is unsure.
    if still_open and db is not None and since is not None:
        for account in list(still_open):
            net = net_fill_position(db, account, symbol, since)
            if net == 0:
                still_open.remove(account)
                notes.append(
                    f"{account} flat by nt_executions netting (net=0) despite position poll"
                )

    if still_open:
        return (
            False,
            f"POSITION NOT FLAT on {sorted(still_open)}; " + "; ".join(notes),
            orders_placed,
        )
    return True, "; ".join(notes), orders_placed


async def _finalize_outcome(
    db: object, pair: Pair, symbol: str, started: datetime,
    outcome: CanaryOutcome, tag_guard: Optional[str] = None,
) -> CanaryOutcome:
    """Measure real broker exposure, then apply audit tagging.

    Exposure reads the LEADER's rows and tagging rewrites the FOLLOWER's, so the
    two never interact; the ordering is only so the returned outcome carries both.
    A run with no observed leader fill has nothing to measure and skips the poll
    rather than burning its settle budget proving an absence it already knows.
    """
    if outcome.leader_fills > 0:
        outcome = await _measure_broker_exposure(db, outcome, pair.leader, symbol, started)
    else:
        outcome = replace(
            outcome, exposure_note="exposure unmeasured: no leader fill observed this run",
        )
    return _tag_outcome(db, pair, symbol, started, outcome=outcome, tag_guard=tag_guard)


async def execute_canary(
    db: object, trader: object, pair: Pair, instrument_id: str, symbol: str,
    hold_seconds: int, leader_wait_seconds: int, mirror_wait_seconds: int,
    now_utc: datetime, tag_guard: Optional[str] = None,
) -> CanaryOutcome:
    """Place one round-trip and classify it. Always leaves both legs flat."""
    started = _to_aware_utc(now_utc)
    orders_placed = 0
    try:
        orders_placed = 1
        result = await trader.place_order(
            account_name=pair.leader, instrument_id=instrument_id,
            action="Buy", order_type="MARKET", quantity=1,
        )
        if getattr(result, "error", None):
            raise RuntimeError(f"entry rejected: {result.error}")

        leader_fills = await _poll_for_fills(
            db, pair.leader, LEADER_EXCLUDED_CLASSIFICATIONS, symbol, started, leader_wait_seconds,
        )
        if leader_fills <= 0:
            # Layer 1 never completed — the copier was never exercised, so no
            # copier verdict may be claimed here.
            flat, note, flatten_orders = await _flatten_and_verify(
                trader, pair, instrument_id, symbol, db, started,
            )
            orders_placed += flatten_orders
            rechecked_fills = count_fills(
                db, pair.leader, LEADER_EXCLUDED_CLASSIFICATIONS, symbol, started,
            )
            if rechecked_fills > 0:
                return await _finalize_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
                    VERDICT_LAYER1_UNOBSERVED,
                    f"leader {pair.leader} fill was not observed within {leader_wait_seconds}s but "
                    f"{rechecked_fills} fill(s) are now present — detection lag, copier leg unproven this run"
                    + (f"; {note}" if note else ""),
                    pair, symbol, rechecked_fills, 0, 0, flat, orders_placed,
                ))
            return await _finalize_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
                VERDICT_LAYER1,
                f"leader {pair.leader} never filled within {leader_wait_seconds}s; {note}".strip("; "),
                pair, symbol, 0, 0, 0, flat, orders_placed,
            ))

        mirror_fills = await _poll_for_fills(
            db, pair.follower, MIRROR_EXCLUDED_CLASSIFICATIONS, symbol, started, mirror_wait_seconds,
        )

        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        remaining = hold_seconds - elapsed
        if remaining > 0:
            await asyncio.sleep(remaining)
        held = int((datetime.now(timezone.utc) - started).total_seconds())

        flat, note, flatten_orders = await _flatten_and_verify(
            trader, pair, instrument_id, symbol, db, started,
        )
        orders_placed += flatten_orders
        follower_reject: Optional[str] = None
        reject_note = ""
        if mirror_fills <= 0:
            try:
                # SAVEPOINT: a failed lookup must not leave the session's
                # transaction aborted for the tagging/exposure writes that follow.
                begin_nested = getattr(db, "begin_nested", None)
                if callable(begin_nested):
                    with begin_nested():
                        follower_reject = follower_reject_reason(db, pair.follower, symbol, started)
                else:
                    follower_reject = follower_reject_reason(db, pair.follower, symbol, started)
            except Exception as reject_exc:
                # Unreadable reject feed: keep the conservative copier verdict
                # but say the reject classification could not be performed.
                reject_note = f"follower reject lookup unavailable: {reject_exc}"
        verdict = classify_verdict(leader_fills, mirror_fills, follower_reject)
        reason = {
            VERDICT_PASS: f"mirror observed on {pair.follower}",
            VERDICT_FAIL_NO_MIRROR: (
                f"leader filled but {pair.follower} showed no mirror within "
                f"{mirror_wait_seconds}s — copy path is broken"
            ),
            VERDICT_FAIL_FOLLOWER_REJECTED: _follower_rejected_reason(pair, follower_reject or ""),
        }.get(verdict, verdict)
        if reject_note:
            reason = f"{reason}; {reject_note}"
        leader_receipt = mirror_receipt = None
        # Each source/follower fill may land on opposite edges of the configured
        # pessimistic slippage allowance. Two legs therefore permit at most
        # four fill-budgets of source-vs-follower realized-P&L separation.
        pnl_tolerance = 4 * pair.slippage_pessimistic_ticks * pair.tick_value
        if verdict == VERDICT_PASS:
            leader_receipt, mirror_receipt = await _poll_for_roundtrip_receipts(
                db, pair, symbol, started,
            )
            parity, parity_reason = assess_roundtrip_parity(
                leader_receipt, mirror_receipt, 1.0, pnl_tolerance,
                direct_follower_flatten=flatten_orders > 1,
            )
            if not parity:
                verdict = VERDICT_FAIL_PARITY
            reason = parity_reason
        if note:
            reason = f"{reason}; {note}"
        outcome = CanaryOutcome(
            verdict, reason, pair, symbol, leader_fills, mirror_fills, held, flat, orders_placed,
        )
        if leader_receipt is not None and mirror_receipt is not None:
            outcome = replace(
                outcome,
                leader_entry_quantity=leader_receipt.entry_quantity,
                leader_exit_quantity=leader_receipt.exit_quantity,
                mirror_entry_quantity=mirror_receipt.entry_quantity,
                mirror_exit_quantity=mirror_receipt.exit_quantity,
                leader_realized_pnl=round(leader_receipt.realized_pnl, 2),
                mirror_realized_pnl=round(mirror_receipt.realized_pnl, 2),
                pnl_divergence=round(abs(
                    leader_receipt.realized_pnl - mirror_receipt.realized_pnl
                ), 2),
                pnl_tolerance=round(pnl_tolerance, 2),
                parity_verified=verdict == VERDICT_PASS,
            )
        return await _finalize_outcome(
            db, pair, symbol, started, tag_guard=tag_guard, outcome=outcome,
        )
    except Exception as exc:
        # Fail closed, but never leave a real position open behind an exception.
        flat, note, flatten_orders = await _flatten_and_verify(
            trader, pair, instrument_id, symbol, db, started,
        )
        orders_placed += flatten_orders
        reason = f"{exc}"
        if note:
            reason = f"{reason}; {note}"
        return await _finalize_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
            VERDICT_ERROR, reason, pair, symbol, 0, 0, 0, flat, orders_placed,
        ))


def _build_trader() -> object:
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader
    return CrossTradeTrader(CrossTradeClient())


async def _build_and_execute(
    db: object, pair: Pair, instrument_id: str, symbol: str, hold_seconds: int,
    leader_wait_seconds: int, mirror_wait_seconds: int, now_utc: datetime,
    tag_guard: Optional[str] = None,
) -> CanaryOutcome:
    """One event loop owns the HTTP client for the whole round-trip.

    Building the trader in a separate `asyncio.run` would bind its httpx client
    to a loop that is closed before the first order is ever placed.
    """
    trader = _build_trader()
    try:
        return await execute_canary(
            db, trader, pair, instrument_id, symbol, hold_seconds,
            leader_wait_seconds, mirror_wait_seconds, now_utc, tag_guard,
        )
    finally:
        await trader.client.close()


def run(
    *, instrument: Optional[str], hold_seconds: Optional[int], leader_wait_seconds: int,
    mirror_wait_seconds: int, margin_seconds: int, dry_run: bool, enabled: bool,
    leader_override: Optional[str] = None, now_utc: Optional[datetime] = None,
    nt_host: str = "nt-windows", skip_route_check: bool = False,
    recovery_after_open: bool = False,
) -> tuple[int, CanaryOutcome]:
    """Select, verify its copier route, and only then fire one round-trip."""
    now = _to_aware_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
    symbol: Optional[str] = base_symbol(instrument) if instrument else None
    try:
        hold = resolve_hold_seconds(hold_seconds)
    except ValueError as exc:
        return 1, CanaryOutcome(VERDICT_ERROR, str(exc), None, symbol)

    try:
        with _get_db() as db:
            pairs = load_pairs(db)
            if leader_override:
                pairs = [p for p in pairs if p.leader == leader_override]
                if not pairs:
                    raise ValueError(f"no mapped pair for leader {leader_override}")
            pair = select_pair_for_date(pairs, now.date())
            # The old live-instrument gate prohibited precisely the routes Apex
            # Copier owns. Route arming now protects execution; post-fill tagging
            # keeps those routed follower rows out of the money-path audit.
            symbol = base_symbol(instrument) if instrument else pair.instrument_root
            instrument_id = f"{symbol}.v.0"
            tag_guard: Optional[str] = None
            if skip_route_check and enabled and not dry_run:
                # --skip-route-check exists for offline unit tests and local dry
                # runs. Letting it reach real order placement would make it an
                # unguarded money-path bypass of the ONLY remaining route guard,
                # now that assert_instrument_disjoint is gone. Refuse rather than
                # trade blind: a testing flag must not be a production escape hatch.
                return 1, CanaryOutcome(
                    VERDICT_ERROR,
                    "--skip-route-check cannot be combined with real order placement "
                    "(COPY_PATH_CANARY_ENABLED=1 without --dry-run); it is a testing flag, "
                    "and the copier route is the only guard left before a live order",
                    pair, symbol,
                )
            if not skip_route_check:
                try:
                    tabs = read_copier_tabs(nt_host)
                    status, detail = copier_route_status(
                        tabs, pair.leader, pair.follower, symbol,
                        latest_contract_for(db, pair.leader, symbol),
                    )
                except Exception as exc:
                    return 0, CanaryOutcome(
                        VERDICT_SKIP_ROUTE_UNKNOWN,
                        f"cannot verify copier route master={pair.leader} symbol={symbol} "
                        f"follower={pair.follower}: {exc}", pair, symbol,
                    )
                if status != ROUTE_ARMED:
                    return 0, CanaryOutcome(
                        VERDICT_SKIP_NO_ROUTE, detail, pair, symbol,
                    )
                # A follower fed this symbol by more than one armed master cannot
                # have its mirror rows attributed to us — nt_executions carries no
                # canary key. Still probe (the route IS armed), but refuse to tag.
                # Shared followers are a legitimate copier config; declining to
                # canary them at all would be a worse trade than one visible
                # spurious divergence.
                feeders = sorted({
                    tab.master for tab in tabs
                    if symbol_root_from_copier_instrument(tab.instrument) == symbol
                    and any(f.account == pair.follower and f.on for f in tab.followers)
                })
                if len(feeders) > 1:
                    tag_guard = (
                        f"not tagged: {pair.follower} is fed {symbol} by {len(feeders)} armed "
                        f"masters {feeders} — mirror rows cannot be attributed to this canary, "
                        "so today's copy-trade parity records for this account may carry a "
                        "spurious divergence"
                    )
            if not follower_is_active(db, pair.follower):
                return 0, CanaryOutcome(
                    VERDICT_SKIP, f"follower {pair.follower} is not in an active status",
                    pair, symbol,
                )
            if has_open_canary_position(db, pair.sim_account_id, symbol):
                if recovery_after_open and enabled and not dry_run:
                    # AC (#1875): a supervised recovery must REFUSE here loudly —
                    # the pre-deadline SKIP would silence exactly the state the
                    # guards exist to catch. Same string the guard set emits.
                    return 1, replace(CanaryOutcome(
                        VERDICT_ERROR,
                        "recovery-after-open refused: open live position on "
                        f"{pair.leader} {symbol} (canary position gate)",
                        pair, symbol,
                    ), recovery_after_open=True)
                return 0, CanaryOutcome(
                    VERDICT_SKIP, f"open {symbol} position already on {pair.leader}", pair, symbol,
                )
            if recovery_after_open:
                if enabled and not dry_run:
                    refusal = recovery_refusal_reason(db, pair, symbol, instrument_id)
                    if refusal:
                        # Fail closed: with the deadline gone, these guards are
                        # the only thing in front of a deliberate post-open trade.
                        return 1, replace(CanaryOutcome(
                            VERDICT_ERROR, f"recovery-after-open refused: {refusal}", pair, symbol,
                        ), recovery_after_open=True)
                    # deadline deliberately bypassed — guards passed (issue #1875)
                # disabled / dry-run fall through to their existing SKIP checks unchanged
            elif not fits_completion_deadline(now, hold, margin_seconds):
                return 0, CanaryOutcome(
                    VERDICT_SKIP,
                    f"entry + {hold}s hold + {margin_seconds}s margin would finish after "
                    f"{COMPLETION_DEADLINE_UTC.strftime('%H:%M')} UTC",
                    pair, symbol,
                )
            if dry_run:
                return 0, CanaryOutcome(
                    VERDICT_SKIP, "--dry-run: selection and gating only, zero orders placed",
                    pair, symbol,
                )
            if not enabled:
                return 0, CanaryOutcome(
                    VERDICT_SKIP,
                    "kill switch off (set COPY_PATH_CANARY_ENABLED=1 to place real orders)",
                    pair, symbol,
                )
            # #1538: register bounded ownership BEFORE the entry order exists.
            # A lease taken after the fill leaves open exactly the window the
            # 2026-08-10 reconciler swept, and an acquire failure is fail-closed
            # by construction — the raise aborts before any order is placed, so
            # the canary can never trade a position it cannot claim.
            lease_run_id = uuid.uuid4().hex
            acquire_canary_lease(
                db, lease_run_id, pair.leader, symbol,
                resolve_lease_seconds(hold, leader_wait_seconds, mirror_wait_seconds),
            )
            outcome = None
            try:
                outcome = asyncio.run(_build_and_execute(
                    db, pair, instrument_id, symbol, hold,
                    leader_wait_seconds, mirror_wait_seconds, now, tag_guard,
                ))
            finally:
                # Ordered strictly AFTER _build_and_execute's flatten-and-verify.
                # The not-flat path releases too: see release_canary_lease().
                release_canary_lease(db, lease_run_id, (
                    f"verdict={outcome.verdict} flat_verified={outcome.flat_verified}"
                    if outcome is not None
                    else "canary run raised before producing an outcome"
                ))
            outcome = replace(
                outcome, lease_run_id=lease_run_id, recovery_after_open=recovery_after_open,
            )
    except Exception as exc:
        return 1, CanaryOutcome(VERDICT_ERROR, str(exc), None, symbol)

    # A lag-unobserved leader is warning-tier: both legs are flat and nothing
    # was proven broken, so non-zero would double-page the wrapper's FAILED path.
    if outcome.verdict in (
        VERDICT_PASS, VERDICT_SKIP, VERDICT_SKIP_NO_ROUTE,
        VERDICT_SKIP_ROUTE_UNKNOWN, VERDICT_LAYER1_UNOBSERVED,
    ) and outcome.flat_verified:
        return 0, outcome
    return 1, outcome


def _output_lines(outcome: CanaryOutcome, include_json: bool) -> list[str]:
    lines = []
    if not outcome.flat_verified and outcome.orders_placed > 0:
        lines.append(
            "🚨 SYSTEM-CRITICAL: copy-path-canary COULD NOT VERIFY FLAT — "
            f"{outcome.reason}"
        )
    if outcome.verdict == VERDICT_FAIL_NO_MIRROR:
        lines.append(f"🚨 ALARM: copy-path-canary FAIL_NO_MIRROR — {outcome.reason}")
    elif outcome.verdict == VERDICT_FAIL_FOLLOWER_REJECTED:
        lines.append(f"🚨 ALARM: copy-path-canary FAIL_FOLLOWER_REJECTED — {outcome.reason}")
    elif outcome.verdict == VERDICT_FAIL_PARITY:
        lines.append(f"🚨 ALARM: copy-path-canary FAIL_MIRROR_PARITY — {outcome.reason}")
    elif outcome.verdict == VERDICT_LAYER1:
        lines.append(f"🚨 ALARM: copy-path-canary LAYER-1 FAILURE (not a copier verdict) — {outcome.reason}")
    elif outcome.verdict == VERDICT_LAYER1_UNOBSERVED:
        lines.append(
            "⚠️ WARNING: copy-path-canary LAYER-1 FILL NOT OBSERVED IN WINDOW "
            f"(detection lag, not a copier verdict) — {outcome.reason}"
        )
    elif outcome.verdict == VERDICT_ERROR:
        lines.append(f"🚨 ALARM: copy-path-canary ERROR (fail-closed) — {outcome.reason}")
    if outcome.tagging_note:
        lines.append(
            "⚠️ WARNING: copy-path-canary COULD NOT TAG MIRROR FILLS — "
            f"{outcome.tagging_note}"
        )
    # An entry on the record with no observed exit is the one exposure shape that
    # is worse than an unmeasured one — page it rather than let it read as a
    # missing field in the SUMMARY line (#1538).
    if outcome.exposure_note.startswith("exposure open-ended"):
        lines.append(
            "🚨 ALARM: copy-path-canary ENTRY WITH NO OBSERVED EXIT — "
            f"{outcome.exposure_note}"
        )

    pair = outcome.pair
    lines.append("SUMMARY: " + " ".join([
        f"verdict={outcome.verdict}",
        f"leader={pair.leader if pair else 'none'}",
        f"follower={pair.follower if pair else 'none'}",
        f"firm={pair.firm if pair else 'none'}",
        f"instrument={outcome.instrument or 'none'}",
        f"leader_fills={outcome.leader_fills}",
        f"mirror_fills={outcome.mirror_fills}",
        f"leader_entry_quantity={outcome.leader_entry_quantity}",
        f"leader_exit_quantity={outcome.leader_exit_quantity}",
        f"mirror_entry_quantity={outcome.mirror_entry_quantity}",
        f"mirror_exit_quantity={outcome.mirror_exit_quantity}",
        f"leader_realized_pnl={outcome.leader_realized_pnl}",
        f"mirror_realized_pnl={outcome.mirror_realized_pnl}",
        f"pnl_divergence={outcome.pnl_divergence}",
        f"pnl_tolerance={outcome.pnl_tolerance}",
        f"parity_verified={outcome.parity_verified}",
        # #1538: broker_* first — the exposure that actually happened. The
        # 2026-08-10 run reported held_seconds=150 for 53s of real exposure, so
        # the script's wall clock stays only as a secondary, explicitly-labelled
        # number and never as the answer to "how long was the account exposed".
        f"broker_entry_at={outcome.broker_entry_at or 'unknown'}",
        f"broker_exit_at={outcome.broker_exit_at or 'unknown'}",
        f"broker_exposure_seconds="
        f"{'unknown' if outcome.broker_exposure_seconds is None else outcome.broker_exposure_seconds}",
        f"exposure_note={outcome.exposure_note}",
        f"script_wall_clock_seconds={outcome.held_seconds}",
        f"lease_run_id={outcome.lease_run_id or 'none'}",
        f"flat_verified={outcome.flat_verified}",
        f"orders_placed={outcome.orders_placed}",
        f"recovery_after_open={str(outcome.recovery_after_open)}",
        f"mirror_fills_tagged={outcome.mirror_fills_tagged}",
        f"tagging_note={outcome.tagging_note}",
        f"reason={outcome.reason}",
    ]))
    if include_json:
        payload = asdict(outcome)
        lines.append(json.dumps(payload, default=str))
    return lines


def _positive_int(value: str) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False: --recovery-after-open is the unique --r* flag, so the
    # argparse default would let `--recovery` (or `--r`) arm the deadline
    # bypass THROUGH the timer wrapper, which refuses only the literal token
    # (#1875). Every flag must be spelled out.
    parser = argparse.ArgumentParser(
        description="Prove the sim-master -> copier -> real prop account path (#1268).",
        allow_abbrev=False,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="full selection and gating, zero orders placed")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--instrument", default=os.getenv("COPY_PATH_CANARY_INSTRUMENT"),
        help="testing override for the auto-resolved seat instrument",
    )
    parser.add_argument("--nt-host", default="nt-windows")
    parser.add_argument("--skip-route-check", action="store_true",
                        help="testing-only: do not fetch and verify the copier route")
    parser.add_argument("--recovery-after-open", action="store_true",
                        help="supervised after-open recovery: bypass the 13:30 UTC deadline ONLY after "
                             "live-position and working-order guards pass. Never pass from the "
                             "wrapper/timer — it refuses this flag. Requires COPY_PATH_CANARY_ENABLED=1.")
    parser.add_argument("--hold-seconds", default=os.getenv(
        "COPY_PATH_CANARY_HOLD_SECONDS", str(_DEFAULT_HOLD_SECONDS)))
    parser.add_argument("--leader-wait-seconds", default=os.getenv(
        "COPY_PATH_CANARY_LEADER_WAIT_SECONDS", str(_DEFAULT_LEADER_WAIT_SECONDS)))
    parser.add_argument("--mirror-wait-seconds", default=os.getenv(
        "COPY_PATH_CANARY_MIRROR_WAIT_SECONDS", str(_DEFAULT_MIRROR_WAIT_SECONDS)))
    parser.add_argument("--margin-seconds", default=os.getenv(
        "COPY_PATH_CANARY_MARGIN_SECONDS", str(_DEFAULT_MARGIN_SECONDS)))
    parser.add_argument("--leader", default=None,
                        help="override rotation and target one leader (testing)")
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    hold = _positive_int(args.hold_seconds)
    leader_wait = _positive_int(args.leader_wait_seconds)
    mirror_wait = _positive_int(args.mirror_wait_seconds)
    margin = _positive_int(args.margin_seconds)
    if hold is None or leader_wait is None or mirror_wait is None or margin is None:
        outcome = CanaryOutcome(VERDICT_ERROR, "invalid config (all durations must be > 0)")
        for line in _output_lines(outcome, args.json):
            print(line)
        return 1

    code, outcome = run(
        instrument=args.instrument, hold_seconds=hold, leader_wait_seconds=leader_wait,
        mirror_wait_seconds=mirror_wait, margin_seconds=margin, dry_run=args.dry_run,
        enabled=os.getenv("COPY_PATH_CANARY_ENABLED") == "1", leader_override=args.leader,
        nt_host=args.nt_host, skip_route_check=args.skip_route_check,
        recovery_after_open=args.recovery_after_open,
    )
    for line in _output_lines(outcome, args.json):
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
