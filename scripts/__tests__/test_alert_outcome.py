"""Tests for scripts/alert_outcome.py (issue #1781 foundation layer).

What these prove:

  * the literal contract: the seven storable outcomes exactly match the
    migration's open-vocabulary policy (no CHECK), 'unclassified'
    is derived-only and NOT storable, and the actionable/non-actionable
    partition is exhaustive,
  * classify_legacy -- the executable spec of the SQL derivation -- for every
    branch: suppressed_db_lag -> benign, nonzero-db_pos forward-test skip ->
    benign (close-lag precedence), zero-db_pos forward-test skip -> expected
    suppression, no nearby event -> unclassified, non-drop or non-reconcile
    rows -> unclassified, nearest-match wins over action precedence, and a
    stored non-NULL outcome short-circuits derivation (COALESCE),
  * structural assertions on the SQL builders: the stored-column guard, the
    90-minute window bounds, the benign close-lag reason regex, the
    resolution subquery restricted to outcome='lifecycle_resolved', and
    correct alias substitution with zero 'af.' leakage under a non-default
    alias.

No Postgres: the SQL is asserted structurally and the derivation semantics
are pinned by the Python mirror, which the tests treat as the spec the SQL
must match.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import alert_outcome as ao  # noqa: E402


FIRED_AT = datetime(2026, 9, 2, 14, 30, 0, tzinfo=timezone.utc)


def evt(
    action_taken,
    reason,
    minutes_away,
    strategy_id=5,
    instrument="NQ",
    event_type="position_mismatch",
):
    """Build one nt_rejection_events-style row `minutes_away` from FIRED_AT."""
    return {
        "event_type": event_type,
        "strategy_id": strategy_id,
        "instrument": instrument,
        "reason": reason,
        "action_taken": action_taken,
        "detected_at": (FIRED_AT + timedelta(minutes=minutes_away)).replace(
            tzinfo=None
        ),
    }


def derive(delivery_action="drop", subject_id="5:NQ", events=(), **kwargs):
    return ao.classify_legacy(
        kwargs.pop("alert_type", "reconcile_mismatch"),
        delivery_action,
        subject_id,
        FIRED_AT,
        list(events),
        **kwargs,
    )


# ─── Literals ──────────────────────────────────────────────────────────────


class TestOutcomeLiterals(unittest.TestCase):
    def test_literal_values(self):
        self.assertEqual(ao.OUTCOME_ACTIONABLE, "actionable")
        self.assertEqual(ao.OUTCOME_LIFECYCLE_START, "lifecycle_start")
        self.assertEqual(ao.OUTCOME_LIFECYCLE_PROGRESS, "lifecycle_progress")
        self.assertEqual(ao.OUTCOME_LIFECYCLE_SUCCESS, "lifecycle_success")
        self.assertEqual(ao.OUTCOME_LIFECYCLE_RESOLVED, "lifecycle_resolved")
        self.assertEqual(ao.OUTCOME_EXPECTED_SUPPRESSED, "expected_suppressed")
        self.assertEqual(ao.OUTCOME_BENIGN_CLOSE_LAG, "benign_close_lag")
        self.assertEqual(ao.OUTCOME_UNCLASSIFIED, "unclassified")

    def test_outcome_choices_exact_set(self):
        # Must match the migration's CHECK constraint exactly (issue #1781).
        self.assertEqual(
            set(ao.OUTCOME_CHOICES),
            {
                "actionable",
                "lifecycle_start",
                "lifecycle_progress",
                "lifecycle_success",
                "lifecycle_resolved",
                "expected_suppressed",
                "benign_close_lag",
            },
        )
        self.assertEqual(len(ao.OUTCOME_CHOICES), 7)
        self.assertNotIn(ao.OUTCOME_UNCLASSIFIED, ao.OUTCOME_CHOICES)

    def test_actionable_partition(self):
        self.assertEqual(
            ao.ACTIONABLE_OUTCOMES, ("actionable", ao.OUTCOME_UNCLASSIFIED)
        )
        self.assertEqual(
            set(ao.NON_ACTIONABLE_OUTCOMES),
            set(ao.OUTCOME_CHOICES) - {ao.OUTCOME_ACTIONABLE},
        )
        self.assertEqual(len(ao.NON_ACTIONABLE_OUTCOMES), 6)
        self.assertFalse(set(ao.ACTIONABLE_OUTCOMES) & set(ao.NON_ACTIONABLE_OUTCOMES))
        self.assertEqual(
            set(ao.ACTIONABLE_OUTCOMES) | set(ao.NON_ACTIONABLE_OUTCOMES),
            set(ao.OUTCOME_CHOICES) | {ao.OUTCOME_UNCLASSIFIED},
        )


# ─── classify_legacy (executable spec of the SQL) ──────────────────────────


class TestClassifyLegacy(unittest.TestCase):
    def test_a_suppressed_db_lag_nearby_is_benign(self):
        # Event AFTER the fire (the broker fill that resolves the lag).
        verdict = derive(
            events=[evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 10)]
        )
        self.assertEqual(verdict, ao.OUTCOME_BENIGN_CLOSE_LAG)

    def test_b_forward_test_nonzero_db_pos_is_benign_close_lag(self):
        verdict = derive(
            events=[evt("alert_skipped_forward_test", "db_pos=1 nt_pos=0", -20)]
        )
        self.assertEqual(verdict, ao.OUTCOME_BENIGN_CLOSE_LAG)

    def test_c_forward_test_zero_db_pos_is_expected_suppressed(self):
        verdict = derive(
            events=[evt("alert_skipped_forward_test", "db_pos=0 nt_pos=1", -20)]
        )
        self.assertEqual(verdict, ao.OUTCOME_EXPECTED_SUPPRESSED)

    def test_d_no_nearby_benign_event_is_unclassified(self):
        # Empty table.
        self.assertEqual(derive(events=[]), ao.OUTCOME_UNCLASSIFIED)
        # Event outside the 90-minute window.
        self.assertEqual(
            derive(events=[evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 120)]),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Wrong strategy (subject says 5, event says 7).
        self.assertEqual(
            derive(
                events=[
                    evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 5, strategy_id=7)
                ]
            ),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Wrong instrument.
        self.assertEqual(
            derive(
                events=[
                    evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 5, instrument="ES")
                ]
            ),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Genuine-page row (action_taken NULL) is not a benign explainer.
        self.assertEqual(
            derive(events=[evt(None, "position diverged", 5)]),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Wrong event_type is ignored.
        self.assertEqual(
            derive(
                events=[
                    evt(
                        "alert_suppressed_db_lag",
                        "db_pos=1 nt_pos=0",
                        5,
                        event_type="other_event",
                    )
                ]
            ),
            ao.OUTCOME_UNCLASSIFIED,
        )

    def test_e_only_dropped_reconcile_rows_derive(self):
        events = [evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 5)]
        # delivered immediately -> not a drop -> no derivation.
        self.assertEqual(
            derive(delivery_action="immediate", events=events),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Different alert type -> no derivation.
        self.assertEqual(
            derive(alert_type="unit_failure", events=events),
            ao.OUTCOME_UNCLASSIFIED,
        )
        # Same row as a drop does derive.
        self.assertEqual(derive(delivery_action="drop", events=events), ao.OUTCOME_BENIGN_CLOSE_LAG)

    def test_f_nearest_match_wins_over_action_precedence(self):
        benign = evt("alert_skipped_forward_test", "db_pos=1 nt_pos=0", 5)
        suppression = evt("alert_skipped_forward_test", "db_pos=0 nt_pos=1", -60)
        # Nearest event (benign, +5m) decides despite the suppression branch
        # being checked first inside the CASE.
        self.assertEqual(
            derive(events=[suppression, benign]), ao.OUTCOME_BENIGN_CLOSE_LAG
        )
        # Mirror distances: nearest (suppression, -5m) decides.
        benign_far = evt("alert_skipped_forward_test", "db_pos=1 nt_pos=0", 60)
        suppression_near = evt("alert_skipped_forward_test", "db_pos=0 nt_pos=1", -5)
        self.assertEqual(
            derive(events=[benign_far, suppression_near]),
            ao.OUTCOME_EXPECTED_SUPPRESSED,
        )

    def test_g_malformed_subject_is_unclassified(self):
        events = [evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 5)]
        # No leading digits before the colon (::int cast would fail in SQL).
        self.assertEqual(
            derive(subject_id="NQ:5", events=events), ao.OUTCOME_UNCLASSIFIED
        )
        # No colon at all.
        self.assertEqual(derive(subject_id="5", events=events), ao.OUTCOME_UNCLASSIFIED)
        # Empty subject.
        self.assertEqual(derive(subject_id="", events=events), ao.OUTCOME_UNCLASSIFIED)

    def test_h_stored_outcome_short_circuits_derivation(self):
        events = [evt("alert_suppressed_db_lag", "db_pos=1 nt_pos=0", 5)]
        # A stored non-NULL outcome wins over whatever the events would say
        # (the COALESCE in outcome_sql) -- even an actionable-looking one.
        self.assertEqual(
            derive(events=events, stored_outcome="lifecycle_resolved"),
            "lifecycle_resolved",
        )
        self.assertEqual(derive(events=events, stored_outcome="actionable"), "actionable")
        # NULL stored outcome falls through to derivation.
        self.assertEqual(derive(events=events, stored_outcome=None), ao.OUTCOME_BENIGN_CLOSE_LAG)


# ─── SQL structure ──────────────────────────────────────────────────────────


class TestOutcomeSql(unittest.TestCase):
    def setUp(self):
        self.sql = ao.outcome_sql()

    def test_stored_column_guard(self):
        # CASE first branch is the stored column: non-NULL short-circuits.
        self.assertIn("CASE\n  WHEN af.outcome IS NOT NULL THEN af.outcome", self.sql)
        # The derivation's COALESCE-to-'unclassified' sits INSIDE the THEN —
        # a scalar subquery with zero rows returns NULL, and an outer
        # COALESCE would propagate it and silently drop a genuine silent
        # failure from every actionable FILTER (Grok cross-vendor review,
        # blocking finding 1).
        self.assertIn("THEN COALESCE((\n    SELECT CASE", self.sql)
        self.assertIn("), 'unclassified')", self.sql)
        self.assertLess(self.sql.index("WHEN af.outcome IS NOT NULL"), self.sql.index("COALESCE(("))

    def test_row_guards(self):
        self.assertIn("af.alert_type = 'reconcile_mismatch'", self.sql)
        self.assertIn("af.delivery_action = 'drop'", self.sql)
        self.assertIn("af.subject_id ~ '^[0-9]+:'", self.sql)

    def test_window_bounds(self):
        self.assertEqual(self.sql.count("interval '90 minutes'"), 2)
        # ::timestamp converts through the session TimeZone — the same GUC
        # NOW() used for the naive detected_at — so writer/reader wall-clock
        # bases always agree regardless of the server timezone.
        self.assertIn("BETWEEN af.fired_at::timestamp - interval '90 minutes'", self.sql)
        self.assertIn("AND af.fired_at::timestamp + interval '90 minutes'", self.sql)

    def test_nearest_match_tie_break(self):
        # Deterministic ordering: distance first, then insertion id.
        self.assertIn("ASC,\n             e.id ASC", self.sql)

    def test_reason_regex(self):
        # Benign close lag BEFORE the generic forward-test branch.
        self.assertIn("e.reason ~ 'db_pos=-?[1-9][0-9]* nt_pos=0$'", self.sql)
        self.assertLess(
            self.sql.index("db_pos=-?[1-9][0-9]* nt_pos=0$"),
            self.sql.index("THEN 'expected_suppressed'"),
        )

    def test_no_trailing_semicolon(self):
        self.assertFalse(self.sql.rstrip().endswith(";"))

    def test_non_default_alias(self):
        sql = ao.outcome_sql("fires")
        self.assertIn("WHEN fires.outcome IS NOT NULL THEN fires.outcome", sql)
        self.assertIn("fires.alert_type = 'reconcile_mismatch'", sql)
        self.assertIn("fires.delivery_action = 'drop'", sql)
        self.assertIn("fires.subject_id ~ '^[0-9]+:'", sql)
        self.assertIn("split_part(fires.subject_id, ':', 1)", sql)
        self.assertIn("fires.fired_at::timestamp", sql)
        self.assertNotIn("af.", sql)


class TestActionableFilterSql(unittest.TestCase):
    def test_default_alias(self):
        sql = ao.actionable_filter_sql()
        # Stored branch: escalate unless a KNOWN non-actionable literal.
        self.assertTrue(sql.startswith("CASE WHEN af.outcome IS NOT NULL"))
        for literal in ao.NON_ACTIONABLE_OUTCOMES:
            self.assertIn(f"'{literal}'", sql)
        # NULL branch: derivation decides; only 'unclassified' escalates.
        self.assertIn(f"{ao.outcome_sql('af')} IN ('actionable', 'unclassified')", sql)

    def test_non_default_alias(self):
        sql = ao.actionable_filter_sql("fires")
        self.assertTrue(sql.startswith("CASE WHEN fires.outcome IS NOT NULL"))
        self.assertIn("fires.outcome NOT IN (", sql)
        self.assertIn(ao.outcome_sql("fires"), sql)
        self.assertNotIn("af.", sql)
        self.assertFalse(sql.rstrip().endswith(";"))

    def test_unknown_stored_literal_escalates(self):
        """Only the six KNOWN literals are exempt; anything else a producer
        invents must keep escalating (fail-closed, #1837's rule kept)."""
        sql = ao.actionable_filter_sql()
        self.assertNotIn("'mystery-literal'", sql)
        self.assertNotIn("'actionable' NOT IN", sql.replace("'actionable', 'unclassified'", ""))


class TestResolutionSuppressionSql(unittest.TestCase):
    def test_resolution_rows_restricted_to_stored_literal(self):
        sql = ao.resolution_suppression_sql()
        self.assertIn("EXISTS", sql)
        # The resolution check reads the STORED column directly: resolution
        # rows are always written by the new code with an explicit outcome,
        # so the legacy-derivation branch is intentionally not applied to it.
        self.assertIn("res.outcome = 'lifecycle_resolved'", sql)
        self.assertNotIn("res.outcome IS NOT NULL", sql)
        # The actionable-max subquery uses the SAME actionable predicate as
        # the aggregates (Grok cross-vendor review, major finding 3): an
        # unknown stored literal counts as last-actionable, so a relapse can
        # never be suppressed by a resolution that predates it.
        self.assertIn(
            ao.actionable_filter_sql("act"),
            sql,
        )

    def test_inner_max_uses_actionable_filter(self):
        sql = ao.resolution_suppression_sql()
        self.assertIn("SELECT max(act.fired_at) FROM alert_fires act", sql)
        self.assertIn("IN ('actionable', 'unclassified')", sql)

    def test_no_trailing_semicolon(self):
        self.assertFalse(ao.resolution_suppression_sql().rstrip().endswith(";"))

    def test_non_default_alias(self):
        sql = ao.resolution_suppression_sql("fires")
        self.assertIn("fires.alert_type", sql)
        self.assertIn("fires.subject_id", sql)
        self.assertIn("res.alert_type = fires.alert_type", sql)
        self.assertIn("res.subject_id = fires.subject_id", sql)
        self.assertNotIn("af.", sql)


if __name__ == "__main__":
    unittest.main()
