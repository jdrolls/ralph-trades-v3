#!/usr/bin/env python3
"""Fail-closed actuator for dark live copier seats (#1243).

A live seat is disabled only after its mapped follower has been dark for the
configured number of completed NY trading sessions. Database imports are lazy
so the pure evaluator can be tested without a DB or engine configuration.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

_SCRIPT_DIR = os.path.dirname(__file__)
sys.path.insert(0, _SCRIPT_DIR)

from copier_fill_classes import master_fill_predicate

_DEFAULT_SESSIONS = 2
_DEFAULT_MIN_MASTER_FILLS = 1
_DEFAULT_MAX_DISABLES = 5
# Same master/mirror pairing window the #1057 pager uses; kept in sync deliberately
# so the two copy-health surfaces cannot disagree about what "mirrored" means.
_DEFAULT_PAIR_WINDOW_SECONDS = 120
_NEW_YORK = ZoneInfo("America/New_York")

# The #1268 copy-path canary places one mirror fill per morning on the follower.
# Counting it here would mark the session HEALTHY and reset the dark streak for
# EVERY seat on that account -- masking the strategy-specific copy failure this
# actuator exists to catch. The canary carries its own FAIL_NO_MIRROR alarm, so
# it does not need to feed this one. Kept in sync with copy_path_canary.py's
# COPY_PATH_CANARY_INSTRUMENT default.
_DEFAULT_CANARY_INSTRUMENT = "MES"


def canary_symbol() -> str:
    """Base symbol excluded from mirror counts (see the note above)."""
    raw = os.getenv("COPY_PATH_CANARY_INSTRUMENT", _DEFAULT_CANARY_INSTRUMENT)
    return raw.split(" ", 1)[0].strip().upper()


@dataclass(frozen=True)
class SessionWindow:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class WindowObservation:
    window: SessionWindow
    master_fills: int
    mirror_fills: int
    has_snapshot: bool


@dataclass(frozen=True)
class FollowerObservation:
    account_name: str
    firm: str
    master_name: str
    sim_account_id: int
    windows: tuple[WindowObservation, ...]  # newest first


@dataclass(frozen=True)
class DisableCandidate:
    account_name: str
    firm: str
    master_name: str
    sim_account_id: int
    sessions: int


@dataclass(frozen=True)
class SeatCandidate:
    seat_id: int
    account_name: str
    firm: str
    master_name: str
    sessions: int


def _to_aware_utc(value: datetime) -> datetime:
    """Treat defensive naive database timestamps as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _mirror_attribution_predicate(master_alias: str, mirror_alias: str) -> str:
    """Return the strict, causal same-window mirror attribution predicate.

    The caller supplies the completed session-window bounds. Exact side and quantity
    equality prevents an opposite or differently-sized order in the same instrument
    from making a dark real-money seat look healthy.
    """
    return "\n                   AND ".join((
        f"{master_alias}.instrument = {mirror_alias}.instrument",
        f"{master_alias}.side = {mirror_alias}.side",
        f"{master_alias}.quantity = {mirror_alias}.quantity",
        f"{master_alias}.nt_time <= {mirror_alias}.nt_time",
        f"{mirror_alias}.nt_time <= {master_alias}.nt_time + :pair_window",
        f"{master_alias}.nt_time >= :window_start",
        f"{master_alias}.nt_time < :window_end",
    ))


def session_start_for(now_utc: datetime) -> datetime:
    """Return the latest 09:30 America/New_York boundary in UTC."""
    local_now = _to_aware_utc(now_utc).astimezone(_NEW_YORK)
    today_start = datetime.combine(local_now.date(), time(9, 30), tzinfo=_NEW_YORK)
    if local_now >= today_start:
        return today_start.astimezone(timezone.utc)
    return (today_start - timedelta(days=1)).astimezone(timezone.utc)


