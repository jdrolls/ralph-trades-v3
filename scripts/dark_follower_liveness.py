#!/usr/bin/env python3
"""Page for connected followers whose same-session copier fills go dark (#1057).

This monitor is read-only against trading state.  Its only writes are canonical
``alert_dedup`` bookkeeping performed by imported helpers.  A stale snapshot is
intentionally skipped: that is the #1055 disconnected-NinjaTrader condition,
not evidence of a broken copier pipeline.

Two deliberate refinements to the raw issue wording are safety-critical:
* master activity means ``matched_order`` plus ``matched_position`` executions,
  rather than an unspecified generic "master traded" marker;
* the peer gate uses observed copy health (mirror fills), not snapshot freshness,
  because snapshots continue arriving during a pure copier outage.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

_ALERT_TYPE = "dark-follower-liveness"
_WHOLE_HOST_SUBJECT = "__whole_copier_dark__"
_DEFAULT_STALE_MINUTES = 90
_DEFAULT_MIN_MASTER_FILLS = 1
_DEFAULT_REMINDER_MINUTES = 240
_NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class FollowerObservation:
    """One active follower and the bounded facts needed for pure evaluation."""

    account_name: str
    firm: str
    master_name: str
    snapshot_fresh: bool
    master_matched_fills: int
    own_mirror_fills: int


@dataclass(frozen=True)
class DarkFollowerFinding:
    """An isolated follower whose fresh copier path produced no mirror fill."""

    subject_id: str
    account_name: str
    firm: str
    master_name: str
    master_matched_fills: int


@dataclass(frozen=True)
class WholeHostFinding:
    """One aggregate condition when every qualifying follower is dark."""

    subject_id: str
    account_names: tuple[str, ...]


@dataclass(frozen=True)
class DarkFollowerEvaluation:
    """Pure result carrying findings plus all required SUMMARY counts."""

    isolated_findings: tuple[DarkFollowerFinding, ...]
    whole_host_finding: Optional[WholeHostFinding]
    followers_checked: int
    findings: int
    ok: int
    skipped_stale: int
    whole_host: bool


def _to_aware_utc(value: datetime) -> datetime:
    """Treat a defensive naive DB timestamp as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def session_start_for(now_utc: datetime) -> datetime:
    """Return the latest 09:30 America/New_York session boundary in UTC."""
    local_now = _to_aware_utc(now_utc).astimezone(_NEW_YORK)
    today_start = datetime.combine(local_now.date(), time(9, 30), tzinfo=_NEW_YORK)
    if local_now >= today_start:
        return today_start.astimezone(timezone.utc)
    return (today_start - timedelta(days=1)).astimezone(timezone.utc)


def evaluate_dark_followers(
    followers: list[FollowerObservation],
    min_master_fills: int,
    now_utc: datetime,
    session_start: datetime,
) -> DarkFollowerEvaluation:
    """Evaluate fresh followers without touching the database or wall clock.

    ``now_utc`` and ``session_start`` are explicit clock inputs so callers and
    tests cannot accidentally change the same-session boundary while evaluating.
    They are intentionally validated even though counts were loaded by the DB
    layer: an invalid supplied clock must fail loudly, never silently widen a
    money-adjacent monitoring window.
    """
    if min_master_fills <= 0:
        raise ValueError("min_master_fills must be > 0")
    if _to_aware_utc(now_utc) < _to_aware_utc(session_start):
        raise ValueError("now_utc must not precede session_start")

    skipped_stale = 0
    qualifying: list[FollowerObservation] = []
    for follower in followers:
        if not follower.snapshot_fresh:
            skipped_stale += 1
        elif follower.master_matched_fills >= min_master_fills:
            qualifying.append(follower)
        else:
            # The master did not trade enough to prove the copier had work.
            continue

    dark = [follower for follower in qualifying if follower.own_mirror_fills == 0]
    healthy = [follower for follower in qualifying if follower.own_mirror_fills >= 1]
    if dark and healthy:
        isolated = tuple(
            DarkFollowerFinding(
                subject_id=follower.account_name,
                account_name=follower.account_name,
                firm=follower.firm,
                master_name=follower.master_name,
                master_matched_fills=follower.master_matched_fills,
            )
            for follower in dark
        )
        whole_host_finding = None
    elif dark:
        isolated = ()
        whole_host_finding = WholeHostFinding(
            subject_id=_WHOLE_HOST_SUBJECT,
            account_names=tuple(follower.account_name for follower in dark),
        )
    else:
        isolated = ()
        whole_host_finding = None

    finding_count = len(isolated) + (1 if whole_host_finding is not None else 0)
    # A qualifying dark follower is not OK even when consolidated into one alarm.
    ok = len(followers) - skipped_stale - len(dark)
    return DarkFollowerEvaluation(
        isolated_findings=isolated,
        whole_host_finding=whole_host_finding,
        followers_checked=len(followers),
        findings=finding_count,
        ok=ok,
        skipped_stale=skipped_stale,
        whole_host=whole_host_finding is not None,
    )


