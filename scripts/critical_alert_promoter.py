#!/usr/bin/env python3
"""R2 / issue #1312: promote unresolved CRITICAL alerts into tracked GitHub issues.

A single CRITICAL is the highest-severity signal Ralph produces, and it has the
weakest follow-through: it is seen on a phone during a day-job break and then
lives only in Telegram scrollback. This routine reads ``alert_fires`` (the
#1310 chokepoint log) and files an issue for any CRITICAL that is still
unresolved a day later and is not already tracked.

Selection (see :data:`SELECTION_SQL`):

  * ``severity = 'CRITICAL'``
  * ``fired_at`` older than ``--min-age-hours`` (default 24) so a live incident
    is not double-tracked while it is still being worked, and newer than
    ``--window-days`` (default 7) so the routine never excavates history.
  * NOT acknowledged: no ``alert_dedup`` row for the key with ``ack_at`` set.
    An ``ack_at`` stamp means a human deliberately handled the incident.
  * ACTIONABLE, not merely CRITICAL (#1781): every aggregate carries
    ``FILTER (WHERE ...)`` over the :mod:`alert_outcome` classification, so
    lifecycle notifications (STARTING/heartbeat/COMPLETED/RESOLVED) and drops
    that an ``nt_rejection_events`` row proves benign/expected never count. A
    legacy dropped fire with no provable explanation classifies
    ``unclassified`` and still pages — fail-closed.
  * NOT already resolved (#1781): a key whose latest ``lifecycle_resolved``
    fire is LATER than its last actionable fire is resolved and does not
    file — the later RESOLVED event does not extend unresolved age. A relapse
    (an actionable fire after the resolution) files again.
  * NOT excluded by :func:`excluded_reason` — see below.

INCIDENT AGGREGATION (#1781):

    Same-type keys whose actionable fires BEGIN within minutes of each other
    are one correlated burst, not a dozen independent incidents (the
    2026-09-02 reconciliation burst filed a dozen issues for one root cause).
    Absorbed keys never file per-key issues; the burst files ONE
    ``[alert-incident]`` issue carrying the full affected-subject list —
    except that a key with an existing per-key issue keeps its own handling
    (comment on #1311's issue, which still wins; skip our own). Idempotent
    via its own marker.

EXCLUSION GATE (#1447 face 1, the #1312 half):

    A CRITICAL row is not automatically a real incident. Some are *deliberate
    artifacts*: an ``OnFailure=`` probe fired on purpose to prove the failure
    path works, or this routine's own wrapper alerts. #1447 found
    ``unit_failure:ralph-1341-onfailure-probe.service`` — the intentional probe
    from PR #1341 — sitting in this routine's would-file set, where it would
    have earned a ``P1`` ``reliability`` issue about a service that was *made*
    to fail as a test.

    #1311 fixed its half of that finding (PR #1491: burst collapse, distinct-day
    floor, severity allowlist). This routine got no equivalent, and that
    asymmetry is what kept it unarmed. The gate here is deliberately NOT a copy
    of #1311's: a distinct-day floor would gut this routine, whose entire
    premise is the CRITICAL that fires **once** and is never tracked. What
    transfers is exclusion, not spread.

    Exclusion is keyed on BOTH fields because the probe case needs it:
    ``unit_failure`` is a legitimate alert type — ``ralph-sunday-ibkr-backfill``
    failing is a real incident — while ``ralph-1341-onfailure-probe.service`` is
    the deliberate one. Excluding the whole type would blind the routine to real
    unit failures, so subjects are matched by glob and types by exact name.

PRECEDENCE WITH #1311 (repeat-alert killer) — the load-bearing rule:

    #1311 WINS. If a repeat-alert issue already exists for the same
    ``(alert_type, subject_id)``, this routine COMMENTS on it and files
    nothing.

Both markers are therefore checked before anything is filed::

    <!-- routine:repeat-alert:{alert_type}:{subject_id} -->     (#1311, wins)
    <!-- routine:critical-alert:{alert_type}:{subject_id} -->   (this routine)

Getting that wrong makes every chronic CRITICAL generate two issues per night,
which is the alert-noise problem inverted into the issue tracker.

Write safety:

  * Postgres access is READ-ONLY. The only writes are ``gh issue create`` and
    ``gh issue comment``.
  * FAIL-CLOSED on infrastructure problems. Unlike ``notify.py`` (which fails
    open so a page is never lost), a broken database or a missing
    ``alert_dedup`` table here means we cannot honour the acknowledgement skip
    — so we file NOTHING and exit non-zero. The wrapper pages on that.
  * At most one comment per ``(alert_type, subject_id)`` per repeat-alert
    issue, guarded by its own marker. A routine that comments every night has
    reproduced the problem it was built to solve.
  * Files quietly: no Telegram from this script. The daily digest summarises.

Usage::

    python3 scripts/critical_alert_promoter.py --dry-run
    python3 scripts/critical_alert_promoter.py --limit 5
    python3 scripts/critical_alert_promoter.py \
        --incident-min-subjects 5 --incident-cluster-gap-minutes 15

Exit code: 0 on a clean run (even when nothing is filed), 1 on error.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import quote

from alert_triage_github import (
    ISSUE_SCAN_JSON_FIELDS,
    is_closed_stale,
    issue_number as parse_issue_number,
    parse_closed_at,
    post_json,
    tracked_issue_from_gh,
)
import alert_incidents
from alert_outcome import (
    actionable_filter_sql,
    classify_legacy,
    outcome_sql,
    resolution_suppression_sql,
)

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"

DEFAULT_REPO = "jdrolls/ralph-trades-v3"
DEFAULT_MIN_AGE_HOURS = 24
DEFAULT_WINDOW_DAYS = 7
DEFAULT_LIMIT = 5
# #1781 incident aggregation — identical to alert_incidents.correlate's own
# defaults, exposed as CLI flags so an operator can retune without a deploy.
DEFAULT_INCIDENT_MIN_SUBJECTS = 5
DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES = 15

# Self-exclusion, mirroring `repeat_alert_killer.ALERT_TYPE`. This routine's
# wrapper notifies through the #1310 chokepoint, so every run of it appends
# alert_fires rows under this type. Those are WARNING today and this routine is
# CRITICAL-only, so nothing selects them yet — but a future CRITICAL abort path
# would make the routine file an issue about itself, which is the same
# self-reference #1311 already defends against. Defence in depth, and symmetric.
DEFAULT_EXCLUDE_ALERT_TYPES = ("critical-alert-promoter",)

# Deliberate failure probes. `scripts/notify-unit-failure.sh` is the generic
# OnFailure= handler, so ANY intentional probe unit reaches alert_fires as a
# CRITICAL `unit_failure` — PR #1341's `ralph-1341-onfailure-probe.service` is
# the evidenced case (#1447). The glob keys on the `-onfailure-probe.service`
# naming convention those probes use, so real unit failures still select.
DEFAULT_EXCLUDE_SUBJECT_PATTERNS = ("*-onfailure-probe.service",)

GH_TIMEOUT_SECONDS = 60
# The repo carries a couple of dozen open issues; scanning them all and doing
# exact substring matching locally is both cheap and deterministic. GitHub's
# search index does not reliably match text inside HTML comments, so marker
# lookup must NOT go through `gh issue list --search`. `repeat_alert_killer.py`
# (#1311) scans the same way for the same reason — the two must agree or each
# becomes blind to the other's issues.
# Saturating this window is fail-CLOSED (see GitHubClient.list_tracked_issues):
# an unseen older issue would mean a duplicate filing, so the run aborts instead.
OPEN_ISSUE_SCAN_LIMIT = 500
CLOSED_ISSUE_SCAN_LIMIT = 500

# ─── Markers ───────────────────────────────────────────────────────────────
# Rendered into issue/comment bodies and matched back by exact substring.
# Both fields go through `encode_marker_field` first (see render_marker).

REPEAT_ALERT_MARKER = "<!-- routine:repeat-alert:{alert_type}:{subject_id} -->"
CRITICAL_ALERT_MARKER = "<!-- routine:critical-alert:{alert_type}:{subject_id} -->"
# Placed in the comment this routine leaves on a #1311 issue, so the next run
# can see it already spoke and stay quiet.
CRITICAL_NOTE_MARKER = "<!-- routine:critical-alert-note:{alert_type}:{subject_id} -->"
# #1781: one issue per correlated burst. Byte-compatible with what
# repeat_alert_killer (#1311) writes for the same burst — the routines check
# each other's incident issues, so the renderers must never diverge. The
# window_start field is stamped UTC %Y%m%dT%H%M by render_incident_marker.
ALERT_INCIDENT_MARKER = "<!-- routine:alert-incident:{alert_type}:{window_start} -->"

BASE_LABELS = ("reliability", "P1")
SILENT_FAILURE_LABEL = "silent-failure"

# Actions the planner can choose for one candidate.
ACTION_FILE = "file"
ACTION_COMMENT = "comment-on-repeat-alert-issue"
ACTION_SKIP_TRACKED = "skip-already-tracked"
ACTION_SKIP_NOTED = "skip-repeat-alert-issue-already-noted"
ACTION_SKIP_CLOSED = "skip-closed-stale"
ACTION_REOPEN = "reopen-closed-issue"


def _log(message: str) -> None:
    """Single stdout channel — the wrapper tees this into the run log."""
    print(f"critical-alert-promoter: {message}", flush=True)


def _warn(message: str) -> None:
    print(f"critical-alert-promoter: {message}", file=sys.stderr, flush=True)


# ─── Selection ─────────────────────────────────────────────────────────────

# The window bounds are computed in Python (:func:`selection_bounds`) and bound
# as parameters, so the boundary semantics are unit-testable without Postgres.
# The comparison operators below are mirrored EXACTLY by :func:`row_in_window`:
#     fired_at >= oldest   (inclusive)
#     fired_at <  newest   (exclusive)
# `test_critical_alert_promoter.py` asserts both fragments appear here, so the
# mirror cannot silently drift from the query.
#
# V5.4 (issues #1802 + #1781): the WHERE clause keeps rows with a STORED
# non-actionable literal (expected_suppressed / benign_close_lag) out of the
# scan. #1781 completes the picture: legacy NULL-outcome rows are classified
# at read time (see below), lifecycle rows are counted by outcome rather than
# severity, and a resolution on the key suppresses promotion. NULL outcome
# (legacy rows, producers that do not classify) that derivation cannot prove
# benign/expected stays selectable — an unclassified silent failure promotes.
# Outcome semantics (#1781): severity alone does not mean "unresolved". Every
# aggregate below carries `FILTER (WHERE <actionable>)`, where <actionable> is
# alert_outcome.actionable_filter_sql: an explicit stored outcome of
# 'actionable', or a legacy NULL-outcome row that read-time derivation (which
# joins nt_rejection_events) cannot prove benign/expected -> 'unclassified'
# (fail-closed). Lifecycle rows still enter grouping so the suppression below
# can see them — they just never count: a key whose window rows are all
# lifecycle STARTING/heartbeat/COMPLETED aggregates to zero actionable fires
# and the HAVING clause drops it.
#
# Resolution suppression (#1781): alert_outcome.resolution_suppression_sql
# holds when the key's latest lifecycle_resolved fire is LATER than its last
# actionable fire — its later RESOLVED event does not extend unresolved age.
# That EXISTS is deliberately UNBOUNDED by the selection window (a resolution
# written 2h ago still closes a 3-day-old actionable fire), and a relapse — an
# actionable fire after the resolution — defeats it and files again. With zero
# actionable fires max() is NULL, the comparison is NULL, and nothing is
# suppressed (moot there: the HAVING count has already dropped the key).
_ACTIONABLE = actionable_filter_sql("af")
_RESOLUTION_SUPPRESSION = resolution_suppression_sql("af")

SELECTION_SQL = f"""
SELECT af.alert_type,
       af.subject_id,
       count(*) FILTER (WHERE {_ACTIONABLE})                                    AS fires,
       min(af.fired_at) FILTER (WHERE {_ACTIONABLE})                            AS first_fired,
       max(af.fired_at) FILTER (WHERE {_ACTIONABLE})                            AS last_fired,
       count(*) FILTER (WHERE af.delivered AND {_ACTIONABLE})                   AS delivered_fires,
       array_agg(DISTINCT af.source) FILTER (WHERE {_ACTIONABLE})               AS sources,
       array_agg(DISTINCT af.delivery_action) FILTER (WHERE {_ACTIONABLE})      AS delivery_actions,
       array_agg(af.fired_at ORDER BY af.fired_at) FILTER (WHERE {_ACTIONABLE}) AS fired_at_list
  FROM alert_fires af
 WHERE af.severity = 'CRITICAL'
   AND af.fired_at >= %(oldest)s
   AND af.fired_at < %(newest)s
   -- #1802/#1781: expected suppression and benign close lag are forensic, not
   -- actionable; NULL outcome is unclassified and stays selectable (fail-open).
   AND COALESCE(af.outcome, 'actionable') NOT IN ('expected_suppressed', 'benign_close_lag')
   AND NOT EXISTS (
         SELECT 1
           FROM alert_dedup ad
          WHERE ad.alert_type = af.alert_type
            AND ad.subject_id = af.subject_id
            AND ad.ack_at IS NOT NULL
       )
 GROUP BY af.alert_type, af.subject_id
