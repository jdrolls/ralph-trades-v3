"""Tests for scripts/critical_alert_promoter.py (R2 / issue #1312).

What these prove, in the order the issue's acceptance criteria list them:

  * the 24h..7d selection window boundaries (23h ago excluded, 25h ago
    included, 8d ago excluded) AND that those bounds actually reach the SQL,
  * that an `alert_dedup.ack_at` stamp removes a key from selection,
  * **#1311 precedence** — an existing repeat-alert issue produces a comment
    and ZERO new issues, and a second run stays silent,
  * `--limit` enforcement,
  * idempotency: a second run over the same data files nothing,
  * **#1781 outcome selection** — lifecycle-only keys, later resolutions,
    relapses, and legacy drops classify at read time; only actionable fires
    count and file,
  * **#1781 incident aggregation** — correlated bursts file one
    `[alert-incident]` issue carrying the full subject list; absorbed keys
    never double-file and a rerun is idempotent.

No Postgres and no `gh`: the DB is a fake cursor and GitHubClient is replaced
wholesale. The window assertions are honest because the bounds are computed in
Python by the code under test, passed to the query as parameters, and the query
text is asserted to compare them with the exact operators `row_in_window`
mirrors.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import critical_alert_promoter as cap  # noqa: E402
import alert_outcome  # noqa: E402


NOW = datetime(2026, 7, 28, 9, 15, 0, tzinfo=timezone.utc)


# ─── Fakes ─────────────────────────────────────────────────────────────────


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))
        if "to_regclass" in sql:
            self._conn._result = [("alert_dedup",)] if self._conn.ack_table else [(None,)]
            return
        self._conn._result = self._conn.select_rows(params or {})

    def fetchall(self):
        return self._conn._result

    def fetchone(self):
        return self._conn._result[0] if self._conn._result else None


class FakeConn:
    """Evaluates the selection predicate over in-memory `alert_fires` rows.

    Rows are dicts: alert_type, subject_id, fired_at, delivered, source,
    delivery_action, and optionally `outcome` (None = legacy row classified at
    read time). Classification goes through
    `alert_outcome.classify_legacy` — the module's own executable spec of
    `outcome_sql`, so the fake cannot drift from the real semantics (#1781).
    `rejection_events` feeds that derivation for legacy NULL-outcome rows.
    `acked` is the set of (alert_type, subject_id) keys with
    `alert_dedup.ack_at` set.
    """

    def __init__(self, rows=None, acked=None, ack_table=True, rejection_events=None):
        self.rows = list(rows or [])
        self.acked = set(acked or ())
        self.ack_table = ack_table
        self.rejection_events = list(rejection_events or ())
        self.executed = []
        self._result = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass

    def row_outcome(self, row):
        """COALESCE(row.outcome, classify_legacy(...)) — mirrors outcome_sql."""
        return cap.classify_legacy(
            row["alert_type"],
            row.get("delivery_action", "immediate"),
            row["subject_id"],
            row["fired_at"],
            self.rejection_events,
            stored_outcome=row.get("outcome"),
        )

    def counts_as_actionable(self, row):
        """Mirror of cap.actionable_filter_sql("af").

        A STORED outcome escalates unless it is one of the KNOWN non-actionable
        literals (an unknown future literal escalates — fail-closed); a NULL
        outcome goes through derivation and escalates only as 'unclassified'.
        """
        stored = row.get("outcome")
        if stored is not None:
            return stored not in alert_outcome.NON_ACTIONABLE_OUTCOMES
        return self.row_outcome(row) == alert_outcome.OUTCOME_UNCLASSIFIED

    def _resolution_suppressed(self, alert_type, subject_id):
        """Python mirror of cap.resolution_suppression_sql("af").

        Deliberately UNBOUNDED by the selection window, exactly like the SQL
        EXISTS: it scans every row of the key, so a lifecycle_resolved row
        newer than the window can still suppress — and an actionable fire
        AFTER the resolution (a relapse) defeats it. No actionable fires ->
        max() is NULL -> no suppression.
        """
        key_rows = [
            row
            for row in self.rows
            if row["alert_type"] == alert_type and row["subject_id"] == subject_id
        ]
        actionable_times = [
            row["fired_at"]
            for row in key_rows
            if self.counts_as_actionable(row)
        ]
        if not actionable_times:
            return False
        last_actionable = max(actionable_times)
        return any(
            row.get("outcome") == "lifecycle_resolved" and row["fired_at"] > last_actionable
            for row in key_rows
        )

    def select_rows(self, params):
        oldest = params["oldest"]
        newest = params["newest"]
        groups = {}
        for row in self.rows:
            key = (row["alert_type"], row["subject_id"])
            if key in self.acked:
                continue
            # Mirrors SELECTION_SQL's severity + window predicate.
            if row.get("severity", "CRITICAL") != "CRITICAL":
                continue
            if not cap.row_in_window(row["fired_at"], oldest, newest):
                continue
            groups.setdefault(key, []).append(row)

        out = []
        for (alert_type, subject_id), members in groups.items():
            # Mirrors SELECTION_SQL's HAVING: only actionable fires count and
            # a later lifecycle_resolved fire suppresses the key (#1781).
            actionable = [
                m for m in members if self.counts_as_actionable(m)
            ]
            if not actionable:
                continue
            if self._resolution_suppressed(alert_type, subject_id):
                continue
            fired = sorted(m["fired_at"] for m in actionable)
            out.append(
                (
                    alert_type,
                    subject_id,
                    len(actionable),
                    fired[0],
                    fired[-1],
                    sum(1 for m in actionable if m.get("delivered")),
                    sorted({m.get("source", "test") for m in actionable}),
                    sorted({m.get("delivery_action", "immediate") for m in actionable}),
                    fired,
                )
            )
        # ORDER BY max actionable fired_at DESC, then actionable count DESC.
        out.sort(key=lambda r: (r[4], r[2]), reverse=True)
        return out


class FakeGitHub:
    def __init__(self, issues=None, comments=None):
        self.issues = list(issues or [])
        self.comments = dict(comments or {})
        self.created = []
        self.added_comments = []
        self.reopened = []
        self._next_number = 9000

    def list_open_issues(self):
        return [dict(i) for i in self.issues if str(i.get("state") or "open").upper() != "CLOSED"]

    def list_tracked_issues(self):
        return [dict(i) for i in self.issues]

    def issue_comment_bodies(self, number):
        return list(self.comments.get(int(number), []))

    def create_issue(self, title, body, labels):
        self._next_number += 1
        self.created.append(
            {"number": self._next_number, "title": title, "body": body, "labels": list(labels)}
        )
        # A filed issue is immediately visible to any later run.
        self.issues.append({
            "number": self._next_number, "title": title, "body": body, "state": "OPEN",
        })
        return self._next_number

    def add_comment(self, number, body):
        self.added_comments.append({"number": int(number), "body": body})
        self.comments.setdefault(int(number), []).append(body)

    def reopen_issue(self, number):
        self.reopened.append(int(number))
        for issue in self.issues:
            if issue.get("number") == int(number):
                issue["state"] = "OPEN"
                issue["closedAt"] = None


def fire(alert_type="engine-stopped", subject_id="global", *, ago_hours=25, **kwargs):
    row = {
        "alert_type": alert_type,
        "subject_id": subject_id,
        "fired_at": NOW - timedelta(hours=ago_hours),
        "delivered": kwargs.pop("delivered", True),
        "source": kwargs.pop("source", "premarket-check"),
        "delivery_action": kwargs.pop("delivery_action", "immediate"),
    }
    row.update(kwargs)
    return row


def rejection_event(strategy_id=12, instrument="NQ", *, detected_at,
                    action_taken="alert_skipped_forward_test",
                    reason="db_pos=1 nt_pos=0"):
    """An nt_rejection_events row for the legacy-outcome derivation fixture.

    `detected_at` is a NAIVE datetime (the real column is a TIMESTAMP); the
    +/-90-minute nearest-match window against fired_at is the classification
    contract, so fixtures place events just inside it.
    """
    return {
        "event_type": "position_mismatch",
        "action_taken": action_taken,
        "reason": reason,
        "detected_at": detected_at,
        "strategy_id": strategy_id,
        "instrument": instrument,
    }


def burst_rows(alert_type="ibkr-disconnected", count=12, *, step_minutes=2,
               base_ago_hours=30, **kwargs):
    """N same-type subjects whose first (and only) fires step apart by
    `step_minutes` — a correlated burst when the steps fit the cluster gap."""
    return [
        fire(
            alert_type,
            f"strat-{i}:NQ",
            fired_at=NOW - timedelta(hours=base_ago_hours, minutes=i * step_minutes),
            **kwargs,
        )
        for i in range(count)
    ]


def repeat_issue(number, alert_type, subject_id):
    return {
        "number": number,
        "title": f"[repeat-alert] {alert_type}",
        "body": "chronic\n"
        + cap.render_marker(cap.REPEAT_ALERT_MARKER, alert_type, subject_id),
    }


def critical_issue(number, alert_type, subject_id):
    return {
        "number": number,
        "title": f"[critical-alert] {alert_type}",
        "body": cap.render_marker(cap.CRITICAL_ALERT_MARKER, alert_type, subject_id),
    }


# ─── Selection window boundaries ───────────────────────────────────────────


class SelectionWindowTests(unittest.TestCase):
    def setUp(self):
        self.oldest, self.newest = cap.selection_bounds(NOW, 24, 7)

    def test_23h_ago_is_excluded_as_a_live_incident(self):
        self.assertFalse(cap.row_in_window(NOW - timedelta(hours=23), self.oldest, self.newest))

    def test_25h_ago_is_included(self):
        self.assertTrue(cap.row_in_window(NOW - timedelta(hours=25), self.oldest, self.newest))

    def test_8d_ago_is_excluded_as_history(self):
        self.assertFalse(cap.row_in_window(NOW - timedelta(days=8), self.oldest, self.newest))

    def test_exactly_24h_is_excluded_boundary_is_exclusive(self):
        self.assertFalse(cap.row_in_window(NOW - timedelta(hours=24), self.oldest, self.newest))

    def test_exactly_7d_is_included_boundary_is_inclusive(self):
        self.assertTrue(cap.row_in_window(NOW - timedelta(days=7), self.oldest, self.newest))

    def test_bounds_are_the_documented_offsets(self):
        self.assertEqual(self.newest, NOW - timedelta(hours=24))
        self.assertEqual(self.oldest, NOW - timedelta(days=7))

    def test_empty_window_is_rejected(self):
        with self.assertRaises(ValueError):
            cap.selection_bounds(NOW, min_age_hours=24 * 8, window_days=7)

    def test_sql_compares_bounds_with_the_operators_row_in_window_mirrors(self):
        """Guards against the Python mirror drifting from the query."""
        self.assertIn("af.fired_at >= %(oldest)s", cap.SELECTION_SQL)
        self.assertIn("af.fired_at < %(newest)s", cap.SELECTION_SQL)
        self.assertIn("af.severity = 'CRITICAL'", cap.SELECTION_SQL)
        self.assertIn("ad.ack_at IS NOT NULL", cap.SELECTION_SQL)

    def test_sql_excludes_non_actionable_outcomes_fail_open(self):
        """V5.4 (#1802/#1781): expected suppression and benign close lag are
        forensic, not actionable. NULL outcome is unclassified and MUST stay
        selectable (fail-open) — the COALESCE guarantees that."""
        self.assertIn(
            "COALESCE(af.outcome, 'actionable') NOT IN "
            "('expected_suppressed', 'benign_close_lag')",
            cap.SELECTION_SQL,
        )

    def test_sql_aggregates_carry_the_actionable_filter(self):
        """#1781: every aggregate counts ACTIONABLE fires, not severity alone."""
        actionable = cap.actionable_filter_sql("af")
        # The outcome classification is embedded verbatim — outcome_sql's
        # literal string (with its nt_rejection_events join) must appear.
        self.assertIn(cap.outcome_sql("af"), cap.SELECTION_SQL)
        self.assertIn(actionable, cap.SELECTION_SQL)
        for fragment in (
            f"count(*) FILTER (WHERE {actionable})",
            f"min(af.fired_at) FILTER (WHERE {actionable})",
            f"max(af.fired_at) FILTER (WHERE {actionable})",
            f"count(*) FILTER (WHERE af.delivered AND {actionable})",
            f"array_agg(DISTINCT af.source) FILTER (WHERE {actionable})",
            f"array_agg(DISTINCT af.delivery_action) FILTER (WHERE {actionable})",
            f"array_agg(af.fired_at ORDER BY af.fired_at) FILTER (WHERE {actionable})",
        ):
            self.assertIn(fragment, cap.SELECTION_SQL)
        # 7 aggregates + HAVING + 2 ORDER BY terms = 10 embeddings.
        self.assertEqual(cap.SELECTION_SQL.count("FILTER (WHERE"), 10)

    def test_sql_having_resolution_suppression_and_ordering(self):
        """#1781: >=1 actionable fire, not resolution-suppressed, newest first."""
        actionable = cap.actionable_filter_sql("af")
        suppression = cap.resolution_suppression_sql("af")
        self.assertIn(suppression, cap.SELECTION_SQL)
        self.assertIn(f"HAVING count(*) FILTER (WHERE {actionable}) >= 1", cap.SELECTION_SQL)
        self.assertIn(f"AND NOT {suppression}", cap.SELECTION_SQL)
        self.assertIn(
            f"ORDER BY max(af.fired_at) FILTER (WHERE {actionable}) DESC", cap.SELECTION_SQL
        )
        self.assertIn(f"count(*) FILTER (WHERE {actionable}) DESC", cap.SELECTION_SQL)

    def test_computed_bounds_reach_the_query_as_parameters(self):
        conn = FakeConn(rows=[fire(ago_hours=25)])
        cap.fetch_candidates(conn, oldest=self.oldest, newest=self.newest)
        sql, params = conn.executed[-1]
        self.assertIs(sql, cap.SELECTION_SQL)
        self.assertEqual(params, {"oldest": self.oldest, "newest": self.newest})

    def test_end_to_end_window_selection(self):
        conn = FakeConn(
            rows=[
                fire("too-new", "s1", ago_hours=23),
                fire("in-window", "s2", ago_hours=25),
                fire("too-old", "s3", ago_hours=24 * 8),
            ]
        )
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.candidates, 1)
        self.assertEqual([c["title"] for c in github.created][0].split()[1], "in-window")


# ─── Outcome-aware selection (#1781) ───────────────────────────────────────


class OutcomeSelectionTests(unittest.TestCase):
    """Selection counts actionable fires, not severity alone (#1781).

    Legacy rows (outcome NULL) classify through alert_outcome's read-time
    derivation inside FakeConn; new rows carry an explicit stored outcome.
    """

    def test_lifecycle_only_key_is_not_selected(self):
        """STARTING/heartbeat/COMPLETED rows aggregate to zero actionable fires."""
        rows = [
            fire("reconcile_mismatch", "12:NQ", ago_hours=31, outcome="lifecycle_start", delivery_action="drop"),
            fire("reconcile_mismatch", "12:NQ", ago_hours=30, outcome="lifecycle_progress", delivery_action="drop"),
            fire("reconcile_mismatch", "12:NQ", ago_hours=29, outcome="lifecycle_success", delivery_action="drop"),
        ]
        conn = FakeConn(rows=rows)
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.candidates, 0, "lifecycle-only noise must not qualify")
        self.assertEqual(github.created, [])

    def test_later_resolved_row_suppresses_even_from_outside_the_window(self):
        """The resolved row is 2h old — inside NO window (newest is 24h ago) —
        yet it suppresses: the EXISTS is unbounded by the window. Its later
        RESOLVED event does not extend unresolved age."""
        rows = [
            fire("reconcile_mismatch", "7:NQ", ago_hours=30, delivery_action="drop", delivered=False),
            fire("reconcile_mismatch", "7:NQ", ago_hours=2, outcome="lifecycle_resolved"),
        ]
        conn = FakeConn(rows=rows)
        summary = cap.run(conn, FakeGitHub(), now=NOW, limit=10)
        self.assertEqual(summary.candidates, 0)

    def test_relapse_after_resolution_files_again(self):
        """An actionable fire AFTER the resolution defeats the suppression."""
        rows = [
            fire("engine-stopped", "global", ago_hours=50, outcome="lifecycle_resolved"),
            fire("engine-stopped", "global", ago_hours=25, outcome="actionable"),
        ]
        conn = FakeConn(rows=rows)
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.candidates, 1)
        self.assertEqual(summary.filed, 1)

    def test_legacy_benign_close_lag_drop_is_not_selected(self):
        """A dropped reconcile fire the engine proved benign must not page."""
        fired_utc = NOW - timedelta(hours=30)
        row = fire(
            "reconcile_mismatch", "12:NQ",
            ago_hours=30, delivery_action="drop", delivered=False, outcome=None,
        )
        events = [rejection_event(detected_at=fired_utc.replace(tzinfo=None) + timedelta(minutes=3))]
        conn = FakeConn(rows=[row], rejection_events=events)
        summary = cap.run(conn, FakeGitHub(), now=NOW, limit=10)
        self.assertEqual(summary.candidates, 0)

    def test_legacy_drop_with_no_matching_event_still_pages_fail_closed(self):
        """No provable benign explanation -> 'unclassified' -> actionable.

        Blanket-ignoring dropped fires would be the exact silence #1781
        forbids: a genuinely silent dropped failure pages until proven benign.
        """
        row = fire(
            "reconcile_mismatch", "12:NQ",
            ago_hours=30, delivery_action="drop", delivered=False, outcome=None,
        )
        conn = FakeConn(rows=[row])
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.candidates, 1)
        self.assertEqual(summary.filed, 1)

    def test_actionable_stored_outcome_files_per_key_as_today(self):
        conn = FakeConn(rows=[fire("engine-stopped", "global", ago_hours=25, outcome="actionable")])
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.filed, 1)
        self.assertIn("[critical-alert]", github.created[0]["title"])

    def test_aggregates_count_actionable_fires_only(self):
        rows = (
            [fire("t", "s", ago_hours=26 + i, outcome="actionable") for i in range(2)]
            + [fire("t", "s", ago_hours=40 + i, outcome="lifecycle_progress") for i in range(3)]
        )
        conn = FakeConn(rows=rows)
        candidates = cap.fetch_candidates(
            conn, oldest=NOW - timedelta(days=7), newest=NOW - timedelta(hours=24)
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].fires, 2, "lifecycle rows enter grouping but never count")
        self.assertEqual(candidates[0].first_fired, NOW - timedelta(hours=27))
        self.assertEqual(candidates[0].last_fired, NOW - timedelta(hours=26))

    def test_stored_outcome_short_circuits_legacy_derivation(self):
        """COALESCE order: a stored outcome wins even over a matching event."""
        fired_utc = NOW - timedelta(hours=30)
        events = [rejection_event(detected_at=fired_utc.replace(tzinfo=None))]
        conn = FakeConn(
            rows=[
                fire(
                    "reconcile_mismatch", "12:NQ",
                    ago_hours=30, delivery_action="drop", delivered=False,
                    outcome="actionable",
                )
            ],
            rejection_events=events,
        )
        candidates = cap.fetch_candidates(
            conn, oldest=NOW - timedelta(days=7), newest=NOW - timedelta(hours=24)
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].fires, 1)

    def test_selection_vocabulary_is_the_modules_not_a_copy(self):
        """FakeConn classifies through alert_outcome's own spec
        (classify_legacy + counts_as_actionable), so it cannot drift from the
        SQL. 'unclassified' escalating IS the fail-closed posture, and an
        UNKNOWN stored literal must escalate too (#1837's rule, kept).
        """
        self.assertIn("unclassified", alert_outcome.ACTIONABLE_OUTCOMES)
        for literal in ("expected_suppressed", "benign_close_lag", "lifecycle_resolved"):
            self.assertIn(literal, alert_outcome.NON_ACTIONABLE_OUTCOMES)
        self.assertNotIn("mystery-literal", alert_outcome.NON_ACTIONABLE_OUTCOMES)
        row = fire(
            "reconcile_mismatch", "12:NQ",
            ago_hours=30, delivery_action="drop", delivered=False, outcome=None,
        )
        conn = FakeConn(rows=[row])
        self.assertEqual(conn.row_outcome(row), "unclassified")
        self.assertEqual(
            conn.row_outcome({**row, "outcome": "actionable"}), "actionable"
        )
        # Unknown stored literal escalates (counts as actionable).
        self.assertTrue(conn.counts_as_actionable({**row, "outcome": "mystery-literal"}))
        # Known non-actionable literals do not.
        self.assertFalse(conn.counts_as_actionable({**row, "outcome": "expected_suppressed"}))
        self.assertFalse(conn.counts_as_actionable({**row, "outcome": "lifecycle_success"}))