def trailing_session_windows(now_utc: datetime, count: int) -> tuple[SessionWindow, ...]:
    """Return completed session windows, newest first, preserving NY DST days."""
    if count <= 0:
        raise ValueError("window count must be > 0")
    end_boundary = session_start_for(now_utc)
    end_date = end_boundary.astimezone(_NEW_YORK).date()
    boundaries = [
        datetime.combine(end_date - timedelta(days=offset), time(9, 30), tzinfo=_NEW_YORK)
        .astimezone(timezone.utc)
        for offset in range(count, -1, -1)
    ]
    oldest_first = tuple(SessionWindow(boundaries[i], boundaries[i + 1]) for i in range(count))
    return tuple(reversed(oldest_first))


def classify_window(observation: WindowObservation, min_master_fills: int) -> str:
    """Classify one follower/session fact set without database access."""
    if not observation.has_snapshot or observation.master_fills < min_master_fills:
        return "SKIPPED"
    return "HEALTHY" if observation.mirror_fills > 0 else "DARK"


def consecutive_dark(windows: tuple[WindowObservation, ...], min_master_fills: int) -> int:
    """Walk newest-to-oldest; skipped sessions are transparent, healthy resets."""
    streak = 0
    for window in windows:
        state = classify_window(window, min_master_fills)
        if state == "DARK":
            streak += 1
        elif state == "HEALTHY":
            break
    return streak


def evaluate_auto_disable(
    followers: list[FollowerObservation], threshold: int, min_master_fills: int
) -> tuple[DisableCandidate, ...]:
    """Return only followers with enough dark completed sessions to act on."""
    if threshold <= 0 or min_master_fills <= 0:
        raise ValueError("threshold and min_master_fills must be > 0")
    candidates: list[DisableCandidate] = []
    for follower in followers:
        streak = consecutive_dark(follower.windows, min_master_fills)
        if streak >= threshold:
            candidates.append(DisableCandidate(
                follower.account_name, follower.firm, follower.master_name,
                follower.sim_account_id, streak,
            ))
    return tuple(candidates)


def _text(sql: str) -> object:
    """Lazily import SQLAlchemy so this module is safe to import in unit tests."""
    from sqlalchemy import text
    return text(sql)


def _get_db() -> object:
    """Lazily import the configured DB session factory only when a run starts."""
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
    from src.database.connection import get_db
    return get_db()


def _row_value(row: object, field: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"dark-seat query returned malformed row: missing {field}")
    return mapping[field]


def _nonempty_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"dark-seat query returned blank {field}")
    return value


def _nonnegative_int(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"dark-seat query returned invalid {field}")
    return value


