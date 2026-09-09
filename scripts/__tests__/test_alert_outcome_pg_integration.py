"""REAL-Postgres integration test for the #1781 outcome classification SQL.

The R1/R2 unit tests use in-memory fakes, which is exactly how the two
blocking pre-merge defects escaped review: a scalar subquery returning NULL
through an outer COALESCE, and an unaliased FROM clause. This module executes
the actually-rendered SELECTION_SQL / FIRES_SQL against a throwaway
PostgreSQL 16 and asserts the replay corpus from issue #1781 end to end.

Skipped (not failed) when no PostgreSQL is reachable at ALERT_OUTCOME_PG_DSN
or postgresql://postgres:postgres@127.0.0.1:5433/ralph — run it with any
throwaway instance, e.g.:

    docker run -d --rm --name ralph-1781-pg -e POSTGRES_PASSWORD=postgres \
        -e POSTGRES_DB=ralph -p 127.0.0.1:5433:5432 postgres:16
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import critical_alert_promoter as cap  # noqa: E402
import repeat_alert_killer as rak  # noqa: E402
import alert_incidents  # noqa: E402

DSN = os.environ.get(
    "ALERT_OUTCOME_PG_DSN",
    "postgresql://postgres:postgres@127.0.0.1:5433/ralph",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_fires (
  id              bigserial   PRIMARY KEY,
  alert_type      text        NOT NULL,
  subject_id      text        NOT NULL,
  severity        text        NOT NULL,
  fired_at        timestamptz NOT NULL DEFAULT now(),
  delivery_action text        NOT NULL,
  delivered       boolean     NOT NULL,
  source          text        NOT NULL,
  message_hash    text,
  payload         jsonb,
  outcome         text
);
CREATE TABLE IF NOT EXISTS nt_rejection_events (
  id            bigserial PRIMARY KEY,
  event_type    TEXT,
  strategy_id   INTEGER,
  sim_account   TEXT,
  instrument    TEXT,
  sim_pos       INTEGER,
  follower_pos  INTEGER,
  reason        TEXT,
  action_taken  TEXT,
  detected_at   TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS alert_dedup (
  alert_type   text        NOT NULL,
  subject_id   text        NOT NULL,
  first_fired  timestamptz NOT NULL,
  last_fired   timestamptz NOT NULL,
  ack_at       timestamptz,
  PRIMARY KEY (alert_type, subject_id)
);
CREATE INDEX IF NOT EXISTS idx_nt_rej_detected ON nt_rejection_events (detected_at DESC);
"""

NOW = datetime(2026, 9, 9, 9, 0, tzinfo=timezone.utc)


def _pg():
    import psycopg2

    return psycopg2.connect(DSN)


def _pg_available() -> bool:
    try:
        conn = _pg()
        conn.close()
        return True
    except Exception:
        return False