HAVING count(*) FILTER (WHERE {_ACTIONABLE}) >= 1
   AND NOT {_RESOLUTION_SUPPRESSION}
 ORDER BY max(af.fired_at) FILTER (WHERE {_ACTIONABLE}) DESC,
          count(*) FILTER (WHERE {_ACTIONABLE}) DESC
"""

# `alert_dedup.acknowledge()` DELETEs its row rather than stamping `ack_at`, so
# a deleted row is NOT an acknowledgement for our purposes — only an explicit
# `ack_at` stamp is (issue #1312 states this explicitly). The NOT EXISTS above
# is written that way deliberately; do not "simplify" it to a row-presence test.


def selection_bounds(
    now: datetime,
    min_age_hours: int = DEFAULT_MIN_AGE_HOURS,
    window_days: int = DEFAULT_WINDOW_DAYS,
):
    """Return ``(oldest, newest)`` for the selection window.

    A fire is a candidate when ``oldest <= fired_at < newest``:

      * ``newest = now - min_age_hours`` — anything younger is a live incident
        still being worked, and must not be double-tracked.
      * ``oldest = now - window_days`` — anything older is history.
    """
    if min_age_hours < 0:
        raise ValueError("min_age_hours must be >= 0")
    if window_days <= 0:
        raise ValueError("window_days must be > 0")
    newest = now - timedelta(hours=min_age_hours)
    oldest = now - timedelta(days=window_days)
    if oldest >= newest:
        raise ValueError(
            f"empty selection window: window_days={window_days} does not extend "
            f"past min_age_hours={min_age_hours}"
        )
    return oldest, newest


def row_in_window(fired_at: datetime, oldest: datetime, newest: datetime) -> bool:
    """Python mirror of the ``fired_at >= oldest AND fired_at < newest`` clause.

    Exists so the boundary contract (23h ago excluded, 25h ago included, 8d ago
    excluded) is provable without a live database. Keep it byte-for-byte
    equivalent to :data:`SELECTION_SQL`.
    """
    return oldest <= fired_at < newest


@dataclass
class Candidate:
    """One ``(alert_type, subject_id)`` CRITICAL group inside the window."""

    alert_type: str
    subject_id: str
    fires: int
    first_fired: Optional[datetime]
    last_fired: Optional[datetime]
    delivered_fires: int
    sources: list = field(default_factory=list)
    delivery_actions: list = field(default_factory=list)
    fired_at_list: list = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.alert_type}:{self.subject_id}"

    @property
    def silent(self) -> bool:
        """True when not one fire was actually delivered.

        Every fire was dropped, batched, dedup-suppressed, or failed to send —
        so the incident produced no observable signal at the time and earns the
        ``silent-failure`` label.
        """
        return self.delivered_fires == 0

    def labels(self) -> list:
        out = list(BASE_LABELS)
        if self.silent:
            out.append(SILENT_FAILURE_LABEL)
        return out


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value if v is not None]
    return [value]


def fetch_candidates(conn, *, oldest: datetime, newest: datetime) -> list:
    """Run :data:`SELECTION_SQL` and return :class:`Candidate` rows.

    Read-only. Raises on any database error — see the fail-CLOSED note in the
    module docstring.
    """
    with conn.cursor() as cur:
        cur.execute(SELECTION_SQL, {"oldest": oldest, "newest": newest})
        rows = cur.fetchall()

    out = []
    for row in rows or []:
        out.append(
            Candidate(
                alert_type=str(row[0]),
                subject_id=str(row[1]),
                fires=int(row[2] or 0),
                first_fired=row[3],
                last_fired=row[4],
                delivered_fires=int(row[5] or 0),
                sources=[str(s) for s in _as_list(row[6])],
                delivery_actions=[str(s) for s in _as_list(row[7])],
                fired_at_list=_as_list(row[8]),
            )
        )
    return out


def excluded_reason(
    alert_type: str,
    subject_id: str,
    *,
    exclude_alert_types: Sequence = DEFAULT_EXCLUDE_ALERT_TYPES,
    exclude_subject_patterns: Sequence = DEFAULT_EXCLUDE_SUBJECT_PATTERNS,
) -> Optional[str]:
    """Return why this key is a deliberate artifact, or ``None`` to let it through.

    Pure and Postgres-free so the gate is provable without a live database —
    the same reason :func:`row_in_window` mirrors the window clause.

    Matching is case-insensitive on both fields: alert types by exact name
    (byte-for-byte with ``repeat_alert_killer.group_fires_detailed``), subjects
    by shell glob. ``fnmatchcase`` on pre-lowered operands rather than
    ``fnmatch``, because ``fnmatch`` folds case using the HOST filesystem's
    rules — it is case-insensitive on macOS and case-sensitive on the Linux box
    this actually runs on, so the same pattern would gate differently in a
    developer's test run than in production.
    """
    wanted_types = {
        str(item).strip().lower() for item in exclude_alert_types if str(item).strip()
    }
    if str(alert_type).strip().lower() in wanted_types:
        return f"alert_type '{alert_type}' is excluded"

    subject = str(subject_id).strip().lower()
    for pattern in exclude_subject_patterns:
        text = str(pattern).strip()
        if not text:
            continue
        if fnmatch.fnmatchcase(subject, text.lower()):
            return f"subject_id '{subject_id}' matches excluded pattern '{text}'"
    return None


def assert_ack_table_present(conn) -> None:
    """Fail CLOSED unless ``alert_dedup`` exists.

    Without it the acknowledgement skip cannot be honoured, and filing issues
    for incidents a human already handled is exactly the noise this routine is
    supposed to prevent. Better to file nothing and page.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.alert_dedup')")
        row = cur.fetchone()
    if not row or row[0] is None:
        raise RuntimeError(
            "alert_dedup table is missing — cannot honour the ack_at skip. "
            "Apply scripts/migrate_v4-1-38_alert_dedup.sql before running."
        )


