#!/usr/bin/env python3
"""R1 repeat-alert killer — chronic alerts become tracked issues (#1311).

Part of the notification-hygiene epic #1309, built on the ``alert_fires`` log
that the #1310 chokepoint (``scripts/notify.py``) writes.

An alert that fires eleven times is not a notification. It is a bug that has
been reported eleven times and fixed zero times. Dedup only suppresses
*duplicates inside a window*; a once-nightly alert that recurs for a month is
never a duplicate and never gets escalated either. This routine escalates it:
any ``(alert_type, subject_id)`` firing more than ``--threshold`` times in the
trailing ``--window-days`` becomes ONE GitHub issue carrying its full fire
history.

Posture
-------
* **Read-only against Postgres.** The session is opened read-only and the only
  statement is a SELECT. The only writes this program performs anywhere are
  ``gh issue create`` and (rarely) ``gh issue comment``.
* **Fail CLOSED on filing.** If the "does an issue already exist?" lookup
  cannot be answered (no ``gh``, auth failure, API timeout), the candidate is
  SKIPPED, not filed. The failure mode this routine must never have is spamming
  the tracker — that is the very problem it was built to solve.
* **One issue per (alert_type, subject_id), forever.** Idempotency is enforced
  by a hidden marker in the issue body. Both marker fields are percent-encoded
  (:func:`encode_marker_field`) so no alert name can inject the ``-->``
  terminator or the ``:`` separator, and the lookup reads issue BODIES rather
  than GitHub search — the search index does not reliably match text inside
  HTML comments, and a missed marker means a duplicate filing.
* **Closed issues still count (#1857).** Scanning only OPEN bodies made a
  human close look like "never tracked", so the next nightly run minted
  #1844/#1847/#1848 off keys closed the previous afternoon. A closed marker
  whose last fire is at or before ``closedAt`` + 1h is skipped; a later fire
  reopens the original. Acked ``alert_dedup.ack_at`` keys are skipped too.

Grouping
--------
The reference query from #1311 is::

    SELECT alert_type, subject_id, severity, count(*) AS fires,
           min(fired_at) AS first_seen, max(fired_at) AS last_seen,
           count(*) FILTER (WHERE delivered) AS delivered_fires
    FROM alert_fires
    WHERE fired_at > now() - interval '7 days'
      AND COALESCE(outcome, 'actionable') NOT IN
          ('expected_suppressed', 'benign_close_lag')
    GROUP BY alert_type, subject_id, severity HAVING count(*) > 3
    ORDER BY count(*) DESC;

The V5.4 outcome filter (#1802/#1781) keeps deliberately non-actionable fires
— forward-test suppression and benign close lag — out of the chronic count.
NULL outcome is unclassified and stays selectable (fail-open), so an
unclassified silent failure still escalates.

Those SQL semantics are the starting point, but :func:`group_fires` applies
spread and severity gates on top of them. One pass then produces the counts,
the per-day histogram and the ``source`` breakdown from a single source of
truth — and the grouping is unit-testable without a database.

Gating
------
Issue #1447 prevents two false chronic-alert shapes: sub-minute manual/test
bursts contaminating a window, and routine DIGEST/INFO status notifications
turning into bug reports. Groups pass, in order, the exclusion list, severity
filter (CRITICAL/WARNING by default), per-UTC-minute burst collapse (at most
two fires per minute by default), strict threshold, and a three-distinct-day
floor. This preserves genuinely recurring fault alerts while making the
dry-run candidate list auditable.

Issue #1781 adds two further gates on top. First, only fires whose outcome
(classified by ``scripts/alert_outcome.py``; derived at read time for legacy
rows) is actionable or unclassified count toward every numeric gate —
lifecycle start/progress/success/resolved notifications, forward-test
suppression and benign close lag are excluded from gating and survive only as
a display stat. Second, candidate subjects whose first actionable fires chain
together within a tight window are aggregated into ONE ``[alert-incident]``
issue (via ``scripts/alert_incidents.py``) carrying the full affected-subject
list; absorbed per-strategy keys are neither filed nor count-commented while
the incident is open.

Usage::

    python3 scripts/repeat_alert_killer.py --dry-run          # review first
    python3 scripts/repeat_alert_killer.py --limit 5          # live

Exit: 0 on an error-free run; 1 for infrastructure or per-candidate GitHub errors.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

from alert_incidents import Incident, correlate as correlate_incidents
from alert_outcome import (
    NON_ACTIONABLE_OUTCOMES,
    OUTCOME_UNCLASSIFIED,
    outcome_sql,
)
from alert_triage_github import (
    ISSUE_SCAN_JSON_FIELDS,
    TrackedIssue,
    is_closed_stale,
    issue_number as parse_issue_number,
    post_json,
    tracked_issue_from_gh,
)

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent

# This routine's own alert_type. Excluded from candidates by default: the
# wrapper notifies through scripts/notify.sh, which appends an alert_fires row
# per run, so a nightly timer would otherwise cross the threshold in four days
# and file an issue about itself.
ALERT_TYPE = "repeat-alert-killer"

DEFAULT_WINDOW_DAYS = 7
DEFAULT_THRESHOLD = 3
DEFAULT_LIMIT = 5
DEFAULT_GROWTH_FACTOR = 2.0
DEFAULT_MAX_ROWS = 200_000
DEFAULT_MIN_DISTINCT_DAYS = 3
DEFAULT_MAX_FIRES_PER_MINUTE = 2
DEFAULT_ESCALATE_SEVERITIES = ("CRITICAL", "WARNING")
DEFAULT_REPO = os.environ.get("RALPH_REPO", "jdrolls/ralph-trades-v3")

# alert_incidents.correlate() defaults (#1781): a burst becomes ONE incident
# when at least this many candidate subjects' first actionable fires chain
# together with at most this gap between consecutive firsts.
DEFAULT_INCIDENT_MIN_SUBJECTS = 5
DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES = 15
DEFAULT_INCIDENT_CLUSTER_GAP = timedelta(minutes=DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES)

GH_BIN = os.environ.get("RALPH_GH_BIN", "gh")
GH_TIMEOUT_SECONDS = 60
# Two listings per run (open + closed), matched locally by exact marker.
# Two reasons this is not `--search`:
#   * GitHub's search index does not reliably match text inside HTML comments,
#     so a marker that exists can come back as "no hits" — a duplicate filing.
#   * The issues API is immediately consistent; the search index is not, so an
#     issue filed seconds ago is invisible to search for minutes. That is
#     exactly the window two back-to-back runs live in.
# `critical_alert_promoter.py` (#1312) reaches the same conclusion and scans the
# same way; the two routines must agree or #1311's issues become invisible to
# #1312 and every chronic CRITICAL gets tracked twice.
# Closed scan (#1857): a human close must not look like "never tracked".
GH_OPEN_ISSUE_SCAN_LIMIT = 500
GH_CLOSED_ISSUE_SCAN_LIMIT = 500

# Marker fields are percent-encoded (see encode_marker_field), so they are drawn
# from [A-Za-z0-9._~%-] and nothing else. The pattern can therefore neither be
# truncated by an injected "-->" (">" is always encoded) nor mis-split by an
# injected ":" (":" is always encoded).
MARKER_FIELD_PATTERN = r"[A-Za-z0-9._~%-]*"
MARKER_RE = re.compile(
    rf"<!--\s*routine:repeat-alert:({MARKER_FIELD_PATTERN}):({MARKER_FIELD_PATTERN})\s*-->"
)
CRITICAL_TRACKING_MARKER_RE = re.compile(
    rf"<!--\s*routine:critical-alert:({MARKER_FIELD_PATTERN}):({MARKER_FIELD_PATTERN})\s*-->"
)
INCIDENT_MARKER_RE = re.compile(
    rf"<!--\s*routine:alert-incident:({MARKER_FIELD_PATTERN}):({MARKER_FIELD_PATTERN})\s*-->"
)

HISTOGRAM_BAR_WIDTH = 24
HISTOGRAM_MAX_ROWS = 45

COUNT_MARKER_RE = re.compile(r"routine:repeat-alert-count:(\d+)")

FIRES_SQL = f"""
    SELECT alert_type, subject_id, severity, fired_at, delivered, source,
           ({outcome_sql("af")}) AS outcome
    FROM alert_fires af
    WHERE fired_at > now() - make_interval(days => %s)
      -- #1802/#1781: classified expected-suppression and benign close lag are
      -- forensic, not actionable; filtered here for NEW rows (stored literal).
      -- LEGACY rows (outcome NULL) pass this clause and are classified at read
      -- time by the derivation above, then excluded from gating in
      -- group_fires_detailed — an unclassified verdict stays selectable
      -- (fail-open/closed-equivalent: it pages).
      AND COALESCE(outcome, 'actionable') NOT IN ('expected_suppressed', 'benign_close_lag')
      -- #1857: an explicit ack_at stamp means a human handled this key.
      -- R2 already skipped these; R1 did not, which re-filed #1847/#1848.
      AND NOT EXISTS (
            SELECT 1
              FROM alert_dedup ad
             WHERE ad.alert_type = af.alert_type
               AND ad.subject_id = af.subject_id
               AND ad.ack_at IS NOT NULL
          )
    ORDER BY fired_at DESC
    LIMIT %s