# ─── Incident aggregation (#1781) ──────────────────────────────────────────


class IncidentAggregationTests(unittest.TestCase):
    """A correlated burst files ONE [alert-incident] issue, not N per-key
    issues — and absorbed keys never double-file. R1/#1311 still wins for any
    absorbed key that already has a repeat-alert issue.
    """

    def test_correlated_burst_files_one_incident_issue(self):
        conn = FakeConn(rows=burst_rows(count=12))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=20)

        self.assertEqual(summary.filed, 1)
        self.assertEqual(len(github.created), 1)
        created = github.created[0]
        self.assertTrue(
            created["title"].startswith(
                "[alert-incident] ibkr-disconnected — 12 subjects correlated burst"
            ),
            created["title"],
        )
        self.assertIn("reliability", created["labels"])
        self.assertIn("P1", created["labels"])
        for i in range(12):
            self.assertIn(f"strat-{i}:NQ", created["body"], "full blast radius in the body")
        self.assertIn("UPDATE alert_dedup SET ack_at = now()", created["body"])
        self.assertTrue(
            all(not c["title"].startswith("[critical-alert]") for c in github.created),
            "absorbed keys file NO per-key issues",
        )
        self.assertEqual(summary.skipped_tracked, 11, "the other 11 keys are covered")
        self.assertEqual(summary.candidates, 12)

    def test_burst_wider_than_the_cluster_gap_files_per_key(self):
        conn = FakeConn(rows=burst_rows(count=12, step_minutes=20))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=20)
        self.assertEqual(summary.filed, 12)
        self.assertEqual(len(github.created), 12)
        self.assertTrue(
            all(c["title"].startswith("[critical-alert]") for c in github.created),
            "20-minute steps exceed the 15m default gap: no correlation",
        )

    def test_cluster_below_min_subjects_files_per_key(self):
        conn = FakeConn(rows=burst_rows(count=4))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.filed, 4)
        self.assertTrue(
            all(c["title"].startswith("[critical-alert]") for c in github.created),
            "4 subjects < min_subjects 5: no incident",
        )

    def test_second_run_with_incident_issue_open_refiles_nothing(self):
        conn = FakeConn(rows=burst_rows(count=6))
        github = FakeGitHub()
        first = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(first.filed, 1)

        second = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(len(github.created), 1, "the incident issue is not re-filed")
        self.assertEqual(second.filed, 0)
        self.assertEqual(second.commented, 0)
        self.assertEqual(second.skipped_tracked, 6, "absorbed keys skip via the incident marker")

    def _closed_incident(self, number, closed_at):
        incidents, _ = cap.alert_incidents.correlate(
            {"ibkr-disconnected": [
                (f"strat-{i}:NQ", NOW - timedelta(hours=30, minutes=i * 2))
                for i in range(6)
            ]},
            min_subjects=5,
            cluster_gap=timedelta(minutes=15),
        )
        incident = incidents[0]
        return {
            "number": number,
            "body": cap.render_incident_marker(
                incident.alert_type, incident.window_start
            ),
            "state": "CLOSED",
            "closedAt": closed_at,
        }

    def test_closed_stale_incident_is_not_refiled_on_second_pass(self):
        github = FakeGitHub(issues=[self._closed_incident(1900, "2026-07-27T03:00:00Z")])
        conn = FakeConn(rows=burst_rows(count=6))
        first = cap.run(conn, github, now=NOW, limit=10)
        second = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(0, first.filed)
        self.assertGreaterEqual(first.skipped_closed, 1)
        self.assertEqual(0, second.filed)
        self.assertGreaterEqual(second.skipped_closed, 1)
        self.assertEqual([], github.created)
        self.assertEqual([], github.reopened)

    def test_closed_relapsed_incident_reopens_once(self):
        github = FakeGitHub(issues=[self._closed_incident(1901, "2026-07-27T00:00:00Z")])
        summary = cap.run(FakeConn(rows=burst_rows(count=6)), github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.reopened)
        self.assertEqual([1901], github.reopened)
        self.assertEqual([], github.created)

    def test_closed_incident_with_missing_closed_at_reopens(self):
        github = FakeGitHub(issues=[self._closed_incident(1902, None)])
        summary = cap.run(FakeConn(rows=burst_rows(count=6)), github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.reopened)
        self.assertEqual([1902], github.reopened)
        self.assertEqual([], github.created)

    def test_absorbed_subject_with_a_repeat_alert_issue_still_gets_the_comment(self):
        """#1311 wins per key even inside a burst; the incident still carries
        the full blast radius."""
        github = FakeGitHub(issues=[repeat_issue(1311, "ibkr-disconnected", "strat-0:NQ")])
        summary = cap.run(FakeConn(rows=burst_rows(count=6)), github, now=NOW, limit=10)

        self.assertEqual(summary.commented, 1)
        self.assertEqual(github.added_comments[0]["number"], 1311)
        self.assertEqual(summary.filed, 1)
        self.assertTrue(github.created[0]["title"].startswith("[alert-incident]"))
        self.assertIn("strat-0:NQ", github.created[0]["body"])

    def test_absorbed_subject_with_its_own_critical_issue_is_skipped_but_listed(self):
        github = FakeGitHub(issues=[critical_issue(1400, "ibkr-disconnected", "strat-0:NQ")])
        summary = cap.run(FakeConn(rows=burst_rows(count=6)), github, now=NOW, limit=10)

        self.assertEqual(summary.filed, 1)
        # strat-0: own-marker skip. strat-1: filed the incident. strat-2..5:
        # covered by the incident filed this run.
        self.assertEqual(summary.skipped_tracked, 5)
        self.assertIn("strat-0:NQ", github.created[0]["body"])

    def test_incident_is_labelled_silent_failure_only_when_every_subject_was_silent(self):
        all_silent = FakeConn(rows=burst_rows(count=5, delivered=False, delivery_action="drop"))
        github = FakeGitHub()
        cap.run(all_silent, github, now=NOW, limit=10)
        self.assertIn("silent-failure", github.created[0]["labels"])

        rows = burst_rows(count=5, delivered=False, delivery_action="drop")
        rows[0]["delivered"] = True
        github = FakeGitHub()
        cap.run(FakeConn(rows=rows), github, now=NOW, limit=10)
        self.assertNotIn("silent-failure", github.created[0]["labels"])

    def test_limit_counts_one_incident_as_one_write(self):
        conn = FakeConn(rows=burst_rows(count=6))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=1)
        self.assertEqual(summary.filed, 1)
        self.assertEqual(len(github.created), 1)
        self.assertEqual(summary.deferred_by_limit, 0, "the burst needed exactly one write")

    def test_dry_run_previews_the_incident_without_filing(self):
        conn = FakeConn(rows=burst_rows(count=5))
        github = FakeGitHub()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            summary = cap.run(conn, github, now=NOW, limit=10, dry_run=True)
        self.assertEqual(github.created, [])
        self.assertEqual(summary.filed, 1)
        output = buffer.getvalue()
        self.assertIn("WOULD FILE INCIDENT", output)
        self.assertIn("strat-0:NQ", output)

    def test_incident_min_subjects_flag_widens_the_gate(self):
        conn = FakeConn(rows=burst_rows(count=12))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=20, incident_min_subjects=13)
        self.assertEqual(summary.filed, 12, "13-subject floor: the 12-burst files per key")

    def test_incident_cluster_gap_flag_tightens_the_burst(self):
        conn = FakeConn(rows=burst_rows(count=6, step_minutes=2))
        github = FakeGitHub()
        summary = cap.run(
            conn, github, now=NOW, limit=10, incident_cluster_gap_minutes=1
        )
        self.assertEqual(summary.filed, 6, "1-minute gap: 2-minute steps no longer correlate")

    def test_incident_flags_default_to_the_correlate_defaults(self):
        self.assertEqual(cap.DEFAULT_INCIDENT_MIN_SUBJECTS, 5)
        self.assertEqual(cap.DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES, 15)
        args = cap.build_parser().parse_args([])
        self.assertEqual(args.incident_min_subjects, 5)
        self.assertEqual(args.incident_cluster_gap_minutes, 15)

    def test_incident_marker_format_and_encoding(self):
        start = datetime(2026, 7, 27, 3, 15, tzinfo=timezone.utc)
        self.assertEqual(
            cap.render_incident_marker("ibkr-disconnected", start),
            "<!-- routine:alert-incident:ibkr-disconnected:20260727T0315 -->",
        )
        # Same percent-encoding helper as the per-key markers.
        self.assertEqual(
            cap.render_incident_marker("copy_trade:divergence", start),
            "<!-- routine:alert-incident:copy_trade%3Adivergence:20260727T0315 -->",
        )
        # Naive timestamps are stamped UTC.
        self.assertEqual(
            cap.render_incident_marker("t", datetime(2026, 7, 27, 3, 15)),
            "<!-- routine:alert-incident:t:20260727T0315 -->",
        )

    def test_incident_marker_is_byte_identical_to_1311s(self):
        """R1 and R2 must render the same incident marker or each re-files the
        other's burst. Skipped until R1's helper lands (concurrent builder)."""
        try:
            import repeat_alert_killer  # noqa: WPS433
        except Exception as exc:  # pragma: no cover - mid-land or absent
            self.skipTest(f"repeat_alert_killer unavailable: {exc}")
        theirs = getattr(repeat_alert_killer, "render_incident_marker", None) or getattr(
            repeat_alert_killer, "incident_marker", None
        )
        if theirs is None:  # pragma: no cover - R1 not landed yet
            self.skipTest("repeat_alert_killer has no incident-marker helper yet")
        start = datetime(2026, 7, 27, 3, 15, tzinfo=timezone.utc)
        self.assertEqual(cap.render_incident_marker("t", start), theirs("t", start))