# ─── Markers + issue bodies ────────────────────────────────────────────────


def encode_marker_field(value: str) -> str:
    """Percent-encode one marker field so no input can corrupt the marker.

    Byte-identical to ``repeat_alert_killer.encode_marker_field`` — #1311
    precedence is an exact string match against markers #1311 wrote, so the two
    encoders must never diverge (a test asserts it).

    ``quote(..., safe="")`` leaves only ``A-Za-z0-9_.-~`` alone and encodes every
    other byte, including ``%`` itself (as ``%25``), which is what keeps the map
    injective. Two consequences carry the idempotency guarantee:

    * ``>`` becomes ``%3E``, so an alert name containing ``-->`` cannot
      terminate the HTML comment early and truncate the marker.
    * ``:`` becomes ``%3A``, so the field separator only ever appears BETWEEN
      fields. Without it ``('copy_trade:divergence', 'seat-341')`` and
      ``('copy_trade', 'divergence:seat-341')`` render the same marker, and the
      second alert is reported as already-tracked forever.

    Ordinary names are unchanged (``engine-stopped`` -> ``engine-stopped``), so
    markers stay readable.
    """
    return quote(str(value), safe="")


def render_marker(template: str, alert_type: str, subject_id: str) -> str:
    """Render a marker template. The ONLY marker renderer — both write and
    lookup go through here, so encoding can never be applied on one side only."""
    return template.format(
        alert_type=encode_marker_field(alert_type),
        subject_id=encode_marker_field(subject_id),
    )