"""


def _warn(message: str) -> None:
    """Single stderr channel. Never raises."""
    try:
        print(f"repeat-alert-killer: {message}", file=sys.stderr, flush=True)
    except Exception:  # pragma: no cover - stderr closed
        pass


# ─── model ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RepeatCandidate:
    """One chronic ``(alert_type, subject_id, severity)`` group in the window."""

    alert_type: str
    subject_id: str
    severity: str
    fires: int
    first_seen: datetime
    last_seen: datetime
    delivered_fires: int
    histogram: tuple[tuple[date, int], ...]
    sources: tuple[tuple[str, int], ...]
    # -1 means no collapse was supplied. Keep one canonical count for every
    # decision so a burst cannot be filtered one way and described another.
    effective_fires: int = -1
    # #1781: lifecycle/suppressed rows observed for this key but excluded from
    # every gate. Display-only — evidence stays visible without promoting it.
    lifecycle_or_suppressed: int = 0

    def __post_init__(self) -> None:
        if self.effective_fires == -1:
            object.__setattr__(self, "effective_fires", self.fires)

    @property
    def suppressed_fires(self) -> int:
        """Fires that were logged but never confirmed delivered."""
        return self.fires - self.delivered_fires

    @property
    def is_critical(self) -> bool:
        return self.severity.strip().upper() == "CRITICAL"

    @property
    def distinct_days(self) -> int:
        return len(self.histogram)

    @property
    def burst_suppressed_fires(self) -> int:
        return self.fires - self.effective_fires


@dataclass(frozen=True)
class GroupingStats:
    """Audit trail for every gate applied to a window grouping run."""

    groups: int
    severity_dropped: int
    threshold_dropped: int
    spread_dropped: int
    burst_suppressed_fires: int
    escalate_severities: tuple[str, ...]
    min_distinct_days: int
    max_fires_per_minute: int
    # #1781: window rows excluded from gating because their outcome is not
    # actionable (lifecycle_*, expected_suppressed, benign_close_lag).
    lifecycle_or_suppressed: int = 0
    # (alert_type, subject_id) -> every actionable fire timestamp in the
    # window across ALL groups (candidates and sub-gate alike). Incident
    # planning expands an incident's affected-subject list from it.
    actionable_fires_by_subject: Mapping[tuple[str, str], tuple[datetime, ...]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class AffectedSubject:
    """One subject inside an incident's expanded blast radius (#1781)."""

    subject_id: str
    actionable_fires: int
    first_fired: datetime
    last_fired: datetime


# ─── database (read-only) ──────────────────────────────────────────────────


def db_connect():
    """psycopg2 connection using the repo-wide env convention (lazy import)."""
    import psycopg2  # type: ignore  # lazy: this module imports without it

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def fetch_fires(conn, window_days: int, max_rows: int = DEFAULT_MAX_ROWS) -> tuple[list[tuple], bool]:
    """Return ``(rows, truncated)`` for the trailing ``window_days``.

    Newest-first with a hard LIMIT so a pathological alert storm cannot make
    this routine the next outage. ``truncated`` is True when the cap was hit,
    which means older fires are missing and counts are a LOWER bound.
    """
    try:
        conn.set_session(readonly=True)
    except Exception as exc:  # older drivers / pooled connections
        _warn(f"could not force a read-only session ({exc}); the SELECT is still the only statement")
    with conn.cursor() as cur:
        cur.execute(FIRES_SQL, (int(window_days), int(max_rows)))
        rows = list(cur.fetchall())
    return rows, len(rows) >= int(max_rows)


def fetch_acked_keys(conn) -> set[tuple[str, str]]:
    """Return ``(alert_type, subject_id)`` pairs with an explicit ``ack_at``.

    Fail CLOSED if ``alert_dedup`` is missing — same posture as R2. Filing a
    chronic issue for a key a human already acked is the #1847/#1848 treadmill.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.alert_dedup')")
        row = cur.fetchone()
        if not row or row[0] is None:
            raise RuntimeError(
                "alert_dedup table is missing — cannot honour the ack_at skip. "
                "Apply scripts/migrate_v4-1-38_alert_dedup.sql before running."
            )
        cur.execute(
            "SELECT alert_type, subject_id FROM alert_dedup WHERE ack_at IS NOT NULL"
        )
        return {(str(alert_type), str(subject_id)) for alert_type, subject_id in cur.fetchall()}


# ─── grouping (pure) ───────────────────────────────────────────────────────


def _as_utc(value: Any) -> datetime:
    """Normalise a ``fired_at`` to an aware UTC datetime. Raises on garbage."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError(f"fired_at is not a timestamp: {value!r}")
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _as_bool(value: Any) -> bool:
    """Postgres booleans arrive as bool; text cursors can hand back 't'/'f'."""
    if isinstance(value, str):
        return value.strip().lower() in {"t", "true", "1", "yes", "y"}
    return bool(value)


def _unpack(row: Any) -> tuple[str, str, str, datetime, bool, str, str]:
    """Accept a psycopg2 tuple row or a mapping (DictCursor / test fixture).

    V5.4 (#1802/#1781) appends the outcome column: the 7th value is the
    classification selected by :data:`FIRES_SQL` (stored literal for new rows,
    legacy-derived by ``alert_outcome.outcome_sql`` for NULL rows). A missing
    or empty verdict falls to ``'unclassified'`` — fail-closed, i.e. treated
    as actionable by every gate.
    """
    if isinstance(row, Mapping):
        values = (
            row.get("alert_type"),
            row.get("subject_id"),
            row.get("severity"),
            row.get("fired_at"),
            row.get("delivered"),
            row.get("source"),
            row.get("outcome"),
        )
    elif isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
        if len(row) < 7:
            raise ValueError(f"alert_fires row has {len(row)} columns, expected 7")
        values = tuple(row[:7])
    else:
        raise ValueError(f"unsupported alert_fires row type: {type(row).__name__}")

    alert_type, subject_id, severity, fired_at, delivered, source, outcome = values
    return (
        str(alert_type),
        str(subject_id),
        str(severity).strip().upper(),
        _as_utc(fired_at),
        _as_bool(delivered),
        str(source) if source else "unknown",
        str(outcome).strip().lower() if outcome else OUTCOME_UNCLASSIFIED,
    )