def load_follower_histories(
    db: object, account_name: Optional[str], windows: tuple[SessionWindow, ...],
    *, pair_window_seconds: int = _DEFAULT_PAIR_WINDOW_SECONDS,
) -> list[FollowerObservation]:
    """Load active mapped followers and bounded facts for every completed window."""
    if pair_window_seconds <= 0:
        raise ValueError("pair_window_seconds must be > 0")
    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    followers_query = _text(f"""
        SELECT pfa.account_name, COALESCE(pfa.firm, 'unknown') AS firm,
               COALESCE(sa.broker_account_name, sa.name) AS master_name,
               pfa.sim_account_id
          FROM prop_farm_accounts pfa
          JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
         WHERE pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received')
           AND pfa.account_name IS NOT NULL
           {account_clause}
         ORDER BY pfa.account_name
    """)
    params = {"account_name": account_name} if account_name else {}
    rows = db.execute(followers_query, params).fetchall()
    observations: list[FollowerObservation] = []
    window_query = _text(f"""
        SELECT
          (SELECT COUNT(*)::integer FROM nt_executions ne
            WHERE ne.account = :master_name
              -- #1371: count every strategy class except known non-master flow.
              -- A subtractive predicate prevents reclassified master legs from
              -- reading as no work and skipping this protective dark-seat gate.
              AND {master_fill_predicate()}
              AND ne.nt_time >= :window_start AND ne.nt_time < :window_end) AS master_fills,
          (SELECT COUNT(*)::integer FROM nt_executions ne
            WHERE ne.account = :account_name AND ne.classification = 'mirror'
              AND UPPER(SPLIT_PART(ne.instrument, ' ', 1)) <> :canary_symbol
              AND ne.nt_time >= :window_start AND ne.nt_time < :window_end
              -- #1371: only a mirror paired with a COUNTED strategy master fill
              -- proves the copier carried strategy work. Counting every mirror row
              -- let the pre-market check's own test trade (master leg classified
              -- pre_session_test, follower leg classified plain 'mirror') mark a
              -- session HEALTHY and reset the dark streak for a seat that mirrored
              -- none of the strategy's fills -- a fail-open in the one actuator
              -- that protects a funded account. The canary_symbol exclusion above
              -- is retained: it covers a canary that books its master leg in a
              -- counted class, which this pairing check would otherwise accept.
              AND EXISTS (
                SELECT 1 FROM nt_executions m
                 WHERE m.account = :master_name
                   AND {master_fill_predicate("m.classification")}
                   AND {_mirror_attribution_predicate("m", "ne")}) AS mirror_fills,
          EXISTS(SELECT 1 FROM nt_account_snapshots nas
            WHERE nas.account_name = :account_name
              AND nas.received_at >= :window_start AND nas.received_at < :window_end) AS has_snapshot
    """)
    for row in rows:
        follower = _nonempty_string(_row_value(row, "account_name"), "account_name")
        firm = _nonempty_string(_row_value(row, "firm"), "firm")
        # This selected COALESCE is required: broker-account overrides hold master fills.
        master = _nonempty_string(_row_value(row, "master_name"), "master_name")
        sim_account_id = _nonnegative_int(_row_value(row, "sim_account_id"), "sim_account_id")
        history: list[WindowObservation] = []
        for window in windows:
            result = db.execute(window_query, {
                "master_name": master, "account_name": follower,
                "canary_symbol": canary_symbol(),
                "pair_window": timedelta(seconds=pair_window_seconds),
                "window_start": window.start, "window_end": window.end,
            }).fetchone()
            if result is None:
                raise RuntimeError("dark-seat window query returned no aggregate row")
            master_fills = _nonnegative_int(_row_value(result, "master_fills"), "master_fills")
            mirror_fills = _nonnegative_int(_row_value(result, "mirror_fills"), "mirror_fills")
            has_snapshot = _row_value(result, "has_snapshot")
            if not isinstance(has_snapshot, bool):
                raise RuntimeError("dark-seat query returned invalid has_snapshot")
            history.append(WindowObservation(window, master_fills, mirror_fills, has_snapshot))
        observations.append(FollowerObservation(follower, firm, master, sim_account_id, tuple(history)))
    return observations


def resolve_seat_candidates(db: object, candidates: tuple[DisableCandidate, ...]) -> list[SeatCandidate]:
    """Resolve only enabled live seats; bench and test rows are never targets."""
    query = _text("""
        SELECT ls.id FROM live_strategies ls
         WHERE ls.sim_account_id = :sim_account_id
           AND ls.is_enabled = TRUE
           AND ls.role = 'live'
    """)
    seats: list[SeatCandidate] = []
    for candidate in candidates:
        for row in db.execute(query, {"sim_account_id": candidate.sim_account_id}).fetchall():
            seat_id = _nonnegative_int(_row_value(row, "id"), "live_strategy id")
            seats.append(SeatCandidate(
                seat_id, candidate.account_name, candidate.firm,
                candidate.master_name, candidate.sessions,
            ))
    return seats


def seat_has_open_position(db: object, seat_id: int) -> bool:
    query = _text("""
        SELECT EXISTS(
            SELECT 1 FROM live_positions
             WHERE live_strategy_id = :id AND closed_at IS NULL
        ) AS has_open_position
    """)
    row = db.execute(query, {"id": seat_id}).fetchone()
    if row is None:
        raise RuntimeError("dark-seat open-position query returned no row")
    value = _row_value(row, "has_open_position")
    if not isinstance(value, bool):
        raise RuntimeError("dark-seat query returned invalid has_open_position")
    return value