# ─── Acknowledgement skip ──────────────────────────────────────────────────


class AcknowledgementTests(unittest.TestCase):
    def test_acked_key_is_not_selected(self):
        conn = FakeConn(
            rows=[fire("acked-type", "acct-1"), fire("open-type", "acct-2")],
            acked={("acked-type", "acct-1")},
        )
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.candidates, 1)
        self.assertEqual(len(github.created), 1)
        self.assertIn("open-type", github.created[0]["title"])

    def test_missing_alert_dedup_table_fails_closed(self):
        conn = FakeConn(rows=[fire()], ack_table=False)
        github = FakeGitHub()
        with self.assertRaises(RuntimeError):
            cap.run(conn, github, now=NOW)
        self.assertEqual(github.created, [])


# ─── #1311 precedence — the load-bearing behaviour ─────────────────────────


class PrecedenceTests(unittest.TestCase):
    def test_existing_repeat_alert_issue_gets_a_comment_and_no_new_issue(self):
        conn = FakeConn(rows=[fire("copier-dark", "BX-1"), fire("copier-dark", "BX-1", ago_hours=30)])
        github = FakeGitHub(issues=[repeat_issue(1311, "copier-dark", "BX-1")])

        summary = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(github.created, [], "#1311 wins — nothing may be filed")
        self.assertEqual(summary.filed, 0)
        self.assertEqual(summary.commented, 1)
        self.assertEqual(len(github.added_comments), 1)
        self.assertEqual(github.added_comments[0]["number"], 1311)
        self.assertIn(
            cap.render_marker(cap.CRITICAL_NOTE_MARKER, "copier-dark", "BX-1"),
            github.added_comments[0]["body"],
        )

    def test_second_run_over_a_commented_repeat_issue_stays_silent(self):
        conn = FakeConn(rows=[fire("copier-dark", "BX-1")])
        github = FakeGitHub(issues=[repeat_issue(1311, "copier-dark", "BX-1")])

        cap.run(conn, github, now=NOW, limit=10)
        second = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(len(github.added_comments), 1, "must not comment every run")
        self.assertEqual(github.created, [])
        self.assertEqual(second.skipped_noted, 1)

    def test_both_markers_are_checked_before_filing(self):
        """Only the repeat marker present -> comment. Only ours -> skip."""
        conn = FakeConn(rows=[fire("t-repeat", "s"), fire("t-mine", "s"), fire("t-fresh", "s")])
        github = FakeGitHub(
            issues=[
                repeat_issue(1311, "t-repeat", "s"),
                critical_issue(1400, "t-mine", "s"),
            ]
        )

        summary = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(summary.candidates, 3)
        self.assertEqual(summary.commented, 1)
        self.assertEqual(summary.skipped_tracked, 1)
        self.assertEqual(summary.filed, 1)
        self.assertEqual(len(github.created), 1)
        self.assertIn("t-fresh", github.created[0]["title"])

    def test_our_marker_wins_over_repeat_marker_when_both_exist(self):
        """Both open -> nothing at all; the pair is already tracked twice over."""
        conn = FakeConn(rows=[fire("chronic", "s")])
        github = FakeGitHub(
            issues=[repeat_issue(1311, "chronic", "s"), critical_issue(1400, "chronic", "s")]
        )
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(github.created, [])
        self.assertEqual(github.added_comments, [])
        self.assertEqual(summary.skipped_tracked, 1)

    def test_marker_match_is_exact_per_subject(self):
        """A repeat issue for a DIFFERENT subject must not suppress filing."""
        conn = FakeConn(rows=[fire("copier-dark", "BX-1")])
        github = FakeGitHub(issues=[repeat_issue(1311, "copier-dark", "BX-2")])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.filed, 1)
        self.assertEqual(github.added_comments, [])

    def test_idempotent_across_two_consecutive_runs(self):
        conn = FakeConn(rows=[fire("engine-stopped", "global")])
        github = FakeGitHub()
        first = cap.run(conn, github, now=NOW, limit=10)
        second = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(first.filed, 1)
        self.assertEqual(second.filed, 0)
        self.assertEqual(second.skipped_tracked, 1)
        self.assertEqual(len(github.created), 1)


