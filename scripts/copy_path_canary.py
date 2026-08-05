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
import os
import subprocess
import sys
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
from copier_coverage_reconcile import (
    CopierTab,
    normalize_account,
    parse_copier_tabs,
    symbol_root_from_copier_instrument,
)

# --- Verdicts -------------------------------------------------------------
# PASS / FAIL_NO_MIRROR are copier verdicts. LAYER1_NO_LEADER_FILL is a
# DIFFERENT alarm: Ralph never reached NinjaTrader, so the copier was never
# exercised and no copier claim may be made. Conflating them is how a monitor
# stops being trusted (#1268).
VERDICT_PASS = "PASS"
VERDICT_FAIL_NO_MIRROR = "FAIL_NO_MIRROR"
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
# The incident's lag was reconciler lag, not fill lag: its webhook rows arrived
# 60ms and 43ms after execution. Once detection does not wait on classification,
# these 30s/60s windows are ample.
_DEFAULT_MIRROR_WAIT_SECONDS = 60
_DEFAULT_LEADER_WAIT_SECONDS = 30
_DEFAULT_FLAT_SETTLE_SECONDS = 30
_DEFAULT_MARGIN_SECONDS = 120
_POLL_INTERVAL_SECONDS = 3

# Everything must be flat and reconciled before the 13:30 UTC session open.
COMPLETION_DEADLINE_UTC = time(13, 30)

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
        wanted = " ".join(recent_contract.split()).upper()
        if not any(" ".join(tab.instrument.split()).upper() == wanted for tab in matches):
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


def classify_verdict(leader_fills: int, mirror_fills: int) -> str:
    """No leader fill is a Layer-1 failure and never a copier verdict."""
    if leader_fills <= 0:
        return VERDICT_LAYER1
    return VERDICT_PASS if mirror_fills > 0 else VERDICT_FAIL_NO_MIRROR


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
               i.symbol AS instrument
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
        if not isinstance(leader, str) or not leader:
            raise RuntimeError("copy-path-canary read a blank leader name")
        if not isinstance(follower, str) or not follower:
            raise RuntimeError("copy-path-canary read a blank follower name")
        if not isinstance(sim_account_id, int) or isinstance(sim_account_id, bool):
            raise RuntimeError("copy-path-canary read an invalid sim_account_id")
        if not isinstance(instrument, str) or not instrument.strip():
            raise RuntimeError("copy-path-canary read a blank instrument symbol")
        pairs.append(Pair(
            leader, follower, str(firm), sim_account_id,
            base_symbol(instrument).split(".", 1)[0].upper(),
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
      * more follower rows than the leader produced — a mirror cannot exceed its
        master, so the surplus is foreign traffic and the whole set is unsafe.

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
            min(_MAX_TAGGABLE_MIRROR_FILLS, max(outcome.leader_fills, 1)),
        )
    except Exception as exc:
        tagged, note = 0, f"tagging failed: {exc}"
    return replace(outcome, mirror_fills_tagged=tagged, tagging_note=note)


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
                return _tag_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
                    VERDICT_LAYER1_UNOBSERVED,
                    f"leader {pair.leader} fill was not observed within {leader_wait_seconds}s but "
                    f"{rechecked_fills} fill(s) are now present — detection lag, copier leg unproven this run"
                    + (f"; {note}" if note else ""),
                    pair, symbol, rechecked_fills, 0, 0, flat, orders_placed,
                ))
            return _tag_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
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
        verdict = classify_verdict(leader_fills, mirror_fills)
        reason = {
            VERDICT_PASS: f"mirror observed on {pair.follower}",
            VERDICT_FAIL_NO_MIRROR: (
                f"leader filled but {pair.follower} showed no mirror within "
                f"{mirror_wait_seconds}s — copy path is broken"
            ),
        }.get(verdict, verdict)
        if note:
            reason = f"{reason}; {note}"
        return _tag_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
            verdict, reason, pair, symbol, leader_fills, mirror_fills, held, flat, orders_placed,
        ))
    except Exception as exc:
        # Fail closed, but never leave a real position open behind an exception.
        flat, note, flatten_orders = await _flatten_and_verify(
            trader, pair, instrument_id, symbol, db, started,
        )
        orders_placed += flatten_orders
        reason = f"{exc}"
        if note:
            reason = f"{reason}; {note}"
        return _tag_outcome(db, pair, symbol, started, tag_guard=tag_guard, outcome=CanaryOutcome(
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
                return 0, CanaryOutcome(
                    VERDICT_SKIP, f"open {symbol} position already on {pair.leader}", pair, symbol,
                )
            if not fits_completion_deadline(now, hold, margin_seconds):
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
            outcome = asyncio.run(_build_and_execute(
                db, pair, instrument_id, symbol, hold,
                leader_wait_seconds, mirror_wait_seconds, now, tag_guard,
            ))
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

    pair = outcome.pair
    lines.append("SUMMARY: " + " ".join([
        f"verdict={outcome.verdict}",
        f"leader={pair.leader if pair else 'none'}",
        f"follower={pair.follower if pair else 'none'}",
        f"firm={pair.firm if pair else 'none'}",
        f"instrument={outcome.instrument or 'none'}",
        f"leader_fills={outcome.leader_fills}",
        f"mirror_fills={outcome.mirror_fills}",
        f"held_seconds={outcome.held_seconds}",
        f"flat_verified={outcome.flat_verified}",
        f"orders_placed={outcome.orders_placed}",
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Prove the sim-master -> copier -> real prop account path (#1268)."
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
    )
    for line in _output_lines(outcome, args.json):
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