def seat_is_money_seat(db: object, seat_id: int) -> bool:
    """Return whether the canonical SQL guard classifies this as a money seat."""
    query = _text("""
        SELECT is_money_seat(:id) AS is_money_seat
    """)
    row = db.execute(query, {"id": seat_id}).fetchone()
    if row is None:
        raise RuntimeError("dark-seat money-seat query returned no row")
    value = _row_value(row, "is_money_seat")
    if not isinstance(value, bool):
        raise RuntimeError("dark-seat query returned invalid is_money_seat")
    return value


def execute_actions(
    db: object, seats: list[SeatCandidate], *, enabled: bool, dry_run: bool, max_disables: int
) -> tuple[list[SeatCandidate], list[SeatCandidate], list[SeatCandidate], bool]:
    """Apply guarded disables; return disabled, open skips, money skips, and cap hit."""
    if max_disables <= 0:
        raise ValueError("max_disables must be > 0")
    skipped_open: list[SeatCandidate] = []
    skipped_money: list[SeatCandidate] = []
    actionable: list[SeatCandidate] = []
    for seat in seats:
        if seat_has_open_position(db, seat.seat_id):
            skipped_open.append(seat)
        # #1377: automation must never remove a strategy from a live-money prop
        # account. is_money_seat() is the canonical SQL classifier; a missing or
        # malformed result above fails closed rather than treating a paid seat as sim.
        elif seat_is_money_seat(db, seat.seat_id):
            skipped_money.append(seat)
        else:
            actionable.append(seat)
    if len(seats) > max_disables:
        return [], skipped_open, skipped_money, True
    if not enabled or dry_run:
        return [], skipped_open, skipped_money, False
    # Re-assert both material guards INSIDE the UPDATE. The diagnostic prechecks and
    # this write are separate statements: either a prop account can become money or a
    # live position can open after the precheck. A zero-row update is the only safe
    # outcome in either race; never disable first and hope a preceding SELECT was fresh.
    update = _text("""
        UPDATE live_strategies
           SET is_enabled = FALSE,
               fail_reason = COALESCE(fail_reason,
                   'copier_dark: ' || :sessions || ' consecutive dark sessions (#1243)'),
               updated_at = NOW()
         WHERE id = :id AND is_enabled = TRUE
           AND NOT is_money_seat(:id)
           AND NOT EXISTS (
               SELECT 1 FROM live_positions lp
                WHERE lp.live_strategy_id = live_strategies.id
                  AND lp.closed_at IS NULL
           )
    """)
    disabled: list[SeatCandidate] = []
    for seat in actionable:
        rowcount = db.execute(update, {"id": seat.seat_id, "sessions": seat.sessions}).rowcount
        if rowcount not in (0, 1):
            raise RuntimeError(f"dark-seat guarded update returned unexpected rowcount={rowcount}")
        if rowcount == 1:
            disabled.append(seat)
    return disabled, skipped_open, skipped_money, False


def run(
    sessions: int, min_master_fills: int, max_disables: int, dry_run: bool,
    account_name: Optional[str], enabled: bool, now_utc: Optional[datetime] = None,
) -> tuple[int, dict[str, object]]:
    """Read, evaluate, guard, and (only when opted in) disable dark live seats."""
    if sessions <= 0 or min_master_fills <= 0 or max_disables <= 0:
        raise ValueError("sessions, min-master-fills, and max-disables must be > 0")
    now = _to_aware_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
    windows = trailing_session_windows(now, sessions + 3)
    with _get_db() as db:
        followers = load_follower_histories(db, account_name, windows)
        follower_candidates = evaluate_auto_disable(followers, sessions, min_master_fills)
        seats = resolve_seat_candidates(db, follower_candidates)
        disabled, skipped_open, skipped_money, cap_exceeded = execute_actions(
            db, seats, enabled=enabled, dry_run=dry_run, max_disables=max_disables,
        )
    payload: dict[str, object] = {
        "followers_checked": len(followers), "candidates": len(seats), "disabled": len(disabled),
        "skipped_open_position": len(skipped_open), "skipped_money_seat": len(skipped_money),
        "errors": 0, "cap_exceeded": cap_exceeded, "max_disables": max_disables,
        "enabled": enabled, "dry_run": dry_run,
        "disabled_seats": disabled, "skipped_open_seats": skipped_open,
        "skipped_money_seats": skipped_money,
    }
    return (1 if cap_exceeded else 0), payload