# ─── Exclusion gate (#1447 face 1, the #1312 half) ─────────────────────────


# The exact production row #1447 named: PR #1341's deliberate OnFailure= probe,
# CRITICAL, unacknowledged, filed through the generic notify-unit-failure.sh
# handler. Confirmed present in ralph-live `alert_fires` on 2026-08-10.
PROBE_TYPE = "unit_failure"
PROBE_SUBJECT = "ralph-1341-onfailure-probe.service"
# Same alert_type, real incident — the row that proves the gate is keyed on the
# subject and did NOT blind the routine to genuine unit failures.
REAL_UNIT_SUBJECT = "ralph-sunday-ibkr-backfill.service"


class ExclusionGateTests(unittest.TestCase):
    def test_deliberate_onfailure_probe_is_not_filed_by_default(self):
        """The #1447 regression: a probe made to fail earned a P1 issue."""
        conn = FakeConn(rows=[fire(PROBE_TYPE, PROBE_SUBJECT)])
        github = FakeGitHub()

        summary = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(github.created, [], "a deliberate probe must never be filed")
        self.assertEqual(summary.filed, 0)
        self.assertEqual(summary.candidates, 1, "it is still SELECTED, just not filed")
        self.assertEqual(summary.skipped_excluded, 1)

    def test_a_real_unit_failure_of_the_same_type_still_files(self):
        """Excluding by subject, not by type — otherwise this gate hides incidents."""
        conn = FakeConn(rows=[fire(PROBE_TYPE, REAL_UNIT_SUBJECT)])
        github = FakeGitHub()

        summary = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(summary.filed, 1)
        self.assertEqual(summary.skipped_excluded, 0)
        self.assertIn(REAL_UNIT_SUBJECT, github.created[0]["title"])

    def test_the_routine_never_files_an_issue_about_itself(self):
        conn = FakeConn(rows=[fire("critical-alert-promoter", "wrapper")])
        github = FakeGitHub()

        summary = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(github.created, [])
        self.assertEqual(summary.skipped_excluded, 1)

    def test_excluded_candidates_consume_no_limit_and_no_gh_writes(self):
        """An excluded key must not push a real incident past --limit."""
        rows = [fire(PROBE_TYPE, PROBE_SUBJECT, ago_hours=25)]
        rows += [fire(f"real-{i}", f"subj-{i}", ago_hours=26 + i) for i in range(2)]
        conn = FakeConn(rows=rows)
        github = FakeGitHub()

        summary = cap.run(conn, github, now=NOW, limit=2)

        self.assertEqual(summary.filed, 2, "both real incidents fit under --limit 2")
        self.assertEqual(summary.deferred_by_limit, 0)
        self.assertEqual(summary.skipped_excluded, 1)
        self.assertNotIn(
            PROBE_SUBJECT, "".join(c["title"] for c in github.created)
        )

    def test_an_all_excluded_window_never_touches_github(self):
        conn = FakeConn(rows=[fire(PROBE_TYPE, PROBE_SUBJECT)])

        class ExplodingGitHub(FakeGitHub):
            def list_open_issues(self):  # pragma: no cover - must not run
                raise AssertionError("gh must not be called when nothing is actionable")

            def list_tracked_issues(self):  # pragma: no cover - must not run
                raise AssertionError("gh must not be called when nothing is actionable")

        summary = cap.run(conn, ExplodingGitHub(), now=NOW, limit=10)
        self.assertEqual(summary.skipped_excluded, 1)
        self.assertEqual(summary.filed, 0)

    def test_dispositions_sum_back_to_the_selected_count(self):
        """`candidates` stays the raw selection, so no drop can hide in the gap."""
        conn = FakeConn(
            rows=[
                fire(PROBE_TYPE, PROBE_SUBJECT),
                fire("tracked", "s"),
                fire("fresh", "s"),
            ]
        )
        github = FakeGitHub(issues=[critical_issue(1400, "tracked", "s")])

        s = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(s.candidates, 3)
        self.assertEqual(
            s.filed + s.commented + s.skipped_tracked + s.skipped_noted
            + s.skipped_excluded + s.skipped_closed + s.reopened
            + s.deferred_by_limit,
            s.candidates,
        )
        self.assertIn("skipped_excluded=1", s.line())


