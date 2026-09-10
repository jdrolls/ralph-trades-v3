#!/usr/bin/env python3
"""account_snapshot_liveness.py — dark-follower NT snapshot liveness pager.

Issue #1055 closes a monitoring gap: an active Apex account can lose its
NinjaTrader/Rithmic connection while flat and therefore produce no
``nt_account_snapshots`` rows for days. The copier-liveness and firm-floor
breaker signals do not page this account-specific, flat-account failure.

This standalone periodic monitor is deliberately outside the executor: it is
read-only against trading state, independently schedulable, and pages before a
next-day copy-trade audit can discover the dark follower. It watches the
database-confirmed ``received_at`` arrival time, not NT's ``observed_at`` clock.

Scope: an account with no snapshot ever is an "NT never wired up" configuration
problem, not evidence that a formerly reporting account stopped. Such
``received_at IS NULL`` accounts are excluded from both stale findings and fresh
peer counts. This alert only detects accounts that WERE reporting and STOPPED.

Scope (issue #1846): only seats with an active executor copy-trade path are
monitored. The scope predicate mirrors the executor's ``_load_enabled_strategies``
enable filter and its followers join (``prop_farm_accounts.sim_account_id =
live_strategies.sim_account_id`` with ``ls.role='live'``, ``ls.is_enabled``,
``execution_status IN ('execution_verified','grandfathered')``, and an active
sim account). Accounts never wired for copy-trading — e.g. manual-trade evals
with ``sim_account_id IS NULL`` or no enabled live-strategy row — have no
fresh-snapshot expectation, so their darkness is configuration state, not an
incident (#1846; recurrence of the #1064 class of false positives).

The peer gate prevents a host-wide NT/ingestion outage from producing a page per
account. A stale account pages only when at least one OTHER active account has a
fresh snapshot. If no stale account has a fresh peer, findings are suppressed for
this run and reported in the SUMMARY; host-wide alerts own that incident.

READ-ONLY except canonical ``alert_dedup`` bookkeeping through
``src.live._alert_dedup`` helpers. It never writes prop_farm_accounts,
nt_account_snapshots, live_strategies, or live_positions. Dedup subjects are the
plain per-account ``account_name`` so incidents and resolutions remain isolated.
Resolution cooldown-acks the dedup row instead of deleting it (#1846), so an
account flapping around the stale threshold cannot page unboundedly.

Producer->consumer contract (account-snapshot-liveness-wrapper.sh greps these):
  * Always exactly one `SUMMARY: accounts_checked=N findings=M ok=O errors=E` line.
  * Each surfaced stale finding prints:
      `🚨 ALARM: account-snapshot-liveness STALE_SNAPSHOT account=<name> ...`
  * Each resolved incident prints:
      `✅ RESOLVED: account-snapshot-liveness account=<name>`
  * Hard configuration/DB errors print an ERROR ALARM and exit 1. Findings exit 0.

Unlike the sibling heartbeat, ``--dry-run`` has a stricter guarantee: it makes
ZERO alert_dedup calls (including classification and open-subject reads), while
still surfacing every peer-qualified stale account.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

# Engine on sys.path for lazy `from src...` imports inside DB-touching helpers.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

_ALERT_TYPE = "account-snapshot-liveness"
_DEFAULT_STALE_MINUTES = 90
_DEFAULT_REMINDER_MINUTES = 240
# Only these statuses can currently receive copy-trade activity.  In particular,
# ``eval_passed`` and ``pa_pending`` are deliberately excluded: a passed eval
# awaiting PA payment/paperwork is not an NT-connected trading seat.
_COPY_TRADING_STATUSES = ("eval", "pa_active", "funded", "payout_received")


# --------------------------------------------------------------------------- #
# Pure helpers — stdlib-only, importable and testable with no DB dependency.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class AccountSnapshot:
    """Latest DB-confirmed snapshot arrival for one active account."""

    account_name: Optional[str]
    firm: Optional[str]
    received_at: Optional[datetime]


@dataclass(frozen=True)
class StaleFinding:
    """A stale account that has at least one independently fresh peer."""

    account_name: str
    firm: str
    lag_minutes: float
    received_at: datetime
    fresh_peers: int


def _as_utc(value: datetime) -> datetime:
    """Return a timezone-aware UTC timestamp; defensive for legacy DB drivers."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _lag_minutes(received_at: datetime, now_utc: datetime) -> float:
    """Compute snapshot age in Python so tests can inject a deterministic clock."""
    return (now_utc - _as_utc(received_at)).total_seconds() / 60.0