def group_fires_detailed(
    rows: Iterable[Any],
    *,
    threshold: int = DEFAULT_THRESHOLD,
    exclude_alert_types: Iterable[str] = (),
    min_distinct_days: int = DEFAULT_MIN_DISTINCT_DAYS,
    max_fires_per_minute: int = DEFAULT_MAX_FIRES_PER_MINUTE,
    severities: Optional[Iterable[str]] = DEFAULT_ESCALATE_SEVERITIES,
) -> tuple[list[RepeatCandidate], GroupingStats]:
    """Group window rows and return candidates plus auditable gate statistics.

    Gate order is deliberate: exclude alert types, filter severity, collapse
    same-UTC-minute bursts, require ``effective_fires > threshold``, then
    require the distinct-day floor. It prevents #1447's burst contamination
    and routine status-notification false positives before filing can begin.

    #1781: only rows whose outcome is actionable or unclassified (fail-closed)
    feed any count — ``fires``, the per-minute burst map, the per-day
    histogram, delivery split and sources. Non-actionable rows (lifecycle_*,
    expected_suppressed, benign_close_lag) are excluded from gating entirely
    and surface only as the ``lifecycle_or_suppressed`` display counters.
    """
    excluded = {str(item).strip().lower() for item in exclude_alert_types if str(item).strip()}
    normalized_severities = (
        None if severities is None
        else tuple(sorted({str(item).strip().upper() for item in severities if str(item).strip()}))
    )
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    actionable_by_subject: dict[tuple[str, str], list[datetime]] = {}
    lifecycle_or_suppressed = 0

    for row in rows:
        alert_type, subject_id, severity, fired_at, delivered, source, outcome = _unpack(row)
        if alert_type.strip().lower() in excluded:
            continue
        # #1802/#1781: only the six KNOWN non-actionable literals are gate-exempt
        # (the SQL filters NEW stored rows; the derivation covers legacy NULL
        # rows; an UNKNOWN literal escalates — fail-closed). Non-actionable rows
        # surface only as the lifecycle_or_suppressed display counter — never a
        # gate drop, never candidate material.
        if outcome in NON_ACTIONABLE_OUTCOMES:
            lifecycle_or_suppressed += 1
        else:
            actionable_by_subject.setdefault((alert_type, subject_id), []).append(fired_at)
        key = (alert_type, subject_id, severity)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "fires": 0,
                "delivered": 0,
                "first_seen": fired_at,
                "last_seen": fired_at,
                "days": {},
                "minutes": {},
                "sources": {},
                "excluded": 0,
            }
            buckets[key] = bucket
        if outcome in NON_ACTIONABLE_OUTCOMES:
            bucket["excluded"] += 1
            continue
        bucket["fires"] += 1
        if delivered:
            bucket["delivered"] += 1
        if fired_at < bucket["first_seen"]:
            bucket["first_seen"] = fired_at
        if fired_at > bucket["last_seen"]:
            bucket["last_seen"] = fired_at
        day = fired_at.date()
        bucket["days"][day] = bucket["days"].get(day, 0) + 1
        minute = fired_at.replace(second=0, microsecond=0)
        bucket["minutes"][minute] = bucket["minutes"].get(minute, 0) + 1
        bucket["sources"][source] = bucket["sources"].get(source, 0) + 1

    candidates: list[RepeatCandidate] = []
    severity_dropped = threshold_dropped = spread_dropped = suppressed_total = 0
    for (alert_type, subject_id, severity), bucket in buckets.items():
        if normalized_severities is not None and severity not in normalized_severities:
            severity_dropped += 1
            continue
        if int(max_fires_per_minute) <= 0:
            effective_fires = bucket["fires"]
        else:
            effective_fires = sum(min(count, int(max_fires_per_minute)) for count in bucket["minutes"].values())
        if effective_fires <= int(threshold):
            threshold_dropped += 1
            continue
        if int(min_distinct_days) > 0 and len(bucket["days"]) < int(min_distinct_days):
            spread_dropped += 1
            continue
        candidate = RepeatCandidate(
            alert_type=alert_type,
            subject_id=subject_id,
            severity=severity,
            fires=bucket["fires"],
            first_seen=bucket["first_seen"],
            last_seen=bucket["last_seen"],
            delivered_fires=bucket["delivered"],
            histogram=tuple(sorted(bucket["days"].items())),
            sources=tuple(sorted(bucket["sources"].items(), key=lambda item: (-item[1], item[0]))),
            effective_fires=effective_fires,
            lifecycle_or_suppressed=bucket["excluded"],
        )
        candidates.append(candidate)
        suppressed_total += candidate.burst_suppressed_fires

    candidates.sort(
        key=lambda c: (-c.effective_fires, -c.last_seen.timestamp(), c.alert_type, c.subject_id, c.severity)
    )
    return candidates, GroupingStats(
        groups=len(buckets), severity_dropped=severity_dropped,
        threshold_dropped=threshold_dropped, spread_dropped=spread_dropped,
        burst_suppressed_fires=suppressed_total,
        escalate_severities=normalized_severities or (),
        min_distinct_days=int(min_distinct_days),
        max_fires_per_minute=int(max_fires_per_minute),
        lifecycle_or_suppressed=lifecycle_or_suppressed,
        actionable_fires_by_subject={
            key: tuple(sorted(moments)) for key, moments in actionable_by_subject.items()
        },
    )


def group_fires(
    rows: Iterable[Any],
    *,
    threshold: int = DEFAULT_THRESHOLD,
    exclude_alert_types: Iterable[str] = (),
    min_distinct_days: int = DEFAULT_MIN_DISTINCT_DAYS,
    max_fires_per_minute: int = DEFAULT_MAX_FIRES_PER_MINUTE,
    severities: Optional[Iterable[str]] = DEFAULT_ESCALATE_SEVERITIES,
) -> list[RepeatCandidate]:
    """Public candidate-only grouping entry point; see :func:`group_fires_detailed`."""
    candidates, _ = group_fires_detailed(
        rows, threshold=threshold, exclude_alert_types=exclude_alert_types,
        min_distinct_days=min_distinct_days, max_fires_per_minute=max_fires_per_minute,
        severities=severities,
    )
    return candidates


# ─── markers + rendering ───────────────────────────────────────────────────


def encode_marker_field(value: str) -> str:
    """Percent-encode one marker field so no input can corrupt the marker.

    ``quote(..., safe="")`` leaves only ``A-Za-z0-9_.-~`` alone and encodes every
    other byte — **including ``%`` itself** (as ``%25``). Three properties follow,
    and the idempotency guarantee rests on all three:

    * ``>`` becomes ``%3E``, so an injected ``-->`` can never terminate the HTML
      comment early. Without this, ``subject_id='seat--> x'`` made
      :data:`MARKER_RE` store a TRUNCATED marker while the lookup used the full
      one: a guaranteed index miss, and a duplicate issue filed EVERY run.
    * ``:`` becomes ``%3A``, so the field separator only ever appears BETWEEN
      fields. Without this, ``('copy_trade:divergence', 'seat-341')`` and
      ``('copy_trade', 'divergence:seat-341')`` rendered byte-identical markers
      and collapsed two distinct alerts into one tracking issue.
    * Encoding ``%`` keeps the map injective, so the two rules above cannot be
      defeated by pre-encoded input (``'a%3Ab'`` encodes to ``'a%253Ab'``,
      distinct from ``'a:b'`` -> ``'a%3Ab'``).

    Common alert names are unchanged (``engine-stopped`` -> ``engine-stopped``),
    so markers stay readable. ``critical_alert_promoter.py`` applies the same
    scheme; the two must stay byte-identical (#1312 precedence depends on it).
    """
    return quote(str(value), safe="")


def _render_marker(
    encoded_type: str, encoded_subject: str, *, namespace: str = "repeat-alert"
) -> str:
    """Single renderer, so write and lookup cannot drift apart."""
    return f"<!-- routine:{namespace}:{encoded_type}:{encoded_subject} -->"


def marker(alert_type: str, subject_id: str) -> str:
    """The hidden idempotency marker carried by every filed issue.

    Deliberately keyed on ``(alert_type, subject_id)`` and NOT severity: one
    chronic alert deserves exactly one tracking issue even if it fires at
    different severities across the window.
    """
    return _render_marker(encode_marker_field(alert_type), encode_marker_field(subject_id))


def incident_marker(alert_type: str, window_start: datetime) -> str:
    """Hidden idempotency marker for one correlated-burst incident (#1781).

    Byte-compatible with the per-key markers: same percent-encoding helper,
    same two-field layout. The subject field is the incident's ``window_start``
    in UTC as ``%Y%m%dT%H%M`` — the exact format ``critical_alert_promoter.py``
    (R2) writes, so either routine's marker index finds the other's issue and a
    burst is never tracked twice. Naive datetimes are interpreted as UTC
    (matching R2's renderer): a naive ``.astimezone()`` would assume host-local
    time and silently fork the marker format between the two routines.
    """
    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=timezone.utc)
    stamp = window_start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M")
    return _render_marker(encode_marker_field(alert_type), stamp, namespace="alert-incident")


def count_marker(fires: int) -> str:
    """Machine-readable fire count, used to measure growth between runs.

    BASIS INVARIANT (#1447): the number written here is ``effective_fires`` — the
    burst-collapsed count — and :func:`should_comment` compares against it on the
    same basis. Before #1447 this marker carried the RAW count, so a marker
    written by the old build and read by the new one would compare two different
    metrics and could hold a real escalation quiet (raw 20 recorded, effective 11
    current, silent until effective reaches 40).

    That mixed state cannot occur here: the routine ships disabled and has never
    filed, so no ``routine:repeat-alert-count`` marker exists in the tracker
    (verified against jdrolls/ralph-trades-v3, 2026-08-06 — zero ``[repeat-alert]``
    issues, and the #1447 dry-run reports ``existing=0``). Nothing to migrate, and
    no basis flag is worth carrying for an unreachable state.

    If a future change alters the basis again while filed issues DO exist, do not
    just change the number — version the marker key and teach
    :func:`parse_recorded_count` which basis it read, or the same silent-quiet bug
    lands for real.
    """
    return f"<!-- routine:repeat-alert-count:{int(fires)} -->"