class ExcludedReasonUnitTests(unittest.TestCase):
    """The gate is a pure function, so its contract is provable without a DB."""

    def test_returns_none_for_an_ordinary_incident(self):
        self.assertIsNone(cap.excluded_reason("engine_failure", "ralph-engine.service"))

    def test_matches_regardless_of_case_on_both_fields(self):
        self.assertIsNotNone(cap.excluded_reason("CRITICAL-ALERT-PROMOTER", "wrapper"))
        self.assertIsNotNone(cap.excluded_reason("unit_failure", PROBE_SUBJECT.upper()))

    def test_glob_case_folding_does_not_depend_on_the_host_filesystem(self):
        """fnmatchcase on pre-lowered operands — fnmatch() would differ Mac vs Linux."""
        self.assertIsNotNone(
            cap.excluded_reason(
                "t", "RALPH-9-ONFAILURE-PROBE.SERVICE",
                exclude_subject_patterns=("*-OnFailure-Probe.service",),
            )
        )

    def test_alert_type_match_is_exact_not_a_substring(self):
        self.assertIsNone(
            cap.excluded_reason("critical-alert-promoter-downstream", "s")
        )

    def test_empty_exclusion_sets_let_everything_through(self):
        self.assertIsNone(
            cap.excluded_reason(
                PROBE_TYPE, PROBE_SUBJECT,
                exclude_alert_types=(), exclude_subject_patterns=(),
            )
        )

    def test_blank_entries_are_ignored_rather_than_matching_everything(self):
        self.assertIsNone(
            cap.excluded_reason(
                "anything", "any-subject",
                exclude_alert_types=("", "   "), exclude_subject_patterns=("", "  "),
            )
        )

    def test_reason_names_the_field_that_matched(self):
        self.assertIn("subject_id", cap.excluded_reason(PROBE_TYPE, PROBE_SUBJECT))
        self.assertIn(
            "alert_type", cap.excluded_reason("critical-alert-promoter", "wrapper")
        )