def evaluate_snapshot_liveness(
    accounts: list[AccountSnapshot], stale_minutes: int, now_utc: datetime
) -> tuple[list[StaleFinding], int, int, int]:
    """Return peer-qualified findings plus informational fleet counts.

    Returns ``(findings, suppressed_whole_host, fresh_count, never_posted)``.
    Each candidate's fresh-peer count explicitly excludes its own account name;
    a stale candidate cannot itself be fresh, but retaining the exclusion makes
    the safety invariant visible and correct if this predicate is ever changed.
    """
    active = [account for account in accounts if account.account_name]
    fresh: list[AccountSnapshot] = []
    candidates: list[tuple[AccountSnapshot, float]] = []
    never_posted = 0

    for account in active:
        if account.received_at is None:
            never_posted += 1
            continue
        lag = _lag_minutes(account.received_at, now_utc)
        if lag <= stale_minutes:
            fresh.append(account)
        else:
            candidates.append((account, lag))

    findings: list[StaleFinding] = []
    suppressed_whole_host = 0
    for account, lag in candidates:
        fresh_peers = sum(
            1 for peer in fresh if peer.account_name != account.account_name
        )
        if fresh_peers == 0:
            suppressed_whole_host += 1
            continue
        findings.append(StaleFinding(
            account_name=str(account.account_name),
            firm=str(account.firm or "unknown"),
            lag_minutes=lag,
            received_at=_as_utc(account.received_at),
            fresh_peers=fresh_peers,
        ))

    return findings, suppressed_whole_host, len(fresh), never_posted


# --------------------------------------------------------------------------- #
# DB layer — imports remain lazy so --help and the kill-switch need no DB.
# --------------------------------------------------------------------------- #

def load_active_account_snapshots(
    db: object, account_name: Optional[str]
) -> list[AccountSnapshot]:
    """Load active accounts and their latest snapshot using the LATERAL pattern.

    ``received_at`` comes from ``nt_latest_account_snapshots`` (#1705). The query
    is a bounded read over the small active fleet. The EXISTS clause (#1846)
    narrows the fleet to seats with an active executor copy-trade path — the
    same predicate as the executor's ``_load_enabled_strategies`` — so
    never-wired accounts (manual-trade evals, ``sim_account_id IS NULL``) are
    out of scope.
    """
    from sqlalchemy import text

    # This pager is narrower than the executor's non-terminal-account predicate:
    # it monitors only seats that can receive copy-trade activity. ``eval_passed``
    # and ``pa_pending`` intentionally have no expectation of fresh NT snapshots
    # while PA activation payment/paperwork is outstanding.
    #
    # Issue #1846: the status filter alone still included accounts the executor
    # never trades (no sim linkage / no enabled live-strategy row), so their
    # darkness flapped around the stale threshold and paged endlessly. The
    # EXISTS below mirrors the executor's enable predicate exactly.
    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    rows = db.execute(text(f"""
        SELECT pfa.account_name,
               pfa.firm,
               latest_snapshot.received_at
          FROM prop_farm_accounts pfa
          LEFT JOIN nt_latest_account_snapshots latest_snapshot
            ON latest_snapshot.account_name = pfa.account_name
         WHERE pfa.status = ANY(:copy_trading_statuses)
           AND EXISTS (
               SELECT 1
                 FROM live_strategies ls
                 JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                WHERE ls.sim_account_id = pfa.sim_account_id
                  AND ls.role = 'live'
                  AND ls.is_enabled = TRUE
                  AND ls.execution_status IN ('execution_verified', 'grandfathered')
                  AND sa.is_active = TRUE
           )
           {account_clause}
         ORDER BY pfa.account_name
    """), {
        "account_name": account_name,
        "copy_trading_statuses": list(_COPY_TRADING_STATUSES),
    }).fetchall()
    return [AccountSnapshot(
        account_name=row.account_name,
        firm=row.firm,
        received_at=row.received_at,
    ) for row in rows]


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run(
    stale_minutes: int,
    reminder_minutes: int,
    dry_run: bool,
    account_name: Optional[str],
    now_utc: Optional[datetime] = None,
) -> tuple[int, dict]:
    """Load, evaluate, dedup, and return a JSON-able payload.

    Raises any DB/query exception for ``main()`` to map to the fail-closed ERROR
    contract. ``dry_run`` intentionally returns before every dedup helper call.
    """
    from src.database.connection import get_db
    from src.live._alert_dedup import (
        acknowledge_sync,
        classify_fire_sync,
        list_open_subjects_sync,
        record_fire_sync,
    )

    now_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    with get_db() as db:
        accounts = load_active_account_snapshots(db, account_name)

    findings, suppressed_whole_host, fresh_count, never_posted = (
        evaluate_snapshot_liveness(accounts, stale_minutes, now_utc)
    )
    surfaced: list[StaleFinding] = []
    suppressed_dedup = 0
    resolved: list[str] = []

    if dry_run:
        # Strict zero-dedup interaction: no classify, record, list, or acknowledge.
        surfaced = findings
    else:
        for finding in findings:
            classification = classify_fire_sync(
                _ALERT_TYPE, finding.account_name, reminder_minutes
            )
            if classification in ("new", "reminder"):
                surfaced.append(finding)
                record_fire_sync(_ALERT_TYPE, finding.account_name)
            else:
                suppressed_dedup += 1

        fresh_names = {
            str(account.account_name)
            for account in accounts
            if account.account_name and account.received_at is not None
            and _lag_minutes(account.received_at, now_utc) <= stale_minutes
        }
        for subject_id in list_open_subjects_sync(_ALERT_TYPE):
            if subject_id in fresh_names:
                # Issue #1846: cooldown-ack instead of DELETE. The acked row
                # keeps its ``ack_at`` (and a bumped ``last_fired``), so a
                # flap around the stale boundary is suppressed for
                # ``reminder_minutes`` and only then pages again as a
                # reminder — the old delete-then-"new" cycle paged
                # unboundedly. ``record_fire_sync`` clears ``ack_at``, so a
                # real re-fire reopens the incident and a later resolve
                # remains possible.
                acknowledge_sync(
                    _ALERT_TYPE, subject_id, cooldown_minutes=reminder_minutes
                )
                resolved.append(subject_id)

    payload = {
        "accounts_checked": len(accounts),
        "findings": len(surfaced),
        "ok": fresh_count,
        "errors": 0,
        "stale_minutes": stale_minutes,
        "reminder_minutes": reminder_minutes,
        "dry_run": dry_run,
        "suppressed_whole_host": suppressed_whole_host,
        "suppressed_dedup": suppressed_dedup,
        "never_posted": never_posted,
        "surfaced": [
            {
                "account_name": finding.account_name,
                "firm": finding.firm,
                "lag_minutes": int(finding.lag_minutes),
                "last_received": finding.received_at.isoformat(),
                "fresh_peers": finding.fresh_peers,
            }
            for finding in surfaced
        ],
        "resolved": resolved,
    }
    return 0, payload