def render_incident_marker(alert_type: str, window_start: datetime) -> str:
    """Render the #1781 incident marker for one correlated burst.

    ``alert_type`` goes through the SAME percent-encoding helper the per-key
    markers use; ``window_start`` is stamped UTC ``%Y%m%dT%H%M``. MUST stay
    byte-identical to repeat_alert_killer's incident marker (#1781): either
    routine's rerun has to find the other's issue, so the two renderers can
    never diverge. A naive ``window_start`` (never produced by the DB path)
    is assumed UTC so the stamp stays deterministic regardless of host TZ.
    """
    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=timezone.utc)
    return ALERT_INCIDENT_MARKER.format(
        alert_type=encode_marker_field(alert_type),
        window_start=window_start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M"),
    )


def _fmt_ts(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(value) if value is not None else "(unknown)"


def _sql_str(value: str) -> str:
    """Escape a string for interpolation into a single-quoted SQL literal."""
    return value.replace("'", "''")


def _sql_ts(value: Optional[datetime]) -> str:
    """Render a timestamp as a SQL literal; ``now()`` when unknown.

    Naive datetimes are interpreted as UTC — the promoter only handles
    timestamptz columns read back from Postgres, which are UTC on this box.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return f"'{value.astimezone(timezone.utc).isoformat()}'"
    return "now()"


def _histogram(fired_at_list: Sequence) -> list:
    """Per-UTC-day fire counts, oldest first."""
    counter: Counter = Counter()
    for value in fired_at_list:
        if isinstance(value, datetime):
            counter[value.astimezone(timezone.utc).date().isoformat()] += 1
    return sorted(counter.items())


def build_issue_title(candidate: Candidate, min_age_hours: int) -> str:
    return (
        f"[critical-alert] {candidate.alert_type} / {candidate.subject_id} "
        f"unresolved >{min_age_hours}h"
    )


def build_issue_body(
    candidate: Candidate,
    *,
    min_age_hours: int,
    window_days: int,
) -> str:
    marker = render_marker(CRITICAL_ALERT_MARKER, candidate.alert_type, candidate.subject_id)
    delivered = candidate.delivered_fires
    suppressed = max(candidate.fires - delivered, 0)

    lines = [
        marker,
        "",
        f"A **CRITICAL** alert fired and is still unresolved more than "
        f"{min_age_hours}h later with no tracked work attached to it.",
        "",
        "| field | value |",
        "|---|---|",
        f"| alert_type | `{candidate.alert_type}` |",
        f"| subject_id | `{candidate.subject_id}` |",
        "| severity | CRITICAL |",
        f"| actionable fires (last {window_days}d) | {candidate.fires} |",
        f"| first seen | {_fmt_ts(candidate.first_fired)} |",
        f"| last seen | {_fmt_ts(candidate.last_fired)} |",
        f"| delivered / not delivered | {delivered} / {suppressed} |",
        f"| delivery actions | {', '.join(candidate.delivery_actions) or '(none recorded)'} |",
        f"| sources | {', '.join(candidate.sources) or '(none recorded)'} |",
        "",
    ]

    histogram = _histogram(candidate.fired_at_list)
    if histogram:
        lines += ["### Fires by day (UTC)", "", "| day | fires |", "|---|---|"]
        lines += [f"| {day} | {count} |" for day, count in histogram]
        lines.append("")

    if candidate.silent:
        lines += [
            "### Silent failure",
            "",
            "Not one of these fires was confirmed delivered — every one was dropped, "
            "batched, dedup-suppressed, or failed to send. The `alert_fires` row is "
            "the ONLY trace this incident left, which is why this issue carries "
            f"`{SILENT_FAILURE_LABEL}`.",
            "",
        ]

    lines += [
        "### What to do",
        "",
        "1. Decide whether the underlying condition is still true.",
        "2. If it was handled deliberately and needs no work, stamp the "
        "acknowledgement so this routine stops selecting it:",
        "",
        "```sql",
        "INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired, ack_at)",
        f" VALUES ('{_sql_str(candidate.alert_type)}', '{_sql_str(candidate.subject_id)}',",
        f"         {_sql_ts(candidate.first_fired)}, {_sql_ts(candidate.last_fired)}, now())",
        " ON CONFLICT (alert_type, subject_id) DO UPDATE SET ack_at = now();",
        "```",
        "",
        "This is an upsert — not a bare `UPDATE` — because wrapper alert keys that "
        "page without `--dedup-minutes` (e.g. `overnight_follower_heartbeat_alert`, "
        "#1810) never create an `alert_dedup` row, and a bare `UPDATE` silently "
        "no-ops (0 rows) so the acknowledgement can never stick.",
        "",
        "3. Otherwise fix it and close this issue. A sticky close (no fire after "
        "closedAt + 1h, or an ack_at stamp) is enough — the routine will not mint "
        "a second number. A later fire reopens this issue (#1857).",
        "",
        "---",
        "",
        "Filed automatically by `scripts/critical_alert_promoter.py` (#1312). "
        "Part of #1309. Idempotent via the marker at the top of this body — "
        "do not delete it.",
    ]
    return "\n".join(lines)


def build_comment_body(candidate: Candidate, *, window_days: int) -> str:
    """Comment left on an existing #1311 repeat-alert issue.

    #1311 wins: the repeat-alert issue is the single tracking surface, and this
    comment just attaches the CRITICAL-severity context to it.
    """
    marker = render_marker(CRITICAL_NOTE_MARKER, candidate.alert_type, candidate.subject_id)
    lines = [
        marker,
        "",
        "**CRITICAL alert promoter (#1312)**",
        "",
        f"`{candidate.alert_type}` / `{candidate.subject_id}` also qualifies as an "
        "unresolved CRITICAL, but this repeat-alert issue (#1311) already tracks it, "
        "so no separate issue was filed.",
        "",
        f"- Actionable CRITICAL fires in the last {window_days}d: **{candidate.fires}** "
        f"({candidate.delivered_fires} delivered)",
        f"- First seen: {_fmt_ts(candidate.first_fired)}",
        f"- Last seen: {_fmt_ts(candidate.last_fired)}",
        f"- Sources: {', '.join(candidate.sources) or '(none recorded)'}",
    ]
    if candidate.silent:
        lines.append("- No fire was confirmed delivered — this was a **silent failure**.")
    lines += [
        "",
        "This note is posted once per alert key; the routine will stay quiet on "
        "subsequent runs.",
    ]
    return "\n".join(lines)


# ─── Incident aggregation (#1781) ──────────────────────────────────────────


def incident_labels(constituents: Sequence) -> list:
    """``reliability`` + ``P1`` for every incident; ``silent-failure`` only
    when EVERY subject's actionable fires went undelivered."""
    out = list(BASE_LABELS)
    if all(candidate.delivered_fires == 0 for candidate in constituents):
        out.append(SILENT_FAILURE_LABEL)
    return out


def build_incident_title(incident: "alert_incidents.Incident") -> str:
    start = incident.window_start.astimezone(timezone.utc)
    end = incident.window_end.astimezone(timezone.utc)
    return (
        f"[alert-incident] {incident.alert_type} — {len(incident.subjects)} subjects "
        f"correlated burst ({start:%Y-%m-%d %H:%M}–{end:%H:%M} UTC)"
    )


def build_incident_body(
    incident: "alert_incidents.Incident", constituents: Sequence
) -> str:
    """One issue for one correlated burst, carrying the full blast radius.

    The marker is byte-identical to repeat_alert_killer's incident marker, so
    either routine's rerun sees the other's issue. The per-subject ack SQL is
    the same format the per-key body uses.
    """
    minutes = max(
        int((incident.window_end - incident.window_start).total_seconds() // 60), 0
    )
    lines = [
        render_incident_marker(incident.alert_type, incident.window_start),
        "",
        f"**{len(constituents)} subjects** of `{incident.alert_type}` began firing within "
        f"{minutes} minutes of each other — a correlated burst, not "
        f"{len(constituents)} independent incidents.",
        "",
        "| field | value |",
        "|---|---|",
        f"| alert_type | `{incident.alert_type}` |",
        f"| subjects | {len(constituents)} |",
        f"| window start | {_fmt_ts(incident.window_start)} |",
        f"| window end | {_fmt_ts(incident.window_end)} |",
        "",
        "### Affected subjects",
        "",
        "| subject_id | actionable fires | first fired | last fired | delivered |",
        "|---|---|---|---|---|",
    ]
    for candidate in constituents:
        lines.append(
            f"| `{candidate.subject_id}` | {candidate.fires} "
            f"| {_fmt_ts(candidate.first_fired)} | {_fmt_ts(candidate.last_fired)} "
            f"| {candidate.delivered_fires} |"
        )
    lines += [
        "",
        "### Why these are one incident (#1781)",
        "",
        "When a shared dependency breaks, every subject relying on it trips its own "
        "alert within minutes, and one-issue-per-subject buries the single root cause "
        "under per-strategy noise. Same-type subjects whose actionable fires begin "
        "inside the cluster gap are correlated into this single issue. Selection is "
        "actionable-only: lifecycle notifications (STARTING/heartbeat/COMPLETED) and "
        "fires a later `lifecycle_resolved` event has closed never qualify, and a "
        "legacy dropped fire with no provable benign explanation stays actionable "
        "(fail-closed — a silently dropped failure still pages).",
        "",
    ]
    if all(candidate.delivered_fires == 0 for candidate in constituents):
        lines += [
            "### Silent failure",
            "",
            "Not one fire of any subject in this burst was confirmed delivered — the "
            "`alert_fires` rows are the only trace it left, hence the "
            f"`{SILENT_FAILURE_LABEL}` label.",
            "",
        ]
    lines += [
        "### What to do",
        "",
        "1. Fix the shared root cause; the subject table above is the blast radius.",
        "2. Acknowledge the subjects that need no further work so this routine stops "
        "selecting them:",
        "",
        "```sql",
    ]
    for candidate in constituents:
        lines += [
            "UPDATE alert_dedup SET ack_at = now()",
            f" WHERE alert_type = '{candidate.alert_type}'",
            f"   AND subject_id = '{candidate.subject_id}';",
            "",
        ]
    lines += [
        "```",
        "",
        "3. Closing is manual — resolution detection is deliberately out of scope "
        "(#1312 non-goals).",
        "",
        "---",
        "",
        "Filed automatically by `scripts/critical_alert_promoter.py` (#1781 incident "
        "aggregation over #1312). Idempotent via the marker at the top of this body — "
        "do not delete it.",
    ]
    return "\n".join(lines)


# ─── GitHub client (the only write surface) ────────────────────────────────


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    """Thin ``gh`` CLI wrapper. Substituted wholesale by the tests."""

    def __init__(self, repo: str, gh_bin: str = "gh", timeout: int = GH_TIMEOUT_SECONDS):
        self.repo = repo
        self.gh_bin = gh_bin
        self.timeout = timeout

    def _run(self, args: Sequence) -> str:
        cmd = [self.gh_bin] + list(args)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except FileNotFoundError as exc:
            raise GitHubError(f"{self.gh_bin} not found on PATH: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitHubError(f"gh timed out after {self.timeout}s: {' '.join(cmd)}") from exc
        if proc.returncode != 0:
            raise GitHubError(
                f"gh exited {proc.returncode}: {' '.join(cmd)}\n{proc.stderr.strip()}"
            )
        return proc.stdout

    def _list_issues(self, state: str, limit: int) -> list:
        raw = self._run(
            [
                "issue",
                "list",
                "--repo",
                self.repo,
                "--state",
                state,
                "--limit",
                str(limit),
                "--json",
                ISSUE_SCAN_JSON_FIELDS,
            ]
        )
        try:
            data = json.loads(raw or "[]")
        except ValueError as exc:
            raise GitHubError(f"gh issue list returned non-JSON: {exc}") from exc
        if not isinstance(data, list):
            raise GitHubError("gh issue list returned an unexpected shape")
        if len(data) >= limit:
            raise GitHubError(
                f"{state}-issue scan hit its {limit}-issue window — cannot "
                f"prove an existing tracking issue is not just outside it; filing nothing"
            )
        return data

    def list_open_issues(self) -> list:
        """Every open issue with its body, for local marker matching.

        Raises :class:`GitHubError` when the scan window saturates: a tracking
        issue could then be just outside it, and "did not see the marker" would
        become a duplicate filing. Fail CLOSED — the run aborts and pages.
        """
        return self._list_issues("open", OPEN_ISSUE_SCAN_LIMIT)

    def list_tracked_issues(self) -> list:
        """Open + closed issues with state/closedAt, for sticky-close matching.

        Either page saturating fails CLOSED — same reason as
        :meth:`list_open_issues`. Closed scan is how #1857 stops a human close
        from looking like "never tracked".
        """
        return self._list_issues("open", OPEN_ISSUE_SCAN_LIMIT) + self._list_issues(
            "closed", CLOSED_ISSUE_SCAN_LIMIT
        )

    def reopen_issue(self, number: int) -> None:
        self._run(["issue", "reopen", str(number), "--repo", self.repo])

    def issue_comment_bodies(self, number: int) -> list:
        raw = self._run(
            ["issue", "view", str(number), "--repo", self.repo, "--json", "comments"]
        )
        try:
            data = json.loads(raw or "{}")
        except ValueError as exc:
            raise GitHubError(f"gh issue view returned non-JSON: {exc}") from exc
        return [str(c.get("body") or "") for c in (data.get("comments") or [])]

    def create_issue(self, title: str, body: str, labels: Sequence) -> Optional[int]:
        out = post_json(self._run, f"repos/{self.repo}/issues", {
            "title": title, "body": body, "labels": list(labels),
        })
        try:
            return parse_issue_number(out)
        except (ValueError, TypeError) as exc:
            raise GitHubError("issue create returned an invalid issue number; verify markers before retrying") from exc

    def add_comment(self, number: int, body: str) -> None:
        post_json(self._run, f"repos/{self.repo}/issues/{number}/comments", {"body": body})


def find_issue_with_marker(
    issues: Sequence, marker: str, *, states: Optional[Sequence[str]] = None
) -> Optional[int]:
    """Lowest-numbered issue whose body contains ``marker``, else None.

    Exact substring match against the fetched bodies — never GitHub search,
    which does not reliably index HTML comments. ``states`` filters on the
    normalised GitHub state (OPEN/CLOSED); default is any state.
    """
    wanted = None if states is None else {str(s).upper() for s in states}
    matches = []
    for issue in issues:
        if marker not in str(issue.get("body") or "") or issue.get("number") is None:
            continue
        tracked = tracked_issue_from_gh(dict(issue))
        if tracked is None:
            continue
        if wanted is not None and tracked.state not in wanted:
            continue
        matches.append(int(tracked.number))
    return min(matches) if matches else None


def _issue_by_number(issues: Sequence, number: int) -> Optional[dict]:
    for issue in issues:
        try:
            if int(issue.get("number")) == int(number):
                return dict(issue)
        except (TypeError, ValueError):
            continue
    return None


# ─── Planning: where the #1311 precedence rule lives ───────────────────────


@dataclass
class Plan:
    candidate: Candidate
    action: str
    issue_number: Optional[int] = None
    reason: str = ""


def plan_candidate(candidate: Candidate, tracked_issues: Sequence) -> Plan:
    """Decide what to do with one candidate. BOTH markers are checked here.

    Order is the whole point:

      1. Our own marker already open  -> skip. Idempotency; never re-file.
      2. A #1311 repeat-alert issue open -> COMMENT on it, file nothing.
         **#1311 wins.** This is the branch that stops a chronic CRITICAL from
         generating two issues every night.
      3. A closed marker whose last fire is stale -> skip (#1857).
      4. A closed marker whose last fire is a relapse -> reopen, do not file.
      5. Neither -> file.
    """
    critical_marker = render_marker(
        CRITICAL_ALERT_MARKER, candidate.alert_type, candidate.subject_id
    )
    repeat_marker = render_marker(
        REPEAT_ALERT_MARKER, candidate.alert_type, candidate.subject_id
    )

    existing_critical = find_issue_with_marker(
        tracked_issues, critical_marker, states=("OPEN",)
    )
    if existing_critical is not None:
        return Plan(
            candidate,
            ACTION_SKIP_TRACKED,
            existing_critical,
            f"already tracked by #{existing_critical}",
        )

    repeat_issue = find_issue_with_marker(
        tracked_issues, repeat_marker, states=("OPEN",)
    )
    if repeat_issue is not None:
        return Plan(
            candidate,
            ACTION_COMMENT,
            repeat_issue,
            f"#1311 repeat-alert issue #{repeat_issue} takes precedence",
        )

    closed_number = find_issue_with_marker(
        tracked_issues, critical_marker, states=("CLOSED",)
    )
    if closed_number is None:
        closed_number = find_issue_with_marker(
            tracked_issues, repeat_marker, states=("CLOSED",)
        )
    if closed_number is not None:
        row = _issue_by_number(tracked_issues, closed_number) or {}
        tracked = tracked_issue_from_gh(row)
        closed_at = tracked.closed_at if tracked is not None else parse_closed_at(row)
        last_fired = candidate.last_fired or candidate.first_fired
        if last_fired is None or is_closed_stale(last_fired, closed_at):
            return Plan(
                candidate,
                ACTION_SKIP_CLOSED,
                closed_number,
                f"closed #{closed_number} is sticky (no relapse after close)",
            )
        return Plan(
            candidate,
            ACTION_REOPEN,
            closed_number,
            f"relapse after close; reopen #{closed_number} instead of filing a duplicate",
        )

    return Plan(candidate, ACTION_FILE, None, "no open issue carries either marker")


@dataclass
class Summary:
    candidates: int = 0
    filed: int = 0
    commented: int = 0
    skipped_tracked: int = 0
    skipped_noted: int = 0
    skipped_excluded: int = 0
    skipped_closed: int = 0
    reopened: int = 0
    deferred_by_limit: int = 0
    errors: int = 0
    filed_issues: list = field(default_factory=list)
    commented_issues: list = field(default_factory=list)
    reopened_issues: list = field(default_factory=list)

    def line(self) -> str:
        # `candidates` stays the raw selection count, so the dispositions below
        # sum back to it and a silent drop is impossible to hide.
        return (
            f"SUMMARY: candidates={self.candidates} filed={self.filed} "
            f"commented={self.commented} skipped_tracked={self.skipped_tracked} "
            f"skipped_noted={self.skipped_noted} skipped_excluded={self.skipped_excluded} "
            f"skipped_closed={self.skipped_closed} reopened={self.reopened} "
            f"deferred_by_limit={self.deferred_by_limit} errors={self.errors}"
        )


def run(
    conn,
    github: GitHubClient,
    *,
    now: Optional[datetime] = None,
    min_age_hours: int = DEFAULT_MIN_AGE_HOURS,
    window_days: int = DEFAULT_WINDOW_DAYS,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    exclude_alert_types: Sequence = DEFAULT_EXCLUDE_ALERT_TYPES,
    exclude_subject_patterns: Sequence = DEFAULT_EXCLUDE_SUBJECT_PATTERNS,
    incident_min_subjects: int = DEFAULT_INCIDENT_MIN_SUBJECTS,
    incident_cluster_gap_minutes: int = DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES,
) -> Summary:
    """Select, plan, and (unless ``dry_run``) act. Returns a :class:`Summary`.

    ``limit`` bounds the number of GitHub WRITES per run (files + comments +
    incident issues — one incident is one write). Skips are free and never
    consume it, so a backlog drains a few per night instead of dumping
    everything at once.

    The exclusion defaults are bound HERE rather than only in :func:`main`, so a
    direct ``run()`` call — which is how every test drives this — exercises the
    same gate production does. A gate that only exists on the CLI path is a gate
    the tests cannot see. Same for the incident-correlation defaults (#1781).
    """
    now = now or datetime.now(timezone.utc)
    oldest, newest = selection_bounds(now, min_age_hours, window_days)
    _log(
        f"window: {_fmt_ts(oldest)} <= fired_at < {_fmt_ts(newest)} "
        f"(min_age_hours={min_age_hours} window_days={window_days} limit={limit})"
    )

    assert_ack_table_present(conn)
    selected = fetch_candidates(conn, oldest=oldest, newest=newest)
    summary = Summary(candidates=len(selected))

    # Drop deliberate artifacts BEFORE anything reaches GitHub: an excluded key
    # must not consume --limit, must not cost a `gh` read, and must not be able
    # to reach a write path at all.
    candidates = []
    for candidate in selected:
        reason = excluded_reason(
            candidate.alert_type,
            candidate.subject_id,
            exclude_alert_types=exclude_alert_types,
            exclude_subject_patterns=exclude_subject_patterns,
        )
        if reason is not None:
            summary.skipped_excluded += 1
            _log(f"skip  {candidate.key}: {reason}")
            continue
        candidates.append(candidate)

    if not candidates:
        _log(
            f"nothing actionable: {len(selected)} selected, "
            f"{summary.skipped_excluded} excluded as deliberate artifacts"
        )
        return summary

    tracked_issues = github.list_tracked_issues()
    _log(f"scanned {len(tracked_issues)} tracked issues for markers")

    # ── #1781 incident aggregation: correlate BEFORE planning ────────────────
    # Same-type keys whose actionable fires begin within the cluster gap are
    # one burst. Per-key planning below keeps its #1311/#1312 behaviour for
    # keys that already have a tracking issue; every other absorbed key files
    # exactly ONE [alert-incident] issue instead of a dozen per-key issues.
    candidates_by_type: dict = {}
    candidate_by_key: dict = {}
    for candidate in candidates:
        candidate_by_key[(candidate.alert_type, candidate.subject_id)] = candidate
        if candidate.first_fired is not None:
            candidates_by_type.setdefault(candidate.alert_type, []).append(
                (candidate.subject_id, candidate.first_fired)
            )
    incidents, absorbed = alert_incidents.correlate(
        candidates_by_type,
        min_subjects=incident_min_subjects,
        cluster_gap=timedelta(minutes=incident_cluster_gap_minutes),
    )
    incident_for_key: dict = {}
    incident_state: dict = {}
    for incident in incidents:
        for subject in incident.subjects:
            incident_for_key[(incident.alert_type, subject)] = incident
        # Checked against open issues exactly like the per-key markers, so a
        # rerun over an already-filed burst is idempotent (skip, not re-file).
        incident_state[id(incident)] = {
            "incident": incident,
            "tracked": find_issue_with_marker(
                tracked_issues,
                render_incident_marker(incident.alert_type, incident.window_start),
                states=("OPEN",),
            ),
            "closed": find_issue_with_marker(
                tracked_issues,
                render_incident_marker(incident.alert_type, incident.window_start),
                states=("CLOSED",),
            ),
            "closed_action_taken": False,
            "closed_stale": False,
            "filed_this_run": False,
        }

    writes = 0
    for candidate in candidates:
        plan = plan_candidate(candidate, tracked_issues)

        if plan.action == ACTION_SKIP_TRACKED:
            summary.skipped_tracked += 1
            _log(f"skip  {candidate.key}: {plan.reason}")
            continue

        if plan.action == ACTION_SKIP_CLOSED:
            summary.skipped_closed += 1
            _log(f"skip  {candidate.key}: {plan.reason}")
            continue

        # A comment is only owed if we have not already left one.
        if plan.action == ACTION_COMMENT and plan.issue_number is not None:
            note_marker = render_marker(
                CRITICAL_NOTE_MARKER, candidate.alert_type, candidate.subject_id
            )
            # Read-only, so --dry-run does it too: a dry run that claims it
            # would comment on an issue it has already commented on is a lying
            # preview, and the preview is what gets reviewed before go-live.
            try:
                already_noted = any(
                    note_marker in body
                    for body in github.issue_comment_bodies(plan.issue_number)
                )
            except GitHubError as exc:
                # Cannot prove we have not already commented -> stay quiet.
                summary.errors += 1
                _warn(f"{candidate.key}: could not read #{plan.issue_number} comments ({exc}); skipping")
                continue
            if already_noted:
                summary.skipped_noted += 1
                _log(f"skip  {candidate.key}: #{plan.issue_number} already carries our note")
                continue

        # Absorbed keys never file per-key issues (#1781): the incident issue
        # carries the subjects instead. A key with an existing per-key issue
        # never reaches here — it was already handled (comment or skip) above,
        # which is exactly the R1-wins / own-marker-skip precedence preserved.
        incident = incident_for_key.get((candidate.alert_type, candidate.subject_id))
        if plan.action == ACTION_FILE and incident is not None:
            state = incident_state[id(incident)]
            if state["tracked"] is not None:
                summary.skipped_tracked += 1
                _log(
                    f"skip  {candidate.key}: absorbed into incident issue "
                    f"#{state['tracked']}"
                )
                continue
            if state["filed_this_run"]:
                summary.skipped_tracked += 1
                _log(f"skip  {candidate.key}: covered by the incident filed this run")
                continue
            if state["closed"] is not None:
                if not state["closed_action_taken"]:
                    constituents = [
                        candidate_by_key[(incident.alert_type, subject)]
                        for subject in incident.subjects
                    ]
                    relapse_times = [
                        constituent.last_fired or constituent.first_fired
                        for constituent in constituents
                    ]
                    relapse_clock = max(
                        (moment for moment in relapse_times if moment is not None),
                        default=incident.window_end,
                    )
                    state["closed_action_taken"] = True
                    if is_closed_stale(
                        relapse_clock,
                        parse_closed_at(
                            _issue_by_number(tracked_issues, state["closed"]) or {}
                        ),
                    ):
                        state["closed_stale"] = True
                        summary.skipped_closed += 1
                        _log(
                            f"skip-closed {candidate.key}: incident #{state['closed']} "
                            "is sticky"
                        )
                        continue
                    if writes >= limit:
                        summary.deferred_by_limit += 1
                        state["closed_action_taken"] = False
                        _log(
                            f"defer {candidate.key}: --limit {limit} reached "
                            "(incident reopen)"
                        )
                        continue
                    writes += 1
                    if dry_run:
                        summary.reopened += 1
                        _log(
                            f"[dry-run] WOULD REOPEN incident #{state['closed']} "
                            f"for {incident.alert_type}"
                        )
                        continue
                    try:
                        github.reopen_issue(int(state["closed"]))
                        summary.reopened += 1
                        summary.reopened_issues.append(int(state["closed"]))
                        _log(
                            f"reopened incident #{state['closed']} for "
                            f"{incident.alert_type}"
                        )
                    except GitHubError as exc:
                        summary.errors += 1
                        _warn(
                            f"incident {incident.alert_type}: reopen failed ({exc})"
                        )
                    continue
                if state["closed_stale"]:
                    summary.skipped_closed += 1
                else:
                    summary.skipped_tracked += 1
                _log(
                    f"skip  {candidate.key}: incident #{state['closed']} "
                    "already handled this run"
                )
                continue
            if writes >= limit:
                summary.deferred_by_limit += 1
                _log(f"defer {candidate.key}: --limit {limit} reached (incident burst)")
                continue
            # One incident == one write, exactly like one per-key file. Failed
            # or ambiguous requests consume the write-attempt cap too.
            writes += 1
            state["filed_this_run"] = True
            constituents = [
                candidate_by_key[(incident.alert_type, subject)]
                for subject in incident.subjects
            ]
            labels = incident_labels(constituents)
            if dry_run:
                summary.filed += 1
                _log(
                    f"[dry-run] WOULD FILE INCIDENT {incident.alert_type} "
                    f"({len(constituents)} subjects: {', '.join(incident.subjects)}) "
                    f"labels={','.join(labels)}"
                )
                continue
            try:
                number = github.create_issue(
                    build_incident_title(incident),
                    build_incident_body(incident, constituents),
                    labels,
                )
                summary.filed += 1
                if number is not None:
                    summary.filed_issues.append(number)
                _log(
                    f"filed incident {incident.alert_type} "
                    f"({len(constituents)} subjects) -> #{number}"
                )
            except GitHubError as exc:
                summary.errors += 1
                _warn(f"incident {incident.alert_type}: gh write failed ({exc})")
            continue

        if writes >= limit:
            summary.deferred_by_limit += 1
            _log(f"defer {candidate.key}: --limit {limit} reached")
            continue

        if dry_run:
            if plan.action == ACTION_FILE:
                summary.filed += 1
                _log(
                    f"[dry-run] would FILE {candidate.key} "
                    f"labels={','.join(candidate.labels())} ({plan.reason})"
                )
            elif plan.action == ACTION_REOPEN:
                summary.reopened += 1
                _log(
                    f"[dry-run] would REOPEN #{plan.issue_number} for {candidate.key} "
                    f"({plan.reason})"
                )
            else:
                summary.commented += 1
                _log(f"[dry-run] would COMMENT on #{plan.issue_number} for {candidate.key} ({plan.reason})")
            writes += 1
            continue

        writes += 1  # Failed or ambiguous requests consume the write-attempt cap too.
        try:
            if plan.action == ACTION_REOPEN:
                github.reopen_issue(int(plan.issue_number))
                github.add_comment(
                    int(plan.issue_number),
                    build_comment_body(candidate, window_days=window_days),
                )
                summary.reopened += 1
                summary.reopened_issues.append(int(plan.issue_number))
                _log(f"reopened #{plan.issue_number} for {candidate.key} ({plan.reason})")
            elif plan.action == ACTION_FILE:
                number = github.create_issue(
                    build_issue_title(candidate, min_age_hours),
                    build_issue_body(
                        candidate, min_age_hours=min_age_hours, window_days=window_days
                    ),
                    candidate.labels(),
                )
                summary.filed += 1
                if number is not None:
                    summary.filed_issues.append(number)
                _log(f"filed {candidate.key} -> #{number} ({plan.reason})")
            else:
                github.add_comment(
                    int(plan.issue_number),
                    build_comment_body(candidate, window_days=window_days),
                )
                summary.commented += 1
                summary.commented_issues.append(int(plan.issue_number))
                _log(f"commented on #{plan.issue_number} for {candidate.key} ({plan.reason})")
        except GitHubError as exc:
            summary.errors += 1
            _warn(f"{candidate.key}: gh write failed ({exc})")
            continue

    return summary


# ─── DB + CLI ──────────────────────────────────────────────────────────────


def db_connect():
    """Return a psycopg2 connection. Lazy import so the module is inspectable
    (and unit-testable) on hosts without psycopg2 installed."""
    import psycopg2  # type: ignore

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def _load_env() -> None:
    """Best-effort ``engine/.env`` load, reusing notify.py's loader."""
    try:
        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        from notify import load_dotenv  # type: ignore

        load_dotenv(ENGINE_DIR / ".env")
    except Exception as exc:  # pragma: no cover - environment dependent
        _warn(f"could not load engine/.env ({exc}); relying on the process environment")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="critical_alert_promoter.py",
        description=(
            "R2 (#1312): file a GitHub issue for every CRITICAL alert still "
            "unresolved after --min-age-hours with no tracked work. #1311 wins: "
            "an existing repeat-alert issue gets a comment, not a second issue."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be filed/commented. Creates nothing. Required for the first run.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Max GitHub writes (files + comments) per run (default {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help=f"Look back at most this many days (default {DEFAULT_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--min-age-hours",
        type=int,
        default=DEFAULT_MIN_AGE_HOURS,
        help=(
            "Ignore fires younger than this so live incidents are not double-tracked "
            f"(default {DEFAULT_MIN_AGE_HOURS})"
        ),
    )
    # Both flags follow `repeat_alert_killer.py --exclude-alert-type`: repeating
    # the flag REPLACES the default set rather than adding to it, so an operator
    # can always widen or fully clear the gate from the unit file.
    parser.add_argument(
        "--exclude-alert-type",
        action="append",
        default=None,
        metavar="TYPE",
        help=(
            "Never file for this alert_type (repeatable; exact, case-insensitive). "
            f"Replaces the default {list(DEFAULT_EXCLUDE_ALERT_TYPES)}."
        ),
    )
    parser.add_argument(
        "--exclude-subject",
        action="append",
        default=None,
        metavar="GLOB",
        help=(
            "Never file for a subject_id matching this glob (repeatable, "
            "case-insensitive) — deliberate failure probes. Replaces the default "
            f"{list(DEFAULT_EXCLUDE_SUBJECT_PATTERNS)}."
        ),
    )
    parser.add_argument(
        "--incident-min-subjects",
        type=int,
        default=DEFAULT_INCIDENT_MIN_SUBJECTS,
        help=(
            "Correlate same-type first-fires into ONE [alert-incident] issue only "
            "when at least this many DISTINCT subjects burst together (#1781; "
            f"default {DEFAULT_INCIDENT_MIN_SUBJECTS})"
        ),
    )
    parser.add_argument(
        "--incident-cluster-gap-minutes",
        type=int,
        default=DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES,
        help=(
            "Consecutive first-fires at most this many minutes apart count as one "
            f"correlated burst (#1781; default {DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES})"
        ),
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("RALPH_GH_REPO", DEFAULT_REPO),
        help=f"owner/name to file against (default {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--gh-bin",
        default=os.environ.get("RALPH_GH_BIN", "gh"),
        help="gh executable (default gh; override with RALPH_GH_BIN)",
    )
    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    _load_env()

    if args.limit < 0:
        _warn("--limit must be >= 0")
        return 1
    if args.incident_min_subjects < 1:
        _warn("--incident-min-subjects must be >= 1")
        return 1
    if args.incident_cluster_gap_minutes < 0:
        _warn("--incident-cluster-gap-minutes must be >= 0")
        return 1

    conn = None
    try:
        conn = db_connect()
        try:
            conn.set_session(readonly=True)
        except Exception:
            # Older psycopg2 / pooled connections may refuse; the queries are
            # SELECT-only regardless.
            pass
        summary = run(
            conn,
            GitHubClient(args.repo, gh_bin=args.gh_bin),
            min_age_hours=args.min_age_hours,
            window_days=args.window_days,
            limit=args.limit,
            dry_run=args.dry_run,
            exclude_alert_types=(
                args.exclude_alert_type
                if args.exclude_alert_type is not None
                else list(DEFAULT_EXCLUDE_ALERT_TYPES)
            ),
            exclude_subject_patterns=(
                args.exclude_subject
                if args.exclude_subject is not None
                else list(DEFAULT_EXCLUDE_SUBJECT_PATTERNS)
            ),
            incident_min_subjects=args.incident_min_subjects,
            incident_cluster_gap_minutes=args.incident_cluster_gap_minutes,
        )
    except Exception as exc:
        _warn(f"run failed: {exc}")
        return 1
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass

    print(summary.line(), flush=True)
    return 1 if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