class ExclusionCliTests(unittest.TestCase):
    def test_flags_default_to_none_so_main_can_tell_unset_from_cleared(self):
        args = cap.build_parser().parse_args([])
        self.assertIsNone(args.exclude_alert_type)
        self.assertIsNone(args.exclude_subject)

    def test_flags_are_repeatable(self):
        args = cap.build_parser().parse_args(
            ["--exclude-subject", "a*", "--exclude-subject", "b*", "--exclude-alert-type", "t"]
        )
        self.assertEqual(args.exclude_subject, ["a*", "b*"])
        self.assertEqual(args.exclude_alert_type, ["t"])

    def test_defaults_match_the_repeat_alert_killer_self_exclusion_convention(self):
        self.assertEqual(cap.DEFAULT_EXCLUDE_ALERT_TYPES, ("critical-alert-promoter",))
        self.assertEqual(
            cap.DEFAULT_EXCLUDE_SUBJECT_PATTERNS, ("*-onfailure-probe.service",)
        )


# ─── --limit ───────────────────────────────────────────────────────────────


class LimitTests(unittest.TestCase):
    def _many(self, count):
        return [fire(f"type-{i}", f"subj-{i}", ago_hours=25 + i) for i in range(count)]

    def test_default_limit_is_five(self):
        self.assertEqual(cap.DEFAULT_LIMIT, 5)
        self.assertEqual(cap.build_parser().parse_args([]).limit, 5)

    def test_limit_caps_filings(self):
        conn = FakeConn(rows=self._many(9))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=5)
        self.assertEqual(len(github.created), 5)
        self.assertEqual(summary.filed, 5)
        self.assertEqual(summary.deferred_by_limit, 4)
        self.assertEqual(summary.candidates, 9)

    def test_limit_counts_comments_as_writes_too(self):
        conn = FakeConn(rows=self._many(4))
        github = FakeGitHub(issues=[repeat_issue(1311, "type-0", "subj-0")])
        summary = cap.run(conn, github, now=NOW, limit=2)
        self.assertEqual(summary.commented + summary.filed, 2)
        self.assertEqual(summary.deferred_by_limit, 2)

    def test_skips_do_not_consume_the_limit(self):
        conn = FakeConn(rows=self._many(4))
        github = FakeGitHub(issues=[critical_issue(1400, "type-0", "subj-0")])
        summary = cap.run(conn, github, now=NOW, limit=3)
        self.assertEqual(summary.skipped_tracked, 1)
        self.assertEqual(summary.filed, 3)
        self.assertEqual(summary.deferred_by_limit, 0)

    def test_limit_zero_writes_nothing(self):
        conn = FakeConn(rows=self._many(3))
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=0)
        self.assertEqual(github.created, [])
        self.assertEqual(summary.deferred_by_limit, 3)


# ─── Dry run, labels, body ─────────────────────────────────────────────────


class DryRunTests(unittest.TestCase):
    def test_dry_run_creates_nothing(self):
        conn = FakeConn(rows=[fire("engine-stopped", "global")])
        github = FakeGitHub()
        summary = cap.run(conn, github, now=NOW, limit=10, dry_run=True)
        self.assertEqual(github.created, [])
        self.assertEqual(github.added_comments, [])
        self.assertEqual(summary.filed, 1)

    def test_dry_run_respects_an_already_posted_note(self):
        conn = FakeConn(rows=[fire("copier-dark", "BX-1")])
        note = cap.render_marker(cap.CRITICAL_NOTE_MARKER, "copier-dark", "BX-1")
        github = FakeGitHub(
            issues=[repeat_issue(1311, "copier-dark", "BX-1")], comments={1311: [note]}
        )
        summary = cap.run(conn, github, now=NOW, limit=10, dry_run=True)
        self.assertEqual(summary.commented, 0)
        self.assertEqual(summary.skipped_noted, 1)