def _row_value(row: object, field: str) -> object:
    """Validate a SQLAlchemy row has the expected selected field."""
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"dark-follower query returned malformed row: missing {field}")
    return mapping[field]


def load_active_followers(
    account_name: Optional[str],
    stale_minutes: int,
    now_utc: datetime,
    session_start: datetime,
) -> list[FollowerObservation]:
    """Read active follower copy-health facts using bounded LATERAL subqueries.

    SQLAlchemy's synchronous ``execute`` does not expose a portable per-query
    timeout here; the wrapper's ``timeout`` command bounds this process at 60s
    by default, and the query is restricted to the small active follower fleet.
    """
    from sqlalchemy import text
    from src.database.connection import get_db

    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    query = text(f"""
        SELECT pfa.account_name,
               COALESCE(pfa.firm, 'unknown') AS firm,
               -- EFFECTIVE sim-master account = COALESCE(broker_account_name, name),
               -- the same override the executor (executor.py:1314) and the sibling
               -- overnight_follower_heartbeat.py resolve. A seat with a
               -- broker_account_name override (e.g. sa.name='SimCT-Apex-3' but
               -- broker='SimCT-Apex3', the documented name quirk) records its master
               -- fills in nt_executions under the BROKER name; matching on sa.name
               -- alone would read ZERO master fills, never qualify, and silently
               -- exclude that live seat from dark-follower monitoring forever (fail-OPEN).
               COALESCE(sa.broker_account_name, sa.name) AS master_name,
               latest_snapshot.received_at,
               master_fills.fill_count AS master_matched_fills,
               mirror_fills.fill_count AS own_mirror_fills
          FROM prop_farm_accounts pfa
          JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
          LEFT JOIN LATERAL (
              SELECT nas.received_at
                FROM nt_account_snapshots nas
               WHERE nas.account_name = pfa.account_name
               ORDER BY nas.received_at DESC NULLS LAST
               LIMIT 1
          ) latest_snapshot ON TRUE
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM nt_executions ne
               WHERE ne.account = COALESCE(sa.broker_account_name, sa.name)
                 AND ne.classification IN ('matched_order', 'matched_position')
                 AND ne.nt_time >= :session_start
          ) master_fills ON TRUE
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM nt_executions ne
               WHERE ne.account = pfa.account_name
                 AND ne.classification = 'mirror'
                 AND ne.nt_time >= :session_start
          ) mirror_fills ON TRUE
         WHERE pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received')
           AND pfa.account_name IS NOT NULL
           {account_clause}
         ORDER BY pfa.account_name
    """)
    params: dict[str, object] = {"session_start": _to_aware_utc(session_start)}
    if account_name:
        params["account_name"] = account_name
    with get_db() as db:
        rows = db.execute(query, params).fetchall()

    observations: list[FollowerObservation] = []
    for row in rows:
        name = _row_value(row, "account_name")
        firm = _row_value(row, "firm")
        master = _row_value(row, "master_name")
        received_at = _row_value(row, "received_at")
        master_count = _row_value(row, "master_matched_fills")
        mirror_count = _row_value(row, "own_mirror_fills")
        if not all(isinstance(value, str) and value for value in (name, firm, master)):
            raise RuntimeError("dark-follower query returned blank account, firm, or master")
        if received_at is not None and not isinstance(received_at, datetime):
            raise RuntimeError("dark-follower query returned non-datetime received_at")
        if (not isinstance(master_count, int) or isinstance(master_count, bool)
                or not isinstance(mirror_count, int) or isinstance(mirror_count, bool)
                or master_count < 0 or mirror_count < 0):
            raise RuntimeError("dark-follower query returned invalid fill count")
        snapshot_fresh = (
            received_at is not None
            and (now_utc - _to_aware_utc(received_at)).total_seconds() <= stale_minutes * 60
        )
        observations.append(FollowerObservation(
            account_name=name,
            firm=firm,
            master_name=master,
            snapshot_fresh=snapshot_fresh,
            master_matched_fills=master_count,
            own_mirror_fills=mirror_count,
        ))
    return observations