def log_key(alert_type: str, subject_id: str) -> str:
    """Human-readable ``(alert_type, subject_id)`` label for log lines only.

    NOT a lookup key: marker matching goes through :func:`marker` alone. (This
    used to be ``search_token``, feeding ``gh issue list --search``; that lookup
    path is gone — see :data:`GH_OPEN_ISSUE_SCAN_LIMIT`.)
    """
    return f"{alert_type} / {subject_id}"


def parse_recorded_count(texts: Iterable[str]) -> Optional[int]:
    """Highest count marker across an issue body and its comments, or None."""
    best: Optional[int] = None
    for text in texts:
        if not text:
            continue
        for match in COUNT_MARKER_RE.finditer(str(text)):
            try:
                value = int(match.group(1))
            except ValueError:  # pragma: no cover - regex guarantees digits
                continue
            if best is None or value > best:
                best = value
    return best


def should_comment(fires: int, recorded: Optional[int], growth_factor: float) -> bool:
    """Comment only on MATERIAL growth — never on every run.

    A routine that comments nightly has reproduced the exact fatigue it exists
    to remove. Unknown prior count (marker edited away) means stay silent.
    """
    if recorded is None or recorded <= 0:
        return False
    return fires > recorded and fires >= recorded * float(growth_factor)


def render_histogram(candidate: RepeatCandidate, window_start: date, window_end: date) -> str:
    """Per-day fire histogram over the whole window, zero-days included."""
    counts = dict(candidate.histogram)
    days: list[date] = []
    cursor = window_start
    while cursor <= window_end:
        days.append(cursor)
        cursor += timedelta(days=1)
    for day in counts:
        if day not in days:
            days.append(day)
    days = sorted(set(days))

    omitted = 0
    if len(days) > HISTOGRAM_MAX_ROWS:
        omitted = len(days) - HISTOGRAM_MAX_ROWS
        days = days[-HISTOGRAM_MAX_ROWS:]

    peak = max([count for count in counts.values()] or [0])
    lines: list[str] = []
    if omitted:
        lines.append(f"({omitted} older day(s) omitted)")
    for day in days:
        count = counts.get(day, 0)
        if count and peak:
            width = max(1, round(count / peak * HISTOGRAM_BAR_WIDTH))
        else:
            width = 0
        lines.append(f"{day.isoformat()} | {'#' * width} {count}")
    return "\n".join(lines)


def build_issue_title(candidate: RepeatCandidate, window_days: int) -> str:
    return (
        f"[repeat-alert] {candidate.alert_type} / {candidate.subject_id} "
        f"fired {candidate.effective_fires}x in {window_days}d"
    )


def issue_labels(candidate: RepeatCandidate) -> list[str]:
    """``reliability`` always; ``P1`` for CRITICAL, otherwise ``P2``."""
    return ["reliability", "P1" if candidate.is_critical else "P2"]


def build_issue_body(
    candidate: RepeatCandidate,
    *,
    window_days: int,
    threshold: int,
    now: datetime,
    max_fires_per_minute: int = DEFAULT_MAX_FIRES_PER_MINUTE,
    min_distinct_days: int = DEFAULT_MIN_DISTINCT_DAYS,
) -> str:
    window_end = now.astimezone(timezone.utc).date()
    window_start = window_end - timedelta(days=int(window_days) - 1)
    sources = "\n".join(f"- `{name}` ({count})" for name, count in candidate.sources) or "- (none recorded)"
    recurrence_note = (
        f"The count is burst-collapsed: at most {max_fires_per_minute} fires per UTC\n"
        f"minute count, and this group cleared the {min_distinct_days}-distinct-day floor."
        if max_fires_per_minute > 0 else
        f"Burst collapse was disabled for this run, and this group cleared the\n"
        f"{min_distinct_days}-distinct-day floor."
    )
    return f"""Filed automatically by `scripts/repeat_alert_killer.py` (R1 routine). Part of #1309.

This alert has fired repeatedly without being fixed. It is a bug report, not a
notification. Dedup never suppressed it because the repeats fall outside any
dedup window.

| Field | Value |
|---|---|
| Alert type | `{candidate.alert_type}` |
| Subject | `{candidate.subject_id}` |
| Severity | `{candidate.severity}` |
| Fires ({window_days}d, burst-collapsed) | **{candidate.effective_fires}** (threshold: > {threshold}) |
| Raw fires (uncollapsed) | {candidate.fires} |
| Suppressed by burst collapse | {candidate.burst_suppressed_fires} (max {max_fires_per_minute}/minute) |
| Distinct days with >= 1 fire | {candidate.distinct_days} (floor: >= {min_distinct_days}) |
| First seen | {candidate.first_seen.isoformat()} |
| Last seen | {candidate.last_seen.isoformat()} |
| Delivered | {candidate.delivered_fires} |
| Not delivered (dropped, batched, deduped or send failure) | {candidate.suppressed_fires} |
| Lifecycle/suppressed fires (not counted, #1781) | {candidate.lifecycle_or_suppressed} |

### Fires per day (UTC)

```
{render_histogram(candidate, window_start, window_end)}
```

### Producing sources

{sources}

### What to do with this

Fix the underlying condition, or change the alert so it stops firing without a
human in the loop. Raising the dedup window is NOT a fix — it hides the count
without removing the cause. Closing this issue is a human decision. The
routine will not mint a second number while the close is sticky (no fire after
``closedAt`` + 1h, or an ``alert_dedup.ack_at`` stamp). A later fire reopens
this issue rather than filing a duplicate (#1857).

{recurrence_note} That makes it a recurring condition rather than one loop of a
script.

Data source: `alert_fires` (issue #1310 chokepoint, `scripts/notify.py`).

{marker(candidate.alert_type, candidate.subject_id)}
{count_marker(candidate.effective_fires)}
"""


def build_comment_body(candidate: RepeatCandidate, recorded: int, window_days: int) -> str:
    return f"""Fire count has materially grown: **{recorded} -> {candidate.effective_fires}** in the trailing {window_days} days.

- Last seen: {candidate.last_seen.isoformat()}
- Delivered / not delivered: {candidate.delivered_fires} / {candidate.suppressed_fires}

{count_marker(candidate.effective_fires)}
"""


# ─── incident aggregation (#1781) ──────────────────────────────────────────


def plan_incidents(
    candidates: Sequence[RepeatCandidate],
    actionable_fires_by_subject: Mapping[tuple[str, str], Sequence[datetime]],
    *,
    min_subjects: int = DEFAULT_INCIDENT_MIN_SUBJECTS,
    cluster_gap: timedelta = DEFAULT_INCIDENT_CLUSTER_GAP,
) -> tuple[list[Incident], set[tuple[str, str]], dict[Incident, tuple[AffectedSubject, ...]]]:
    """Correlate candidate groups into incidents and expand their blast radius.

    ``candidates_by_type`` carries each candidate subject's FIRST actionable
    fire (``first_seen`` is actionable-only under #1781 gating);
    :func:`alert_incidents.correlate` chains those into incidents, and the
    absorbed ``(alert_type, subject)`` keys must not be filed or
    count-commented per-key this run.

    Expansion then widens each incident's subject list to EVERY subject of the
    same alert type — including sub-gate groups — with at least one actionable
    fire inside ``[window_start - cluster_gap, window_end + cluster_gap]``, so
    the filed body states the full blast radius (#1781: "retaining the full
    affected-subject list"; the 2026-09-02 burst had per-strategy keys below
    the filing threshold too).
    """
    earliest: dict[tuple[str, str], datetime] = {}
    for candidate in candidates:
        key = (candidate.alert_type, candidate.subject_id)
        known = earliest.get(key)
        if known is None or candidate.first_seen < known:
            earliest[key] = candidate.first_seen
    candidates_by_type: dict[str, list[tuple[str, datetime]]] = {}
    for (alert_type, subject_id), first_fired in earliest.items():
        candidates_by_type.setdefault(alert_type, []).append((subject_id, first_fired))

    incidents, absorbed = correlate_incidents(
        candidates_by_type, min_subjects=int(min_subjects), cluster_gap=cluster_gap,
    )

    affected: dict[Incident, tuple[AffectedSubject, ...]] = {}
    for incident in incidents:
        low = incident.window_start - cluster_gap
        high = incident.window_end + cluster_gap
        rows: list[AffectedSubject] = []
        for (alert_type, subject_id), fires in actionable_fires_by_subject.items():
            if alert_type != incident.alert_type:
                continue
            inside = sorted(fired for fired in fires if low <= fired <= high)
            if not inside:
                continue
            rows.append(AffectedSubject(subject_id, len(inside), inside[0], inside[-1]))
        rows.sort(key=lambda row: row.subject_id)
        affected[incident] = tuple(rows)
    return incidents, absorbed, affected


