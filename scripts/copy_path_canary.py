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
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Sequence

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
VERDICT_ERROR = "ERROR"

# Goat deducts profit on holds under 2 minutes, and Lucid prohibits
# HFT/microscalping. On an otherwise-idle account the canary could be ~100% of
# activity, so the floor is a rule-compliance boundary, not a tuning knob.
HOLD_FLOOR_SECONDS = 120
_DEFAULT_HOLD_SECONDS = 150

_DEFAULT_INSTRUMENT = "MES"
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
# assert_instrument_disjoint() excludes enabled live-seat traffic on this symbol,
# and has_open_canary_position() requires a clean start. Every follower fill in
# the run window is therefore necessarily this canary's mirror.
MIRROR_EXCLUDED_CLASSIFICATIONS: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pair:
    """One mapped leader -> follower copy relationship."""
    leader: str          # COALESCE(broker_account_name, name) — the nt_executions key
    follower: str
    firm: str
    sim_account_id: int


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

    Sorting by leader makes the rotation independent of database row order, so
    the selection is reproducible across hosts and testable with a fixed clock.
    """
    if not pairs:
        raise ValueError("no mapped leader/follower pairs available")
    ordered = sorted(pairs, key=lambda p: p.leader)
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


def assert_instrument_disjoint(symbol: str, live_symbols: Sequence[str]) -> None:
    """Refuse to run when the canary would collide with a live-traded instrument.

    Computed at runtime, never hardcoded: the live set changes as seats rotate,
    and a stale list is how this becomes a daily false alarm. A canary `mirror`
    fill on an instrument a live seat trades can be folded into that strategy's
    group by `build_copy_trade_parity_records` and manufacture a spurious
    F_COPY_TRADE_PNL_DIVERGENCE.
    """
    wanted = symbol.strip().upper()
    collisions = sorted({s.strip().upper() for s in live_symbols} & {wanted})
    if collisions:
        raise ValueError(
            f"canary instrument {wanted} intersects the live-traded set {collisions} "
            "— pick an instrument no enabled live seat trades"
        )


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


def load_live_instruments(db: object) -> list[str]:
    """Base symbols traded by every enabled live seat, computed at runtime."""
    rows = db.execute(_text("""
        SELECT DISTINCT i.symbol AS symbol
          FROM live_strategies ls
          JOIN winners w ON w.id = ls.winner_id
          JOIN instruments i ON i.id = w.instrument_id
         WHERE ls.is_enabled = TRUE AND ls.role = 'live'
    """)).fetchall()
    symbols = []
    for row in rows:
        value = _row_value(row, "symbol")
        if not isinstance(value, str) or not value:
            raise RuntimeError("copy-path-canary read a blank live instrument symbol")
        symbols.append(base_symbol(value))
    return sorted(set(symbols))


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
               pfa.sim_account_id AS sim_account_id
          FROM live_strategies ls
          JOIN sim_accounts sa ON sa.id = ls.sim_account_id
          JOIN prop_farm_accounts pfa ON pfa.sim_account_id = sa.id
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
        if not isinstance(leader, str) or not leader:
            raise RuntimeError("copy-path-canary read a blank leader name")
        if not isinstance(follower, str) or not follower:
            raise RuntimeError("copy-path-canary read a blank follower name")
        if not isinstance(sim_account_id, int) or isinstance(sim_account_id, bool):
            raise RuntimeError("copy-path-canary read an invalid sim_account_id")
        pairs.append(Pair(leader, follower, str(firm), sim_account_id))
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
    now_utc: datetime,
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
                return CanaryOutcome(
                    VERDICT_LAYER1_UNOBSERVED,
                    f"leader {pair.leader} fill was not observed within {leader_wait_seconds}s but "
                    f"{rechecked_fills} fill(s) are now present — detection lag, copier leg unproven this run"
                    + (f"; {note}" if note else ""),
                    pair, symbol, rechecked_fills, 0, 0, flat, orders_placed,
                )
            return CanaryOutcome(
                VERDICT_LAYER1,
                f"leader {pair.leader} never filled within {leader_wait_seconds}s; {note}".strip("; "),
                pair, symbol, 0, 0, 0, flat, orders_placed,
            )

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
        return CanaryOutcome(
            verdict, reason, pair, symbol, leader_fills, mirror_fills, held, flat, orders_placed,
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
        return CanaryOutcome(VERDICT_ERROR, reason, pair, symbol, 0, 0, 0, flat, orders_placed)


def _build_trader() -> object:
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader
    return CrossTradeTrader(CrossTradeClient())


async def _build_and_execute(
    db: object, pair: Pair, instrument_id: str, symbol: str, hold_seconds: int,
    leader_wait_seconds: int, mirror_wait_seconds: int, now_utc: datetime,
) -> CanaryOutcome:
    """One event loop owns the HTTP client for the whole round-trip.

    Building the trader in a separate `asyncio.run` would bind its httpx client
    to a loop that is closed before the first order is ever placed.
    """
    trader = _build_trader()
    try:
        return await execute_canary(
            db, trader, pair, instrument_id, symbol, hold_seconds,
            leader_wait_seconds, mirror_wait_seconds, now_utc,
        )
    finally:
        await trader.client.close()


def run(
    *, instrument: str, hold_seconds: Optional[int], leader_wait_seconds: int,
    mirror_wait_seconds: int, margin_seconds: int, dry_run: bool, enabled: bool,
    leader_override: Optional[str] = None, now_utc: Optional[datetime] = None,
) -> tuple[int, CanaryOutcome]:
    """Select, gate, and (only when opted in) fire one canary round-trip."""
    now = _to_aware_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
    symbol = base_symbol(instrument)
    instrument_id = f"{symbol}.v.0"

    try:
        hold = resolve_hold_seconds(hold_seconds)
    except ValueError as exc:
        return 1, CanaryOutcome(VERDICT_ERROR, str(exc), None, symbol)

    try:
        with _get_db() as db:
            assert_instrument_disjoint(symbol, load_live_instruments(db))

            pairs = load_pairs(db)
            if leader_override:
                pairs = [p for p in pairs if p.leader == leader_override]
                if not pairs:
                    raise ValueError(f"no mapped pair for leader {leader_override}")
            pair = select_pair_for_date(pairs, now.date())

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
                leader_wait_seconds, mirror_wait_seconds, now,
            ))
    except Exception as exc:
        return 1, CanaryOutcome(VERDICT_ERROR, str(exc), None, symbol)

    # A lag-unobserved leader is warning-tier: both legs are flat and nothing
    # was proven broken, so non-zero would double-page the wrapper's FAILED path.
    if outcome.verdict in (VERDICT_PASS, VERDICT_SKIP, VERDICT_LAYER1_UNOBSERVED) and outcome.flat_verified:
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
    parser.add_argument("--instrument", default=os.getenv("COPY_PATH_CANARY_INSTRUMENT", _DEFAULT_INSTRUMENT))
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
    )
    for line in _output_lines(outcome, args.json):
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