class LabelAndBodyTests(unittest.TestCase):
    def test_delivered_alert_gets_base_labels_only(self):
        conn = FakeConn(rows=[fire("engine-stopped", "global", delivered=True)])
        github = FakeGitHub()
        cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(github.created[0]["labels"], ["reliability", "P1"])

    def test_never_delivered_alert_is_labelled_silent_failure(self):
        conn = FakeConn(
            rows=[
                fire("digest-dead", "global", delivered=False, delivery_action="drop"),
                fire("digest-dead", "global", ago_hours=40, delivered=False, delivery_action="drop"),
            ]
        )
        github = FakeGitHub()
        cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(github.created[0]["labels"], ["reliability", "P1", "silent-failure"])
        self.assertIn("Silent failure", github.created[0]["body"])

    def test_issue_body_carries_our_marker_and_the_evidence(self):
        conn = FakeConn(
            rows=[
                fire("engine-stopped", "global", ago_hours=25, source="premarket-check"),
                fire("engine-stopped", "global", ago_hours=50, source="health-check.sh"),
            ]
        )
        github = FakeGitHub()
        cap.run(conn, github, now=NOW, limit=10)
        body = github.created[0]["body"]
        self.assertTrue(
            body.startswith(
                cap.render_marker(cap.CRITICAL_ALERT_MARKER, "engine-stopped", "global")
            )
        )
        self.assertIn("premarket-check", body)
        self.assertIn("health-check.sh", body)
        self.assertIn("Fires by day (UTC)", body)
        self.assertIn("INSERT INTO alert_dedup", body)
        self.assertIn(
            "(alert_type, subject_id, first_fired, last_fired, ack_at)", body
        )
        self.assertIn("ON CONFLICT (alert_type, subject_id) DO UPDATE SET ack_at = now();", body)
        self.assertNotIn("UPDATE alert_dedup SET ack_at", body)

    def test_issue_body_ack_upsert_covers_missing_dedup_row(self):
        """#1810: wrapper keys (no --dedup-minutes) never create an alert_dedup
        row, so the ack must be an upsert — a bare UPDATE no-ops on 0 rows."""
        conn = FakeConn(
            rows=[
                fire("engine-stopped", "global", ago_hours=25, source="premarket-check"),
            ]
        )
        github = FakeGitHub()
        cap.run(conn, github, now=NOW, limit=10)
        body = github.created[0]["body"]
        self.assertIn("'engine-stopped'", body)
        self.assertIn("'global'", body)
        # Timestamps are rendered as quoted UTC ISO literals, never bare Nones.
        sql_block = body.split("```sql")[1].split("```")[0]
        self.assertNotIn("None", sql_block)
        self.assertIn("+00:00", sql_block)
        # The INSERT itself must stamp ack_at — a row created with ack_at NULL
        # would leave the promoter's NOT EXISTS (ack_at IS NOT NULL) unsatisfied.
        self.assertIn(", now())", sql_block)
        # A quote-bearing subject must not break the generated literal.
        evil = FakeConn(rows=[fire("t", "sub'ject", ago_hours=25)])
        github2 = FakeGitHub()
        cap.run(evil, github2, now=NOW, limit=10)
        body2 = github2.created[0]["body"]
        self.assertIn("'sub''ject'", body2)

    def test_marker_formats_are_the_ones_the_issue_specifies(self):
        self.assertEqual(
            cap.render_marker(cap.CRITICAL_ALERT_MARKER, "t", "s"),
            "<!-- routine:critical-alert:t:s -->",
        )
        self.assertEqual(
            cap.render_marker(cap.REPEAT_ALERT_MARKER, "t", "s"),
            "<!-- routine:repeat-alert:t:s -->",
        )


class MarkerSanitizationTests(unittest.TestCase):
    """Regressions for the marker-corruption defects (shared with #1311).

    Before the fix a ``subject_id`` containing ``-->`` closed the HTML comment
    early, and a ``:`` in either field made two distinct alert keys render one
    byte-identical marker — so the second key was reported as already-tracked
    forever, and a truncated marker re-filed on every run.
    """

    TERMINATOR_KEY = ("engine-stopped", "seat--> x")
    ALIAS_A = ("copy_trade:divergence", "seat-341")
    ALIAS_B = ("copy_trade", "divergence:seat-341")

    def _markers(self, key):
        return [
            cap.render_marker(template, *key)
            for template in (
                cap.CRITICAL_ALERT_MARKER,
                cap.REPEAT_ALERT_MARKER,
                cap.CRITICAL_NOTE_MARKER,
            )
        ]

    def test_ordinary_names_are_left_readable(self):
        self.assertEqual("engine-stopped", cap.encode_marker_field("engine-stopped"))
        self.assertEqual("BX-1", cap.encode_marker_field("BX-1"))

    def test_injected_terminator_never_reaches_any_marker(self):
        for rendered in self._markers(self.TERMINATOR_KEY):
            self.assertEqual(1, rendered.count("-->"), rendered)
            self.assertTrue(rendered.endswith(" -->"), rendered)
            self.assertIn("%3E", rendered)

    def test_encoding_is_lossless(self):
        for key in (self.TERMINATOR_KEY, self.ALIAS_A, self.ALIAS_B):
            for field in key:
                self.assertEqual(field, unquote(cap.encode_marker_field(field)))

    def test_colon_in_a_field_cannot_alias_two_distinct_keys(self):
        for a, b in zip(self._markers(self.ALIAS_A), self._markers(self.ALIAS_B)):
            self.assertNotEqual(a, b, "distinct alert keys must never share one marker")

    def test_encoding_is_injective_against_pre_encoded_input(self):
        self.assertNotEqual(
            cap.render_marker(cap.CRITICAL_ALERT_MARKER, "a:b", "s"),
            cap.render_marker(cap.CRITICAL_ALERT_MARKER, "a%3Ab", "s"),
        )

    def test_hostile_keys_file_once_and_never_again(self):
        rows = [
            fire(alert_type, subject_id)
            for alert_type, subject_id in (self.TERMINATOR_KEY, self.ALIAS_A, self.ALIAS_B)
        ]
        conn = FakeConn(rows=rows)
        github = FakeGitHub()

        first = cap.run(conn, github, now=NOW, limit=10)
        second = cap.run(conn, github, now=NOW, limit=10)

        self.assertEqual(3, first.filed, "the aliasing pair must file two SEPARATE issues")
        self.assertEqual(3, len(github.created))
        # Each filed body must carry a DISTINCT marker. Two bodies sharing one
        # marker is the aliasing bug: whichever is looked up second is reported
        # as already-tracked by the other one's issue, forever.
        markers = {
            cap.render_marker(cap.CRITICAL_ALERT_MARKER, alert_type, subject_id)
            for alert_type, subject_id in (self.TERMINATOR_KEY, self.ALIAS_A, self.ALIAS_B)
        }
        self.assertEqual(3, len(markers), "three keys must produce three markers")
        for expected in markers:
            owners = [i for i in github.created if expected in i["body"]]
            self.assertEqual(1, len(owners), f"exactly one issue must carry {expected}")
        self.assertEqual(0, second.filed, "second pass must file zero")
        self.assertEqual(3, second.skipped_tracked)
        self.assertEqual(3, len(github.created))

    def test_alias_pair_does_not_cross_suppress_via_the_repeat_marker(self):
        """A #1311 issue for ALIAS_A must not silence ALIAS_B."""
        conn = FakeConn(rows=[fire(*self.ALIAS_B)])
        github = FakeGitHub(issues=[repeat_issue(1311, *self.ALIAS_A)])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(1, summary.filed)
        self.assertEqual([], github.added_comments)