def incident_labels() -> list[str]:
    """Correlated bursts page at P1: they are one root cause, many subjects."""
    return ["reliability", "P1"]


def build_incident_title(incident: Incident, affected_count: int) -> str:
    n = int(affected_count) if affected_count else len(incident.subjects)
    return (
        f"[alert-incident] {incident.alert_type} — {n} subjects correlated burst "
        f"({incident.window_start:%Y-%m-%d %H:%M}–{incident.window_end:%H:%M} UTC)"
    )


def build_incident_body(
    incident: Incident,
    affected_rows: Sequence[AffectedSubject],
    *,
    min_subjects: int,
    cluster_gap: timedelta,
) -> str:
    gap_minutes = int(cluster_gap.total_seconds() // 60)
    subject_rows = "\n".join(
        f"| `{row.subject_id}` | {row.actionable_fires} | "
        f"{row.first_fired:%Y-%m-%d %H:%M} | {row.last_fired:%Y-%m-%d %H:%M} |"
        for row in affected_rows
    ) or "| (none) | 0 | — | — |"
    return f"""Filed automatically by `scripts/repeat_alert_killer.py` (R1 routine). Part of #1309.

## One incident, not a dozen bugs

Per #1781: when a pipeline breaks, every affected subject trips the same alert
within minutes of each other. Filing one issue per subject buries the single
root cause under per-strategy noise and splits the remediation conversation
across a dozen threads — the #1748–#1756 / #1766–#1768 failure mode. This
burst of `{incident.alert_type}` clears the correlation gate ({min_subjects}+
subjects whose first actionable fires chain within {gap_minutes} minutes), so
it is tracked here as ONE incident.

While this incident is open, the per-strategy keys inside its window are
deliberately NOT filed and NOT count-commented by the repeat-alert routine.

| Field | Value |
|---|---|
| Alert type | `{incident.alert_type}` |
| Correlated window (UTC) | {incident.window_start:%Y-%m-%d %H:%M} – {incident.window_end:%H:%M} |
| Candidate subjects (cleared the repeat gates) | {len(incident.subjects)} |
| Affected subjects (incl. sub-gate, ±{gap_minutes} min) | {len(affected_rows)} |

### Affected subjects

Only fires classified actionable/unclassified count toward the gates (#1781);
lifecycle and suppressed rows are excluded from gating but remain visible in
`alert_fires`.

| Subject | Actionable fires in window | First fired (UTC) | Last fired (UTC) |
|---|---|---|---|
{subject_rows}

Closing this issue is a human decision. The routine will not mint a second
incident number while the close is sticky; a later correlated burst reopens
this issue (#1857). Incidents carry no growth count-comments.

{incident_marker(incident.alert_type, incident.window_start)}
"""


# ─── gh CLI seam (the only writes in this program) ─────────────────────────


def _run_gh(args: Sequence[str], *, timeout: int = GH_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    """Run ``gh`` and return ``(returncode, stdout, stderr)``. Never raises.

    Single seam for the whole program so tests can substitute a fake tracker.
    """
    try:
        completed = subprocess.run(
            [GH_BIN, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except FileNotFoundError:
        return 127, "", f"{GH_BIN} not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", f"{GH_BIN} timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, "", f"{GH_BIN} failed: {exc}"


def gh_available() -> bool:
    code, _, _ = _run_gh(["--version"], timeout=20)
    return code == 0


def _list_issues_for_state(
    repo: str, state: str, *, limit: int
) -> Optional[list]:
    """One ``gh issue list`` page, or ``None`` if the index cannot be trusted."""
    code, stdout, stderr = _run_gh(
        [
            "issue", "list",
            "--repo", repo,
            "--state", state,
            "--limit", str(limit),
            "--json", ISSUE_SCAN_JSON_FIELDS,
        ]
    )
    if code != 0:
        _warn(
            f"marker index unavailable for state={state} "
            f"({stderr.strip() or f'exit {code}'}); filing nothing this run"
        )
        return None
    try:
        items = json.loads(stdout or "[]")
    except Exception as exc:
        _warn(f"marker index returned invalid JSON for state={state} ({exc}); filing nothing this run")
        return None
    if not isinstance(items, list):
        _warn(f"marker index returned a non-list payload for state={state}; filing nothing this run")
        return None
    if len(items) >= limit:
        _warn(
            f"marker index hit its {limit}-issue {state} scan window — cannot prove an older "
            f"tracking issue does not exist; filing nothing this run"
        )
        return None
    return items


def _place_marker(
    index: dict[str, TrackedIssue], needle: str, tracked: TrackedIssue, *, overwrite_closed: bool
) -> None:
    existing = index.get(needle)
    if existing is None:
        index[needle] = tracked
        return
    if overwrite_closed and existing.state == "CLOSED" and tracked.is_open:
        index[needle] = tracked


def _index_markers_from_items(
    items: Sequence, *, overwrite_closed: bool, into: dict[str, TrackedIssue]
) -> None:
    """Fold one list page into ``into``.

    Repeat-alert and incident markers are primary. Critical-alert markers
    fill only when the key is not already held by an R1 issue — same
    setdefault rule as before #1857, so R1 wins when both exist.
    Open overwrites closed when ``overwrite_closed`` is true.
    """
    critical_fill: dict[str, TrackedIssue] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        tracked = tracked_issue_from_gh(dict(item))
        if tracked is None:
            continue
        body = str(item.get("body") or "")
        for encoded_type, encoded_subject in MARKER_RE.findall(body):
            _place_marker(
                into, _render_marker(encoded_type, encoded_subject), tracked,
                overwrite_closed=overwrite_closed,
            )
        for encoded_type, encoded_subject in CRITICAL_TRACKING_MARKER_RE.findall(body):
            _place_marker(
                critical_fill, _render_marker(encoded_type, encoded_subject), tracked,
                overwrite_closed=overwrite_closed,
            )
        for encoded_type, encoded_subject in INCIDENT_MARKER_RE.findall(body):
            _place_marker(
                into,
                _render_marker(encoded_type, encoded_subject, namespace="alert-incident"),
                tracked,
                overwrite_closed=overwrite_closed,
            )
    for needle, tracked in critical_fill.items():
        _place_marker(into, needle, tracked, overwrite_closed=overwrite_closed)


def load_marker_index(
    repo: str,
    *,
    limit: Optional[int] = None,
    open_limit: int = GH_OPEN_ISSUE_SCAN_LIMIT,
    closed_limit: int = GH_CLOSED_ISSUE_SCAN_LIMIT,
) -> Optional[dict[str, TrackedIssue]]:
    """Map ``marker -> TrackedIssue`` over open AND recently-closed issues.

    Built ONCE per run from two `gh issue list` calls (open, then closed),
    which read the issues API directly: immediately consistent, and no
    dependence on GitHub's search index (which does not reliably match text
    inside HTML comments). Bodies are matched locally by exact marker.

    ``None`` means the index CANNOT BE TRUSTED — gh failed, the payload was
    unusable, or either scan window was saturated. The caller treats that as
    fail-CLOSED and files nothing: filing a duplicate is the one failure this
    routine may never have.

    Open wins over closed for the same marker (a live tracker outranks a
    prior close). R2's critical-alert marker is indexed too so a one-off
    CRITICAL that later becomes chronic is reused, not doubled (#1312).

    ``limit`` is the shared cap used by older tests; when set it applies to
    both pages.
    """
    if limit is not None:
        open_limit = closed_limit = int(limit)
    open_items = _list_issues_for_state(repo, "open", limit=open_limit)
    if open_items is None:
        return None
    closed_items = _list_issues_for_state(repo, "closed", limit=closed_limit)
    if closed_items is None:
        return None

    index: dict[str, TrackedIssue] = {}
    _index_markers_from_items(closed_items, overwrite_closed=False, into=index)
    _index_markers_from_items(open_items, overwrite_closed=True, into=index)
    return index


def find_tracked_issue(
    alert_type: str,
    subject_id: str,
    *,
    index: Optional[Mapping[str, TrackedIssue]],
) -> tuple[str, Optional[TrackedIssue]]:
    """Return ``("found", hit)``, ``("absent", None)`` or ``("error", None)``.

    An exact marker match is the only accepted proof of existence, and
    ``index is None`` is an ``"error"`` — never an "absent" that would file a
    duplicate.
    """
    if index is None:
        _warn(f"issue lookup unavailable for {log_key(alert_type, subject_id)}: no trustworthy marker index")
        return "error", None
    hit = index.get(marker(alert_type, subject_id))
    if hit is None:
        return "absent", None
    return "found", hit


def find_open_issue(
    alert_type: str,
    subject_id: str,
    *,
    index: Optional[Mapping[str, TrackedIssue]],
) -> tuple[str, Optional[int]]:
    """Open-only wrapper kept for callers that still want a number."""
    status, hit = find_tracked_issue(alert_type, subject_id, index=index)
    if status != "found" or hit is None or not hit.is_open:
        return status if status != "found" else "absent", None
    return "found", hit.number


def fetch_issue_texts(number: int, *, repo: str) -> tuple[str, list[str]]:
    """Return ``(status, [body, *comment_bodies])`` for growth measurement."""
    code, stdout, stderr = _run_gh(
        ["issue", "view", str(number), "--repo", repo, "--json", "body,comments"]
    )
    if code != 0:
        _warn(f"issue view #{number} failed: {stderr.strip() or f'exit {code}'}")
        return "error", []
    try:
        payload = json.loads(stdout or "{}")
    except Exception as exc:
        _warn(f"issue view #{number} returned invalid JSON: {exc}")
        return "error", []
    texts = [str(payload.get("body") or "")]
    comments = payload.get("comments")
    if isinstance(comments, list):
        for comment in comments:
            if isinstance(comment, Mapping):
                texts.append(str(comment.get("body") or ""))
    return "ok", texts


def _with_body_file(body: str, build_args) -> tuple[int, str, str]:
    """Pass a body via ``--body-file`` — no shell quoting, no length ceiling."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
    try:
        handle.write(body)
        handle.close()
        return _run_gh(build_args(handle.name))
    finally:
        try:
            os.unlink(handle.name)
        except OSError as exc:  # a leaked temp file is harmless; a lost run is not
            _warn(f"could not remove temp body file {handle.name}: {exc}")


def create_issue(title: str, body: str, labels: Sequence[str], *, repo: str) -> tuple[str, Optional[int]]:
    """File one issue. Returns ``("created", number)`` or ``("error", None)``."""

    code, stdout, stderr = post_json(
        _run_gh, f"repos/{repo}/issues", {"title": title, "body": body, "labels": list(labels)},
    )
    if code != 0:
        _warn(f"issue create failed for {title!r}: {stderr.strip() or f'exit {code}'}")
        return "error", None
    try:
        return "created", parse_issue_number(stdout)
    except (ValueError, TypeError):
        _warn("issue create returned an invalid issue number; verify markers before retrying")
        return "error", None


def comment_issue(number: int, body: str, *, repo: str) -> str:
    """Comment on an existing issue. Returns ``"commented"`` or ``"error"``."""

    def build(path: str) -> list[str]:
        return ["issue", "comment", str(number), "--repo", repo, "--body-file", path]

    code, _, stderr = _with_body_file(body, build)
    if code != 0:
        _warn(f"issue comment on #{number} failed: {stderr.strip() or f'exit {code}'}")
        return "error"
    return "commented"


def reopen_issue(number: int, *, repo: str) -> str:
    """Reopen a closed tracking issue. Returns ``"reopened"`` or ``"error"``."""
    code, _, stderr = _run_gh(
        ["issue", "reopen", str(number), "--repo", repo]
    )
    if code != 0:
        _warn(f"issue reopen #{number} failed: {stderr.strip() or f'exit {code}'}")
        return "error"
    return "reopened"


def build_reopen_comment(candidate: RepeatCandidate, closed_at: Optional[datetime]) -> str:
    closed_label = closed_at.isoformat() if closed_at is not None else "unknown"
    return (
        f"## Relapse after close — {candidate.last_seen.isoformat()}\n\n"
        f"This signature fired again after the issue was closed ({closed_label}). "
        f"Reopened instead of filing a duplicate (#1857).\n\n"
        f"- Last seen: {candidate.last_seen.isoformat()}\n"
        f"- Effective fires in window: {candidate.effective_fires}\n"
        f"{count_marker(candidate.effective_fires)}\n"
    )


# ─── orchestration ─────────────────────────────────────────────────────────


def process(
    candidates: Sequence[RepeatCandidate],
    *,
    repo: str = DEFAULT_REPO,
    window_days: int = DEFAULT_WINDOW_DAYS,
    threshold: int = DEFAULT_THRESHOLD,
    limit: int = DEFAULT_LIMIT,
    growth_factor: float = DEFAULT_GROWTH_FACTOR,
    dry_run: bool = False,
    allow_comments: bool = True,
    max_fires_per_minute: int = DEFAULT_MAX_FIRES_PER_MINUTE,
    min_distinct_days: int = DEFAULT_MIN_DISTINCT_DAYS,
    now: Optional[datetime] = None,
    incidents: Sequence[Incident] = (),
    absorbed: Iterable[tuple[str, str]] = (),
    affected: Optional[Mapping[Incident, Sequence[AffectedSubject]]] = None,
    incident_min_subjects: int = DEFAULT_INCIDENT_MIN_SUBJECTS,
    incident_cluster_gap: timedelta = DEFAULT_INCIDENT_CLUSTER_GAP,
    acked: Iterable[tuple[str, str]] = (),
) -> tuple[dict[str, Any], list[str]]:
    """File/report at most ``limit`` issues. Returns ``(summary, lines)``.

    Never raises for a per-candidate failure: every gh error increments
    ``errors`` and the candidate is skipped. Filing is fail-CLOSED — an
    unanswerable existence lookup means "do not file".

    #1781: incidents are filed first and each consumes one unit of ``limit``;
    ``absorbed`` candidate keys get neither issues nor comments this run (the
    incident represents them), and incidents themselves are never
    count-commented — growth tracking stays per-key only.
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    # One immediately-consistent lookup for the whole run; see load_marker_index.
    # None means "not trustworthy" and every candidate then fails closed.
    index: Optional[Mapping[str, TrackedIssue]] = (
        load_marker_index(repo) if (candidates or incidents) else {}
    )
    absorbed_set = {(str(kind), str(subject)) for kind, subject in absorbed}
    acked_set = {(str(kind), str(subject)) for kind, subject in acked}
    affected_map: Mapping[Incident, Sequence[AffectedSubject]] = affected or {}
    lines: list[str] = []
    filed = 0
    create_attempts = 0
    commented = 0
    existing = 0
    skipped_closed = 0
    skipped_acked = 0
    reopened = 0
    deferred = 0
    collisions = 0
    errors = 0

    for incident in incidents:
        needle = incident_marker(incident.alert_type, incident.window_start)
        window_log = (
            f"{incident.window_start:%Y-%m-%d %H:%M}–{incident.window_end:%H:%M} UTC"
        )
        if index is None:
            errors += 1
            lines.append(
                f"SKIP lookup-failed incident type={incident.alert_type} window={window_log} "
                "(fail-closed: not filing)"
            )
            continue
        hit = index.get(needle)
        if hit is not None and hit.is_open:
            existing += 1
            lines.append(
                f"EXISTS #{hit.number} incident type={incident.alert_type} window={window_log} "
                "(already tracked; incidents carry no growth comments)"
            )
            continue
        if hit is not None and not hit.is_open:
            last_fired = incident.window_end
            if is_closed_stale(last_fired, hit.closed_at):
                skipped_closed += 1
                lines.append(
                    f"SKIP closed-stale #{hit.number} incident type={incident.alert_type} "
                    f"window={window_log} (no relapse after close; not re-filing)"
                )
                continue
            if create_attempts >= int(limit):
                deferred += 1
                lines.append(
                    f"DEFERRED reopen #{hit.number} incident type={incident.alert_type} "
                    f"window={window_log} (limit={limit} reached)"
                )
                continue
            create_attempts += 1
            if dry_run:
                reopened += 1
                lines.append(
                    f"WOULD REOPEN #{hit.number} incident type={incident.alert_type} "
                    f"window={window_log} (relapse after close)"
                )
                continue
            if reopen_issue(hit.number, repo=repo) != "reopened":
                errors += 1
                lines.append(f"ERROR reopen-failed #{hit.number} incident type={incident.alert_type}")
                continue
            reopened += 1
            lines.append(
                f"REOPENED #{hit.number} incident type={incident.alert_type} window={window_log} "
                "(relapse after close; not filing a duplicate)"
            )
            continue
        if create_attempts >= int(limit):
            deferred += 1
            lines.append(
                f"DEFERRED incident type={incident.alert_type} window={window_log} "
                f"(limit={limit} reached; next run picks it up)"
            )
            continue
        incident_rows = affected_map.get(incident) or tuple(
            AffectedSubject(subject_id, 0, incident.window_start, incident.window_end)
            for subject_id in incident.subjects
        )
        title = build_incident_title(incident, len(incident_rows))
        body = build_incident_body(
            incident, incident_rows,
            min_subjects=int(incident_min_subjects), cluster_gap=incident_cluster_gap,
        )
        labels = incident_labels()
        # A failed/ambiguous create still consumes an attempt; see the
        # per-key path below for the reasoning.
        create_attempts += 1

        if dry_run:
            filed += 1
            lines.append(
                f"WOULD FILE INCIDENT type={incident.alert_type} "
                f"subjects={len(incident_rows)} labels={','.join(labels)}"
            )
            lines.append(f"  title: {title}")
            lines.append(f"  marker: {needle}")
            for row in incident_rows:
                lines.append(
                    f"  affected: `{row.subject_id}` fires={row.actionable_fires} "
                    f"first={row.first_fired:%Y-%m-%d %H:%M} last={row.last_fired:%Y-%m-%d %H:%M} UTC"
                )
            continue

        create_status, issue_number = create_issue(title, body, labels, repo=repo)
        if create_status != "created":
            errors += 1
            lines.append(f"ERROR incident create-failed type={incident.alert_type}")
            continue
        filed += 1
        lines.append(
            f"FILED INCIDENT #{issue_number if issue_number is not None else '?'} "
            f"type={incident.alert_type} subjects={len(incident_rows)} window={window_log}"
        )

    seen_markers: set[str] = set()

    for candidate in candidates:
        fires_log = f"fires={candidate.effective_fires}"
        if candidate.burst_suppressed_fires > 0:
            fires_log += f" raw={candidate.fires}"
        if (candidate.alert_type, candidate.subject_id) in acked_set:
            skipped_acked += 1
            lines.append(
                f"SKIP acked type={candidate.alert_type} subject={candidate.subject_id} "
                f"{fires_log} (alert_dedup.ack_at is set; not filing)"
            )
            continue
        if (candidate.alert_type, candidate.subject_id) in absorbed_set:
            # The correlated-burst incident represents this key: one incident,
            # not a dozen bugs (#1781). No issue, no growth comment this run.
            lines.append(
                f"SKIP (absorbed by incident) type={candidate.alert_type} subject={candidate.subject_id} "
                f"{fires_log} (represented by a correlated-burst incident; no per-key issue or comment this run)"
            )
            continue
        needle = marker(candidate.alert_type, candidate.subject_id)
        if needle in seen_markers:
            # Same (type, subject) at a second severity. One chronic alert gets
            # exactly one issue; the higher-firing severity group already won.
            collisions += 1
            lines.append(
                f"SKIP marker-collision type={candidate.alert_type} subject={candidate.subject_id} "
                f"severity={candidate.severity} {fires_log}"
            )
            continue
        seen_markers.add(needle)

        status, tracked = find_tracked_issue(
            candidate.alert_type, candidate.subject_id, index=index
        )

        if status == "error":
            errors += 1
            if dry_run:
                lines.append(
                    f"UNVERIFIED type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{fires_log} (existence lookup failed; live run would NOT file)"
                )
            else:
                lines.append(
                    f"SKIP lookup-failed type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{fires_log} (fail-closed: not filing)"
                )
            continue

        if status == "found" and tracked is not None and tracked.is_open:
            number = tracked.number
            existing += 1
            if not allow_comments:
                lines.append(
                    f"EXISTS #{number} type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{fires_log} (comments disabled)"
                )
                continue
            text_status, texts = fetch_issue_texts(int(number), repo=repo)
            if text_status != "ok":
                errors += 1
                lines.append(f"EXISTS #{number} type={candidate.alert_type} (could not read for growth)")
                continue
            recorded = parse_recorded_count(texts)
            if not should_comment(candidate.effective_fires, recorded, growth_factor):
                lines.append(
                    f"EXISTS #{number} type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{fires_log} recorded={recorded} (no material growth; staying quiet)"
                )
                continue
            if dry_run:
                commented += 1
                lines.append(
                    f"WOULD COMMENT #{number} type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{recorded}->{candidate.effective_fires}"
                )
                continue
            body = build_comment_body(candidate, int(recorded or 0), window_days)
            if comment_issue(int(number), body, repo=repo) == "commented":
                commented += 1
                lines.append(
                    f"COMMENTED #{number} type={candidate.alert_type} subject={candidate.subject_id} "
                    f"{recorded}->{candidate.effective_fires}"
                )
            else:
                errors += 1
                lines.append(f"ERROR comment-failed #{number} type={candidate.alert_type}")
            continue

        if status == "found" and tracked is not None and not tracked.is_open:
            number = tracked.number
            if is_closed_stale(candidate.last_seen, tracked.closed_at):
                skipped_closed += 1
                lines.append(
                    f"SKIP closed-stale #{number} type={candidate.alert_type} "
                    f"subject={candidate.subject_id} {fires_log} "
                    "(no relapse after close; not re-filing)"
                )
                continue
            if create_attempts >= int(limit):
                deferred += 1
                lines.append(
                    f"DEFERRED reopen #{number} type={candidate.alert_type} "
                    f"subject={candidate.subject_id} {fires_log} (limit={limit} reached)"
                )
                continue
            create_attempts += 1
            if dry_run:
                reopened += 1
                lines.append(
                    f"WOULD REOPEN #{number} type={candidate.alert_type} "
                    f"subject={candidate.subject_id} {fires_log} (relapse after close)"
                )
                continue
            if reopen_issue(number, repo=repo) != "reopened":
                errors += 1
                lines.append(f"ERROR reopen-failed #{number} type={candidate.alert_type}")
                continue
            body = build_reopen_comment(candidate, tracked.closed_at)
            comment_issue(number, body, repo=repo)
            reopened += 1
            lines.append(
                f"REOPENED #{number} type={candidate.alert_type} subject={candidate.subject_id} "
                f"{fires_log} (relapse after close; not filing a duplicate)"
            )
            continue

        # status == "absent" → candidate for a NEW issue, under the run cap.
        if create_attempts >= int(limit):
            deferred += 1
            lines.append(
                f"DEFERRED type={candidate.alert_type} subject={candidate.subject_id} "
                f"{fires_log} (limit={limit} reached; next run picks it up)"
            )
            continue

        title = build_issue_title(candidate, window_days)
        body = build_issue_body(
            candidate, window_days=window_days, threshold=threshold, now=moment,
            max_fires_per_minute=max_fires_per_minute, min_distinct_days=min_distinct_days,
        )
        labels = issue_labels(candidate)
        # A failed/ambiguous HTTP response still consumes an attempt. Otherwise
        # a scoped-auth failure retries the entire backlog despite --limit.
        create_attempts += 1

        if dry_run:
            filed += 1
            lines.append(
                f"WOULD FILE type={candidate.alert_type} subject={candidate.subject_id} "
                f"severity={candidate.severity} {fires_log} "
                f"lifecycle_or_suppressed={candidate.lifecycle_or_suppressed} "
                f"labels={','.join(labels)}"
            )
            lines.append(f"  title: {title}")
            lines.append(f"  marker: {needle}")
            continue

        create_status, issue_number = create_issue(title, body, labels, repo=repo)
        if create_status != "created":
            errors += 1
            lines.append(f"ERROR create-failed type={candidate.alert_type} subject={candidate.subject_id}")
            continue
        filed += 1
        lines.append(
            f"FILED #{issue_number if issue_number is not None else '?'} type={candidate.alert_type} "
            f"subject={candidate.subject_id} severity={candidate.severity} {fires_log} "
            f"lifecycle_or_suppressed={candidate.lifecycle_or_suppressed} "
            f"labels={','.join(labels)}"
        )

    summary = {
        "candidates": len(candidates),
        "filed": filed,
        "commented": commented,
        "existing": existing,
        "skipped_closed": skipped_closed,
        "skipped_acked": skipped_acked,
        "reopened": reopened,
        "deferred": deferred,
        "collisions": collisions,
        "errors": errors,
        "window_days": int(window_days),
        "threshold": int(threshold),
        "limit": int(limit),
        "dry_run": bool(dry_run),
        "incidents": len(incidents),
        "absorbed": len(absorbed_set),
    }
    lines.append(
        "SUMMARY: candidates={candidates} filed={filed} commented={commented} existing={existing} "
        "skipped_closed={skipped_closed} skipped_acked={skipped_acked} reopened={reopened} "
        "deferred={deferred} collisions={collisions} errors={errors} window_days={window_days} "
        "threshold={threshold} limit={limit} incidents={incidents} absorbed={absorbed} "
        "dry_run={dry_run_flag}".format(
            dry_run_flag=1 if dry_run else 0, **{k: v for k, v in summary.items() if k != "dry_run"}
        )
    )
    return summary, lines


# ─── CLI ───────────────────────────────────────────────────────────────────


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or a positive integer")
    return value


def _growth_factor(raw: str) -> float:
    value = float(raw)
    if value <= 1.0:
        raise argparse.ArgumentTypeError("must be greater than 1.0 (a factor of 1 comments every run)")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repeat_alert_killer.py",
        description="File a tracked issue for any alert firing repeatedly in the window (#1311).",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be filed; create and comment nothing")
    parser.add_argument("--window-days", type=_positive_int, default=DEFAULT_WINDOW_DAYS,
                        help=f"Trailing window in days (default {DEFAULT_WINDOW_DAYS})")
    parser.add_argument("--threshold", type=_non_negative_int, default=DEFAULT_THRESHOLD,
                        help=f"Fire count a group must EXCEED (default {DEFAULT_THRESHOLD})")
    parser.add_argument("--min-distinct-days", type=_non_negative_int, default=DEFAULT_MIN_DISTINCT_DAYS,
                        help=f"Distinct UTC days a group must cover (default {DEFAULT_MIN_DISTINCT_DAYS}; 0 disables the gate)")
    parser.add_argument("--max-fires-per-minute", type=_non_negative_int, default=DEFAULT_MAX_FIRES_PER_MINUTE,
                        help=f"Maximum counted fires per UTC minute (default {DEFAULT_MAX_FIRES_PER_MINUTE}; 0 disables burst collapse)")
    parser.add_argument("--incident-min-subjects", type=_positive_int, default=DEFAULT_INCIDENT_MIN_SUBJECTS,
                        help=f"Candidate subjects whose first actionable fires must chain together before ONE "
                             f"[alert-incident] issue is filed instead of per-key issues "
                             f"(default {DEFAULT_INCIDENT_MIN_SUBJECTS}; alert_incidents.correlate default)")
    parser.add_argument("--incident-cluster-gap-minutes", type=_non_negative_int,
                        default=DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES,
                        help=f"Maximum minutes between consecutive first actionable fires for them to count as "
                             f"one correlated burst (default {DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES}; "
                             f"alert_incidents.correlate default)")
    parser.add_argument("--include-severity", action="append", default=None,
                        help="Additional severity to escalate (repeatable; defaults to CRITICAL,WARNING; ALL disables the severity filter)")
    parser.add_argument("--limit", type=_non_negative_int, default=DEFAULT_LIMIT,
                        help=f"Max NEW issues filed per run (default {DEFAULT_LIMIT})")
    parser.add_argument("--growth-factor", type=_growth_factor, default=DEFAULT_GROWTH_FACTOR,
                        help=f"Comment on an existing issue only at this growth multiple "
                             f"(default {DEFAULT_GROWTH_FACTOR})")
    parser.add_argument("--no-comment", action="store_true",
                        help="Never comment on existing issues, only file new ones")
    parser.add_argument("--exclude-alert-type", action="append", default=None,
                        help=f"Alert type to ignore (repeatable; defaults to {ALERT_TYPE!r} so the "
                             f"routine cannot file an issue about its own notifications)")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repo (default {DEFAULT_REPO})")
    parser.add_argument("--max-rows", type=_positive_int, default=DEFAULT_MAX_ROWS,
                        help=f"Hard cap on window rows read (default {DEFAULT_MAX_ROWS})")
    parser.add_argument("--json", action="store_true", help="Print a machine-readable summary line")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    excludes = args.exclude_alert_type if args.exclude_alert_type is not None else [ALERT_TYPE]
    requested_severities = [value.upper() for value in (args.include_severity or [])]
    severities: Optional[tuple[str, ...]]
    if "ALL" in requested_severities:
        severities = None
    else:
        severities = tuple(sorted(set(DEFAULT_ESCALATE_SEVERITIES).union(requested_severities)))
    min_distinct_days = min(args.min_distinct_days, args.window_days)
    if min_distinct_days != args.min_distinct_days:
        _warn(
            f"min-distinct-days {args.min_distinct_days} exceeds window-days {args.window_days}; "
            f"clamping to {min_distinct_days} so the spread gate remains satisfiable"
        )

    if not args.dry_run and not gh_available():
        print("ALARM: repeat-alert-killer gh CLI unavailable — cannot file issues")
        print("SUMMARY: candidates=0 filed=0 commented=0 existing=0 deferred=0 collisions=0 "
              f"errors=1 window_days={args.window_days} threshold={args.threshold} "
              f"limit={args.limit} incidents=0 absorbed=0 dry_run=0")
        return 1

    conn = None
    try:
        conn = db_connect()
        rows, truncated = fetch_fires(conn, args.window_days, args.max_rows)
        acked_keys = fetch_acked_keys(conn)
    except Exception as exc:
        print(f"ALARM: repeat-alert-killer could not read alert_fires: {exc}")
        print("SUMMARY: candidates=0 filed=0 commented=0 existing=0 deferred=0 collisions=0 "
              f"errors=1 window_days={args.window_days} threshold={args.threshold} "
              f"limit={args.limit} incidents=0 absorbed=0 dry_run={1 if args.dry_run else 0}")
        return 1
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass

    if truncated:
        _warn(f"row cap {args.max_rows} reached — counts are a LOWER bound for this window")

    candidates, grouping_stats = group_fires_detailed(
        rows, threshold=args.threshold, exclude_alert_types=excludes,
        min_distinct_days=min_distinct_days, max_fires_per_minute=args.max_fires_per_minute,
        severities=severities,
    )
    incident_gap = timedelta(minutes=args.incident_cluster_gap_minutes)
    incidents, absorbed, affected = plan_incidents(
        candidates,
        grouping_stats.actionable_fires_by_subject,
        min_subjects=args.incident_min_subjects,
        cluster_gap=incident_gap,
    )
    summary, lines = process(
        candidates,
        repo=args.repo,
        window_days=args.window_days,
        threshold=args.threshold,
        limit=args.limit,
        growth_factor=args.growth_factor,
        dry_run=args.dry_run,
        allow_comments=not args.no_comment,
        max_fires_per_minute=args.max_fires_per_minute,
        min_distinct_days=min_distinct_days,
        incidents=incidents,
        absorbed=absorbed,
        affected=affected,
        incident_min_subjects=args.incident_min_subjects,
        incident_cluster_gap=incident_gap,
        acked=acked_keys,
    )

    severity_label = "ALL" if severities is None else ",".join(grouping_stats.escalate_severities)
    print(
        "FILTERS: groups={groups} severity_dropped={severity_dropped} "
        "threshold_dropped={threshold_dropped} spread_dropped={spread_dropped} "
        "burst_suppressed_fires={burst_suppressed_fires} "
        "lifecycle_or_suppressed={lifecycle_or_suppressed} "
        "escalate_severities={severities} "
        "min_distinct_days={min_distinct_days} max_fires_per_minute={max_fires_per_minute}".format(
            severities=severity_label, **grouping_stats.__dict__
        )
    )
    for line in lines:
        print(line)
    if args.json:
        summary["rows_read"] = len(rows)
        summary["truncated"] = truncated
        summary.update({
            "groups": grouping_stats.groups,
            "severity_dropped": grouping_stats.severity_dropped,
            "threshold_dropped": grouping_stats.threshold_dropped,
            "spread_dropped": grouping_stats.spread_dropped,
            "burst_suppressed_fires": grouping_stats.burst_suppressed_fires,
            "lifecycle_or_suppressed": grouping_stats.lifecycle_or_suppressed,
            "escalate_severities": "ALL" if severities is None else grouping_stats.escalate_severities,
            "min_distinct_days": grouping_stats.min_distinct_days,
            "max_fires_per_minute": grouping_stats.max_fires_per_minute,
        })
        print(json.dumps(summary, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