def _positive_int(value: str) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _error(message: str) -> int:
    print(f"🚨 ALARM: dark-seat-auto-disable ERROR (fail-closed): {message}")
    print("SUMMARY: followers_checked=0 candidates=0 disabled=0 skipped_open_position=0 "
          "skipped_money_seat=0 errors=1")
    return 1


def _output_lines(payload: dict[str, object], include_json: bool) -> list[str]:
    lines: list[str] = []
    if payload["cap_exceeded"]:
        lines.append("🚨 ALARM: dark-seat-auto-disable DISABLE_CAP_EXCEEDED "
                     f"candidates={payload['candidates']} cap={payload['max_disables']}")
    for seat in payload["skipped_open_seats"]:
        if not isinstance(seat, SeatCandidate):
            raise RuntimeError("internal payload has invalid open-position seat")
        lines.append("🚨 ALARM: dark-seat-auto-disable SKIPPED_OPEN_POSITION "
                     f"seat={seat.seat_id} account={seat.account_name}")
    for seat in payload["skipped_money_seats"]:
        if not isinstance(seat, SeatCandidate):
            raise RuntimeError("internal payload has invalid money seat")
        lines.append("🚨 ALARM: dark-seat-auto-disable SKIPPED_MONEY_SEAT "
                     f"seat={seat.seat_id} account={seat.account_name}")
    for seat in payload["disabled_seats"]:
        if not isinstance(seat, SeatCandidate):
            raise RuntimeError("internal payload has invalid disabled seat")
        lines.append("🚨 ALARM: dark-seat-auto-disable DISABLED "
                     f"seat={seat.seat_id} account={seat.account_name} firm={seat.firm} "
                     f"master={seat.master_name} sessions={seat.sessions}")
    lines.append("SUMMARY: " + " ".join(
        f"{key}={payload[key]}" for key in (
            "followers_checked", "candidates", "disabled", "skipped_open_position",
            "skipped_money_seat", "errors",
        )
    ))
    if include_json:
        serializable = dict(payload)
        serializable["disabled_seats"] = [asdict(item) for item in payload["disabled_seats"]]
        serializable["skipped_open_seats"] = [asdict(item) for item in payload["skipped_open_seats"]]
        serializable["skipped_money_seats"] = [
            asdict(item) for item in payload["skipped_money_seats"]
        ]
        lines.append(json.dumps(serializable, default=str))
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Disable live seats after copier-dark sessions (#1243).")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--sessions", default=os.getenv("DARK_SEAT_DISABLE_SESSIONS", str(_DEFAULT_SESSIONS)))
    parser.add_argument("--min-master-fills", default=os.getenv(
        "DARK_SEAT_DISABLE_MIN_MASTER_FILLS", str(_DEFAULT_MIN_MASTER_FILLS)))
    parser.add_argument("--max-disables", default=os.getenv(
        "DARK_SEAT_DISABLE_MAX_DISABLES", str(_DEFAULT_MAX_DISABLES)))
    parser.add_argument("--account-name", default=None)
    args = parser.parse_args()
    sessions = _positive_int(args.sessions)
    min_master_fills = _positive_int(args.min_master_fills)
    max_disables = _positive_int(args.max_disables)
    if sessions is None or min_master_fills is None or max_disables is None:
        return _error("invalid config (sessions, min-master-fills, max-disables must be > 0)")
    try:
        code, payload = run(
            sessions, min_master_fills, max_disables, args.dry_run, args.account_name,
            os.getenv("DARK_SEAT_AUTO_DISABLE_ENABLED") == "1",
        )
        lines = _output_lines(payload, args.json)
    except Exception as exc:  # A failed read/write cannot prove this money-path action safe.
        return _error(str(exc))
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