class ClosedIssueTests(unittest.TestCase):
    """#1857: a human close must not look like 'never tracked'."""

    def test_closed_stale_critical_issue_is_not_refiled(self):
        last = NOW - timedelta(hours=25)
        closed_at = last.strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = FakeConn(rows=[fire("engine-stopped", "global", fired_at=last)])
        github = FakeGitHub(issues=[{
            "number": 1852,
            "title": "[critical-alert] engine-stopped",
            "body": cap.render_marker(cap.CRITICAL_ALERT_MARKER, "engine-stopped", "global"),
            "state": "CLOSED",
            "closedAt": closed_at,
        }])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.skipped_closed)
        self.assertEqual([], github.created)
        self.assertEqual([], github.reopened)

    def test_closed_issue_inside_one_hour_grace_is_stale(self):
        last = NOW - timedelta(hours=25)
        closed_at = (last - timedelta(seconds=33)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = FakeConn(rows=[fire("engine-stopped", "global", fired_at=last)])
        github = FakeGitHub(issues=[{
            "number": 1747,
            "title": "prior",
            "body": cap.render_marker(cap.CRITICAL_ALERT_MARKER, "engine-stopped", "global"),
            "state": "CLOSED",
            "closedAt": closed_at,
        }])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.skipped_closed)

    def test_closed_issue_relapse_reopens_instead_of_filing(self):
        last = NOW - timedelta(hours=25)
        closed_at = (last - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = FakeConn(rows=[fire("engine-stopped", "global", fired_at=last)])
        github = FakeGitHub(issues=[{
            "number": 1762,
            "title": "prior",
            "body": cap.render_marker(cap.CRITICAL_ALERT_MARKER, "engine-stopped", "global"),
            "state": "CLOSED",
            "closedAt": closed_at,
        }])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.reopened)
        self.assertEqual([1762], github.reopened)
        self.assertEqual([], github.created)

    def test_closed_issue_with_missing_closed_at_reopens_instead_of_filing(self):
        last = NOW - timedelta(hours=25)
        conn = FakeConn(rows=[fire("engine-stopped", "global", fired_at=last)])
        github = FakeGitHub(issues=[{
            "number": 1763,
            "body": cap.render_marker(cap.CRITICAL_ALERT_MARKER, "engine-stopped", "global"),
            "state": "CLOSED",
            "closedAt": None,
        }])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(0, summary.filed)
        self.assertEqual(1, summary.reopened)
        self.assertEqual([1763], github.reopened)
        self.assertEqual([], github.created)


class ScanWindowTests(unittest.TestCase):
    """The open-issue scan is the whole lookup, so saturating it must not be
    mistaken for "no marker found" — that is a duplicate filing."""

    def _client(self, count):
        payload = json.dumps(
            [{"number": n, "title": "t", "body": "b"} for n in range(count)]
        )

        class Client(cap.GitHubClient):
            def _run(self, args):
                return payload

        return Client("jdrolls/ralph-trades-v3")

    def test_saturated_scan_window_fails_closed(self):
        with self.assertRaises(cap.GitHubError):
            self._client(cap.OPEN_ISSUE_SCAN_LIMIT).list_open_issues()

    def test_unsaturated_scan_window_is_returned(self):
        issues = self._client(cap.OPEN_ISSUE_SCAN_LIMIT - 1).list_open_issues()
        self.assertEqual(cap.OPEN_ISSUE_SCAN_LIMIT - 1, len(issues))


class RepeatAlertKillerContractTests(unittest.TestCase):
    """The #1311 precedence rule is only as good as the marker string match.

    Both routines render the repeat-alert marker independently. If #1311's
    format ever drifts, this routine silently stops seeing its issues and the
    duplicate-filing failure returns with no other symptom. Skipped rather than
    failed when #1311 is not present, so this file stands alone.
    """

    def test_repeat_alert_marker_is_byte_identical_to_1311s(self):
        try:
            import repeat_alert_killer  # noqa: WPS433
        except Exception as exc:  # pragma: no cover - #1311 not deployed here
            self.skipTest(f"repeat_alert_killer unavailable: {exc}")
        theirs = repeat_alert_killer.marker("engine-stopped", "global")
        mine = cap.render_marker(cap.REPEAT_ALERT_MARKER, "engine-stopped", "global")
        self.assertEqual(mine, theirs)

    def test_field_encoding_matches_1311s_on_hostile_keys(self):
        """Both routines must sanitise identically, or #1311 precedence breaks.

        If one encodes `-->`/`:` and the other does not, this routine stops
        recognising #1311's issues and every chronic CRITICAL is tracked twice.
        """
        try:
            import repeat_alert_killer  # noqa: WPS433
        except Exception as exc:  # pragma: no cover - #1311 not deployed here
            self.skipTest(f"repeat_alert_killer unavailable: {exc}")
        for alert_type, subject_id in (
            ("engine-stopped", "seat--> x"),
            ("copy_trade:divergence", "seat-341"),
            ("copy_trade", "divergence:seat-341"),
            ("weird name", "50%_dd"),
        ):
            self.assertEqual(
                repeat_alert_killer.marker(alert_type, subject_id),
                cap.render_marker(cap.REPEAT_ALERT_MARKER, alert_type, subject_id),
                f"marker drift on ({alert_type!r}, {subject_id!r})",
            )


class GhFailureTests(unittest.TestCase):
    def test_failed_create_consumes_the_write_attempt_limit(self):
        class Broken(FakeGitHub):
            attempts = 0

            def create_issue(self, title, body, labels):
                self.attempts += 1
                raise cap.GitHubError("scoped credential rejected")

        conn = FakeConn(rows=[fire("type-0", "s0"), fire("type-1", "s1")])
        github = Broken()
        summary = cap.run(conn, github, now=NOW, limit=1)
        self.assertEqual(1, github.attempts)
        self.assertEqual((0, 1, 1), (summary.filed, summary.errors, summary.deferred_by_limit))

    def test_a_failed_create_does_not_abort_the_run(self):
        class Flaky(FakeGitHub):
            def create_issue(self, title, body, labels):
                if "type-0" in title:
                    raise cap.GitHubError("boom")
                return super().create_issue(title, body, labels)

        conn = FakeConn(rows=[fire("type-0", "s0", ago_hours=25), fire("type-1", "s1", ago_hours=26)])
        github = Flaky()
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(summary.errors, 1)
        self.assertEqual(summary.filed, 1)

    def test_unreadable_comments_suppress_the_comment(self):
        class NoComments(FakeGitHub):
            def issue_comment_bodies(self, number):
                raise cap.GitHubError("rate limited")

        conn = FakeConn(rows=[fire("copier-dark", "BX-1")])
        github = NoComments(issues=[repeat_issue(1311, "copier-dark", "BX-1")])
        summary = cap.run(conn, github, now=NOW, limit=10)
        self.assertEqual(github.added_comments, [])
        self.assertEqual(github.created, [])
        self.assertEqual(summary.errors, 1)


if __name__ == "__main__":
    unittest.main()