def _dedup_helpers() -> tuple[object, object, object, object]:
    """Lazily import the existing canonical dedup bookkeeping helpers."""
    from src.live._alert_dedup import (
        acknowledge_sync,
        classify_fire_sync,
        list_open_subjects_sync,
        record_fire_sync,
    )
    return classify_fire_sync, record_fire_sync, list_open_subjects_sync, acknowledge_sync


def run(
    stale_minutes: int,
    min_master_fills: int,
    reminder_minutes: int,
    dry_run: bool,
    account_name: Optional[str],
    now_utc: Optional[datetime] = None,
) -> tuple[int, dict[str, object]]:
    """Load, evaluate, deduplicate, and return a JSON-ready monitor result."""
    now = _to_aware_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
    session_start = session_start_for(now)
    followers = load_active_followers(account_name, stale_minutes, now, session_start)
    evaluation = evaluate_dark_followers(followers, min_master_fills, now, session_start)
    current = list(evaluation.isolated_findings)
    if evaluation.whole_host_finding is not None:
        current.append(evaluation.whole_host_finding)

    surfaced: list[object] = []
    resolved: list[str] = []
    suppressed_dedup = 0
    if dry_run:
        # Strict dry-run contract: no classify, record, list, or acknowledge call.
        surfaced = current
    else:
        classify_fire, record_fire, list_open, acknowledge = _dedup_helpers()
        for finding in current:
            subject_id = getattr(finding, "subject_id")
            classification = classify_fire(_ALERT_TYPE, subject_id, reminder_minutes)
            if classification in ("new", "reminder"):
                surfaced.append(finding)
                record_fire(_ALERT_TYPE, subject_id)
            elif classification == "suppressed":
                suppressed_dedup += 1
            else:
                raise RuntimeError(f"unexpected alert dedup classification: {classification!r}")
        current_subjects = {getattr(finding, "subject_id") for finding in current}
        for subject_id in list_open(_ALERT_TYPE):
            if subject_id not in current_subjects:
                acknowledge(_ALERT_TYPE, subject_id)
                resolved.append(subject_id)

    payload: dict[str, object] = {
        "followers_checked": evaluation.followers_checked,
        "findings": len(surfaced),
        "ok": evaluation.ok,
        "errors": 0,
        "skipped_stale": evaluation.skipped_stale,
        "whole_host": evaluation.whole_host,
        "suppressed_dedup": suppressed_dedup,
        "session_start": session_start.isoformat(),
        "surfaced": surfaced,
        "resolved": resolved,
    }
    return 0, payload