def _invalid_config() -> int:
    """Emit the fixed pre-DB configuration failure contract."""
    msg = ("🚨 ALARM: account-snapshot-liveness ERROR config=invalid "
           "(stale/reminder minutes must be > 0)")
    print(msg, file=sys.stderr)
    print(msg)
    print("SUMMARY: accounts_checked=0 findings=0 ok=0 errors=1")
    return 1


def _positive_int(value: str) -> Optional[int]:
    """Parse a positive integer without argparse's pre-contract error output."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Page when one active account stops posting NT snapshots (#1055)."
    )
    parser.add_argument(
        "--stale-minutes",
        default=os.getenv("ACCOUNT_SNAPSHOT_STALE_MINUTES", str(_DEFAULT_STALE_MINUTES)),
        help="maximum accepted received_at age in minutes (default 90; env ACCOUNT_SNAPSHOT_STALE_MINUTES)",
    )
    parser.add_argument(
        "--reminder-minutes", default=str(_DEFAULT_REMINDER_MINUTES),
        help="per-account dedup reminder interval in minutes (default 240)",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="detect + report with zero alert_dedup interaction")
    parser.add_argument("--json", action="store_true", help="also emit a JSON payload line")
    parser.add_argument("--account-name", default=None,
                        help="restrict monitoring to one active account name")
    args = parser.parse_args()

    # This first operational branch has no DB imports or connections.
    if os.getenv("ACCOUNT_SNAPSHOT_LIVENESS_ENABLED") == "0":
        print("SUMMARY: accounts_checked=0 findings=0 ok=0 errors=0 (disabled)")
        return 0

    stale_minutes = _positive_int(args.stale_minutes)
    reminder_minutes = _positive_int(args.reminder_minutes)
    if stale_minutes is None or reminder_minutes is None:
        return _invalid_config()

    try:
        _, payload = run(
            stale_minutes, reminder_minutes, args.dry_run, args.account_name
        )
    except Exception as exc:  # noqa: BLE001 — monitoring must page on any read failure.
        msg = f"🚨 ALARM: account-snapshot-liveness ERROR (fail-closed): {exc!r}"
        print(msg, file=sys.stderr)
        print(msg)
        print("SUMMARY: accounts_checked=0 findings=0 ok=0 errors=1")
        return 1

    for finding in payload["surfaced"]:
        print(
            "🚨 ALARM: account-snapshot-liveness STALE_SNAPSHOT "
            f"account={finding['account_name']} firm={finding['firm']} "
            f"lag_min={finding['lag_minutes']} "
            f"last_received={finding['last_received']} "
            f"fresh_peers={finding['fresh_peers']}"
        )
    for subject_id in payload["resolved"]:
        print(f"✅ RESOLVED: account-snapshot-liveness account={subject_id}")

    summary = (
        f"SUMMARY: accounts_checked={payload['accounts_checked']} "
        f"findings={payload['findings']} ok={payload['ok']} errors={payload['errors']}"
    )
    if payload["suppressed_whole_host"]:
        summary += f" suppressed_whole_host={payload['suppressed_whole_host']}"
    if payload["suppressed_dedup"]:
        summary += f" suppressed_dedup={payload['suppressed_dedup']}"
    if payload["never_posted"]:
        summary += f" never_posted={payload['never_posted']}"
    print(summary)

    if args.json:
        print(json.dumps(payload, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