def _insert_fire(cur, alert_type, subject_id, *, fired_at, delivery_action="drop",
                 delivered=False, severity="CRITICAL", outcome=None, source="engine/src/live/executor.py"):
    cur.execute(
        """INSERT INTO alert_fires
             (alert_type, subject_id, severity, fired_at, delivery_action,
              delivered, source, outcome)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (alert_type, subject_id, severity, fired_at, delivery_action,
         delivered, source, outcome),
    )


def _insert_rejection(cur, strategy_id, instrument, *, detected_at, reason, action_taken):
    cur.execute(
        """INSERT INTO nt_rejection_events
             (event_type, strategy_id, instrument, reason, action_taken, detected_at)
           VALUES ('position_mismatch', %s, %s, %s, %s, %s)""",
        (strategy_id, instrument, reason, action_taken, detected_at),
    )


@pytest.mark.skipif(not _pg_available(), reason="no throwaway PostgreSQL at ALERT_OUTCOME_PG_DSN")
class TestOutcomeSQLAgainstRealPostgres(unittest.TestCase):
    """Executed, not mirrored: the rendered R1/R2 queries must classify the
    #1781 replay corpus exactly as the issue's acceptance criteria require."""

    def setUp(self):
        self.conn = _pg()
        self.conn.autocommit = True
        cur = self.conn.cursor()
        cur.execute(SCHEMA)
        cur.execute("TRUNCATE alert_fires, nt_rejection_events, alert_dedup")
        cur.execute("SET TIME ZONE 'UTC'")
        self.cur = self.cur_base = cur

    def tearDown(self):
        self.conn.close()

    # ── corpus builders ────────────────────────────────────────────────

    def _load_replay_corpus(self):
        """The 2026-09-08 production shapes behind #1748-#1768/#1802-#1806.

        * 12 strategies: legacy benign close-lag rows (NULL outcome, drop,
          CRITICAL, db_pos=+-1/nt_pos=0), each with its OWN paired rejection
          event 1s earlier — exactly how the engine writes forensics (one
          event per fire, "about one second before" the close), spread over
          3+ days (old code: twelve P1 issues).
        * one legacy silent failure: reconcile_mismatch/drop/NULL with NO
          rejection event anywhere (the missing-creds shape) — must still
          escalate (fail-closed; regression for the NULL-COALESCE hole).
        * a lifecycle-only key: STARTING/heartbeat/COMPLETED CRITICAL rows.
        * a divergence key: actionable fire 30h ago + lifecycle_resolved 3h
          ago (resolution must suppress) — plus a relapse key where a later
          actionable fire follows the resolution (must re-file).
        * one genuine actionable mismatch that paged.
        * an unknown-outcome-literal row AFTER a resolution (must re-file:
          unknown stored literals count as actionable — regression for the
          resolution-suppression inner max() using actionable_filter_sql).
        """
        cur = self.cur
        # 12 benign per-strategy replay keys.
        for i in range(12):
            sid = 1050 + i
            subject = f"{sid}:GC.v.0"
            for d in range(4):
                fire_at = NOW - timedelta(days=3, minutes=i) + timedelta(days=d)
                _insert_rejection(cur, sid, "GC.v.0", detected_at=fire_at - timedelta(seconds=1),
                                  reason="db_pos=1 nt_pos=0",
                                  action_taken="alert_skipped_forward_test")
                _insert_fire(cur, "reconcile_mismatch", subject,
                             fired_at=fire_at + timedelta(seconds=1),
                             delivery_action="drop", delivered=False, outcome=None)
        # The silent failure: dropped, unexplained, NULL outcome.
        for d in range(2):
            _insert_fire(cur, "reconcile_mismatch", "9999:QM.v.0",
                         fired_at=NOW - timedelta(hours=30 + d),
                         delivery_action="drop", delivered=False, outcome=None)
        # Lifecycle-only weekend-refresh key.
        for d in range(3):
            _insert_fire(cur, "weekend_winner_refresh_alert", "winner_refresh",
                         fired_at=NOW - timedelta(hours=48 + d * 12),
                         delivery_action="immediate", delivered=True,
                         outcome="lifecycle_success")
        # Divergence resolved 3h ago (actionable fire 30h old).
        _insert_fire(cur, "overnight_follower_heartbeat_alert", "funded_followers",
                     fired_at=NOW - timedelta(hours=30),
                     delivery_action="immediate", delivered=True, outcome="actionable")
        _insert_fire(cur, "overnight_follower_heartbeat_alert", "funded_followers",
                     fired_at=NOW - timedelta(hours=3),
                     delivery_action="immediate", delivered=True,
                     outcome="lifecycle_resolved")
        # Relapse: actionable AFTER the resolution -> must re-file.
        _insert_fire(cur, "copier_coverage_critical", "copier_coverage",
                     fired_at=NOW - timedelta(hours=30),
                     delivery_action="immediate", delivered=True, outcome="actionable")
        _insert_fire(cur, "copier_coverage_critical", "copier_coverage",
                     fired_at=NOW - timedelta(hours=26),
                     delivery_action="immediate", delivered=True,
                     outcome="lifecycle_resolved")
        _insert_fire(cur, "copier_coverage_critical", "copier_coverage",
                     fired_at=NOW - timedelta(hours=25),
                     delivery_action="immediate", delivered=True, outcome="actionable")
        # Unknown-literal relapse: a future producer invents a literal; it
        # must count as actionable (re-file) despite the earlier resolution.
        _insert_fire(cur, "unknown_producer_alert", "mystery_seat",
                     fired_at=NOW - timedelta(hours=30),
                     delivery_action="immediate", delivered=True,
                     outcome="lifecycle_resolved")
        _insert_fire(cur, "unknown_producer_alert", "mystery_seat",
                     fired_at=NOW - timedelta(hours=25),
                     delivery_action="immediate", delivered=True,
                     outcome="future_unknown_literal")
        # Genuine page that must always file.
        _insert_fire(cur, "engine_failure", "ralph-engine.service",
                     fired_at=NOW - timedelta(hours=30),
                     delivery_action="immediate", delivered=True, outcome="actionable")

    def _selection_bounds(self):
        newest = NOW - timedelta(hours=24)
        oldest = NOW - timedelta(days=7)
        return oldest, newest

    # ── the executed proofs ────────────────────────────────────────────

    def test_r2_selection_replays_the_corpus(self):
        self._load_replay_corpus()
        oldest, newest = self._selection_bounds()
        selected = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        by_key = {(c.alert_type, c.subject_id): c for c in selected}

        # Legacy benign corpus: zero candidates.
        for i in range(12):
            self.assertNotIn((f"reconcile_mismatch", f"{1050 + i}:GC.v.0"), by_key)
        # Silent failure (dropped, unexplained): ESCALATES — the Grok-bug
        # regression. A NULL propagated out of the scalar subquery would
        # exclude this key and hide a genuine failure.
        self.assertIn(("reconcile_mismatch", "9999:QM.v.0"), by_key)
        # Lifecycle-only key: zero actionable fires -> not selected.
        self.assertNotIn(("weekend_winner_refresh_alert", "winner_refresh"), by_key)
        # Resolved 3h ago: suppressed; its RESOLVED row must not extend age.
        self.assertNotIn(("overnight_follower_heartbeat_alert", "funded_followers"), by_key)
        # Relapse (actionable 25h ago AFTER the 26h-ago resolution): re-files.
        self.assertIn(("copier_coverage_critical", "copier_coverage"), by_key)
        # Unknown stored literal after a resolution: re-files (fail-closed).
        self.assertIn(("unknown_producer_alert", "mystery_seat"), by_key)
        # Genuine page: files.
        self.assertIn(("engine_failure", "ralph-engine.service"), by_key)
        self.assertEqual(by_key[("engine_failure", "ralph-engine.service")].fires, 1)

    def test_r2_selection_is_idempotent_across_two_runs(self):
        self._load_replay_corpus()
        oldest, newest = self._selection_bounds()
        first = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        second = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        self.assertEqual(
            sorted((c.alert_type, c.subject_id) for c in first),
            sorted((c.alert_type, c.subject_id) for c in second),
        )

    def test_r2_selection_survives_a_non_utc_session_timezone(self):
        """detected_at is a naive TIMESTAMP written with NOW(): the ::timestamp
        cast keeps the join window correct under ANY single server timezone —
        writer and reader share the server default, so the wall-clock bases
        always agree. This test writes AND reads under America/Chicago."""
        self.cur.execute("SET TIME ZONE 'America/Chicago'")
        self._load_replay_corpus()
        oldest, newest = self._selection_bounds()
        selected = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        by_key = {(c.alert_type, c.subject_id): c for c in selected}
        # The benign corpus must STILL derive benign under a non-UTC session,
        # and the silent failure must STILL escalate.
        self.assertNotIn(("reconcile_mismatch", "1050:GC.v.0"), by_key)
        self.assertIn(("reconcile_mismatch", "9999:QM.v.0"), by_key)

    def test_r2_incident_planning_collapses_a_real_burst(self):
        # A genuine correlated burst: 12 subjects paging within 5 minutes.
        cur = self.cur
        for i in range(12):
            _insert_fire(cur, "reconcile_mismatch", f"{2000 + i}:NQ.v.0",
                         fired_at=NOW - timedelta(hours=30, minutes=i % 5),
                         delivery_action="immediate", delivered=True,
                         outcome="actionable")
        oldest, newest = self._selection_bounds()
        selected = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        self.assertEqual(12, len(selected))
        candidates_by_type: dict[str, list] = {}
        for c in selected:
            candidates_by_type.setdefault(c.alert_type, []).append((c.subject_id, c.first_fired))
        incidents, absorbed = alert_incidents.correlate(candidates_by_type)
        self.assertEqual(1, len(incidents))
        self.assertEqual(12, len(incidents[0].subjects))
        self.assertEqual(12, len(absorbed))

    def test_r1_fires_sql_executes_and_classifies(self):
        """Regression for the missing `af` alias: FIRES_SQL must EXECUTE.

        The corpus here is anchored to the REAL clock (not the frozen NOW) so
        FIRES_SQL's now()-relative 7-day window can never age the rows out.
        """
        real_now = datetime.now(timezone.utc)
        with self.conn.cursor() as cur:
            _insert_rejection(cur, 3001, "GC.v.0",
                              detected_at=real_now - timedelta(minutes=1),
                              reason="db_pos=1 nt_pos=0",
                              action_taken="alert_skipped_forward_test")
            _insert_fire(cur, "reconcile_mismatch", "3001:GC.v.0",
                         fired_at=real_now - timedelta(minutes=1),
                         delivery_action="drop", delivered=False, outcome=None)
            _insert_fire(cur, "reconcile_mismatch", "3002:QM.v.0",
                         fired_at=real_now - timedelta(minutes=1),
                         delivery_action="drop", delivered=False, outcome=None)
            cur.execute(rak.FIRES_SQL, (7, 200000))
            rows = cur.fetchall()
        outcomes = {(r[1], r[6]) for r in rows}
        # A legacy benign row (paired rejection event 1s earlier) derives
        # benign_close_lag...
        self.assertIn(("3001:GC.v.0", "benign_close_lag"), outcomes)
        # ...and the unexplained silent failure derives unclassified
        # (fail-closed: it escalates in the Python gates).
        self.assertIn(("3002:QM.v.0", "unclassified"), outcomes)

    def test_ack_still_suppresses_end_to_end(self):
        self._load_replay_corpus()
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired, ack_at)
                   VALUES ('engine_failure', 'ralph-engine.service', now() - interval '2 days', now(), now())"""
            )
        oldest, newest = self._selection_bounds()
        selected = cap.fetch_candidates(self.conn, oldest=oldest, newest=newest)
        self.assertNotIn(("engine_failure", "ralph-engine.service"),
                         {(c.alert_type, c.subject_id) for c in selected})


if __name__ == "__main__":
    unittest.main()