def _positive_int(value: str) -> Optional[int]:
    """Parse a positive CLI integer without an argparse pre-contract exit."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _error(message: str) -> int:
    """Emit the fixed fail-closed producer contract exactly once."""
    print(f"🚨 ALARM: dark-follower-liveness ERROR (fail-closed): {message}")
    print("SUMMARY: followers_checked=0 findings=0 ok=0 errors=1")
    return 1


def _output_lines(payload: dict[str, object], include_json: bool) -> list[str]:
    """Build all producer lines before writing, preserving the one-SUMMARY contract."""
    session_start = payload["session_start"]
    lines: list[str] = []
    surfaced = payload["surfaced"]
    if not isinstance(surfaced, list):
        raise RuntimeError("internal payload has non-list surfaced findings")
    for finding in surfaced:
        if isinstance(finding, DarkFollowerFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness DARK_FOLLOWER "
                f"account={finding.account_name} firm={finding.firm} "
                f"master={finding.master_name} master_fills={finding.master_matched_fills} "
                f"session_start={session_start}"
            )
        elif isinstance(finding, WholeHostFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness WHOLE_COPIER_DARK "
                f"dark_count={len(finding.account_names)} "
                f"accounts={','.join(finding.account_names)} session_start={session_start}"
            )
        else:
            raise RuntimeError("internal payload contained an unknown finding")
    resolved = payload["resolved"]
    if not isinstance(resolved, list) or not all(isinstance(item, str) for item in resolved):
        raise RuntimeError("internal payload has invalid resolved subjects")
    lines.extend(f"✅ RESOLVED: dark-follower-liveness account={subject_id}" for subject_id in resolved)
    summary = (f"SUMMARY: followers_checked={payload['followers_checked']} "
               f"findings={payload['findings']} ok={payload['ok']} errors={payload['errors']}")
    if payload["skipped_stale"]:
        summary += f" skipped_stale={payload['skipped_stale']}"
    if payload["whole_host"]:
        summary += " whole_host=1"
    if payload["suppressed_dedup"]:
        summary += f" suppressed_dedup={payload['suppressed_dedup']}"
    lines.append(summary)
    if include_json:
        serializable = dict(payload)
        serializable["surfaced"] = [finding.__dict__ for finding in surfaced]
        lines.append(json.dumps(serializable, default=str))
    return lines


def main() -> int:
    """Parse CLI controls and map every orchestration exception to fail-closed."""
    parser = argparse.ArgumentParser(description="Detect connected dark copier followers (#1057).")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--min-master-fills", default=os.getenv(
        "DARK_FOLLOWER_MIN_MASTER_FILLS", str(_DEFAULT_MIN_MASTER_FILLS)))
    parser.add_argument("--stale-minutes", default=os.getenv(
        "DARK_FOLLOWER_STALE_MINUTES", str(_DEFAULT_STALE_MINUTES)))
    parser.add_argument("--reminder-minutes", default=str(_DEFAULT_REMINDER_MINUTES))
    parser.add_argument("--account-name", default=None)
    args = parser.parse_args()

    if os.getenv("DARK_FOLLOWER_LIVENESS_ENABLED") == "0":
        print("SUMMARY: followers_checked=0 findings=0 ok=0 errors=0 (disabled)")
        return 0

    stale_minutes = _positive_int(args.stale_minutes)
    min_master_fills = _positive_int(args.min_master_fills)
    reminder_minutes = _positive_int(args.reminder_minutes)
    if stale_minutes is None or min_master_fills is None or reminder_minutes is None:
        return _error("invalid config (stale/min-master/reminder minutes must be > 0)")

    try:
        _, payload = run(stale_minutes, min_master_fills, reminder_minutes,
                         args.dry_run, args.account_name)
        lines = _output_lines(payload, args.json)
    except Exception as exc:  # Monitoring cannot prove safety after any read failure.
        return _error(str(exc))

    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
