"""Unit tests for the R1 repeat-alert killer (#1311).

The load-bearing property is IDEMPOTENCY: a second run against a tracker that
already carries the marker must file ZERO issues. That is proven here with a
stateful fake `gh` that stores the bodies the routine actually writes (via
--body-file) and serves them back to the next run's lookup — not by asserting
that the code "looks right".

Hostile alert keys get the same treatment (`MarkerSanitizationTests`): a
subject_id carrying the comment terminator `-->` or the field separator `:`
must still round-trip, because a marker that cannot be read back is a duplicate
issue filed on EVERY run.

Issue #1781 adds two layers, both tested end to end: only actionable or
unclassified outcome rows count toward every gate (the `fire()` helper's
`outcome=` kwarg mirrors the 7th FIRES_SQL column; legacy-NULL rows are
precomputed through `alert_outcome.classify_legacy`, the executable spec of
the read-time derivation), and correlated candidate bursts aggregate into ONE
[alert-incident] issue with the full affected-subject list while absorbed
keys file and comment nothing.
"""

import contextlib
import io
import json
import re
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import alert_outcome as ao  # noqa: E402
import repeat_alert_killer as rak  # noqa: E402


NOW = datetime(2026, 7, 28, 9, 0, tzinfo=timezone.utc)


def fire(alert_type, subject_id, severity, days_ago, *, delivered=True, source="probe.py", hours=0, minutes=0, seconds=0, outcome=None):
    """One alert_fires row in the tuple shape psycopg2 returns.

    V5.4 (#1802/#1781) appends the outcome column; None models the NULL
    (legacy → read-time-derived → actionable-or-classified) rows that dominate
    the ledger today.
    """
    fired_at = NOW - timedelta(days=days_ago, hours=hours, minutes=minutes, seconds=seconds)
    return (alert_type, subject_id, severity, fired_at, delivered, source, outcome)


def candidate(alert_type="engine-stopped", subject_id="global", severity="CRITICAL", fires=5, delivered=2):
    """A hand-built candidate, bypassing grouping, for process()-level tests."""
    return rak.RepeatCandidate(
        alert_type=alert_type,
        subject_id=subject_id,
        severity=severity,
        fires=fires,
        first_seen=NOW - timedelta(days=6),
        last_seen=NOW - timedelta(hours=2),
        delivered_fires=delivered,
        histogram=((( NOW - timedelta(days=1)).date(), fires),),
        sources=(("probe.py", fires),),
    )


class FakeConn:
    """Minimal psycopg2 stand-in: records the SELECT params, returns rows."""

    def __init__(self, rows, acked=None, ack_table=True):
        self.rows = rows
        self.acked = set(acked or ())
        self.ack_table = ack_table
        self.params = None
        self.readonly = False
        self.closed = False
        self._result = []
        self._one = None

    def set_session(self, **kwargs):
        self.readonly = bool(kwargs.get("readonly"))

    def cursor(self):
        outer = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, sql, params=None):
                text = str(sql)
                if params is not None and "FROM alert_fires" in text:
                    outer.params = params
                if "to_regclass" in text:
                    outer._one = ("alert_dedup",) if outer.ack_table else (None,)
                    outer._result = []
                    return
                if "FROM alert_dedup" in text and "FROM alert_fires" not in text:
                    outer._one = None
                    outer._result = list(outer.acked)
                    return
                outer._one = None
                outer._result = list(outer.rows)

            def fetchall(self):
                return list(outer._result)

            def fetchone(self):
                return outer._one

        return Cursor()

    def close(self):
        self.closed = True


class FakeGh:
    """In-memory GitHub tracker driving the real `_run_gh` call signature."""

    def __init__(self, *, fail_on=(), search_blind=False):
        self.issues = {}          # number -> {"body", "title", "labels", "comments": [...], "state"}
        self.calls = []           # every argv the routine issued
        self.next_number = 100
        self.fail_on = set(fail_on)  # subcommands that should return non-zero
        # search_blind simulates GitHub's search index lagging behind reality —
        # the state a second live run actually meets moments after the first.
        self.search_blind = search_blind

    def __call__(self, args, timeout=None):
        args = list(args)
        self.calls.append(args)
        head = self._head(args)
        if head in self.fail_on:
            return 1, "", f"simulated failure for {head}"
        if args[:1] == ["--version"]:
            return 0, "gh version 2.0.0", ""
        if head == "issue list":
            return self._list(args)
        if head == "issue view":
            return self._view(args)
        if head == "issue create":
            return self._create(args)
        if head == "issue comment":
            return self._comment(args)
        if head == "issue reopen":
            return self._reopen(args)
        return 1, "", f"unsupported: {args}"

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _flag(args, name):
        return args[args.index(name) + 1] if name in args else None

    @staticmethod
    def _head(args):
        if args[:3] == ["api", "--method", "POST"] and args[3].endswith("/issues"):
            return "issue create"
        return " ".join(args[:2])

    def _list(self, args):
        search = self._flag(args, "--search")
        state = (self._flag(args, "--state") or "open").lower()
        if search is None:
            # Plain listing: the issues API, immediately consistent. This is the
            # only path the routine is allowed to take.
            label = self._flag(args, "--label")
            hits = []
            for number, issue in sorted(self.issues.items()):
                issue_state = issue.get("state") or "open"
                if issue_state != state and state != "all":
                    continue
                if label is not None and label not in issue["labels"]:
                    continue
                row = {
                    "number": number,
                    "body": issue["body"],
                    "state": issue_state.upper(),
                    "closedAt": issue.get("closedAt"),
                }
                hits.append(row)
            return 0, json.dumps(hits), ""
        if self.search_blind:
            return 0, "[]", ""
        token = search.split('"')[1] if '"' in search else search
        hits = [
            {"number": number, "body": issue["body"]}
            for number, issue in sorted(self.issues.items())
            if issue["state"] == "open" and token in issue["body"]
        ]
        return 0, json.dumps(hits), ""

    def _view(self, args):
        number = int(args[2])
        issue = self.issues.get(number)
        if issue is None:
            return 1, "", "not found"
        payload = {"body": issue["body"], "comments": [{"body": c} for c in issue["comments"]]}
        return 0, json.dumps(payload), ""

    def _create(self, args):
        payload = json.loads(Path(self._flag(args, "--input")).read_text())
        number = self.next_number
        self.next_number += 1
        self.issues[number] = {
            "title": payload["title"],
            "body": payload["body"],
            "labels": payload["labels"],
            "comments": [],
            "state": "open",
        }
        return 0, json.dumps({"number": number}), ""

    def _comment(self, args):
        number = int(args[2])
        if number not in self.issues:
            return 1, "", "not found"
        self.issues[number]["comments"].append(Path(self._flag(args, "--body-file")).read_text())
        return 0, "", ""

    def _reopen(self, args):
        number = int(args[2])
        if number not in self.issues:
            return 1, "", "not found"
        self.issues[number]["state"] = "open"
        self.issues[number]["closedAt"] = None
        return 0, json.dumps({"number": number, "state": "OPEN"}), ""

    def count(self, head):
        return sum(1 for call in self.calls if self._head(call) == head)


class GroupingTests(unittest.TestCase):
    # These pre-#1447 tests isolate legacy grouping semantics, not production gates.
    ISOLATED_GATES = dict(min_distinct_days=0, max_fires_per_minute=0, severities=None)

    def test_groups_by_type_subject_severity_and_applies_threshold(self):
        rows = [
            *[fire("engine-stopped", "global", "CRITICAL", d) for d in range(5)],
            *[fire("stale-bar", "ES", "WARNING", d) for d in range(4)],
            *[fire("quiet", "x", "INFO", d) for d in range(3)],  # exactly 3 -> below "> 3"
        ]
        found = rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)
        self.assertEqual(
            [("engine-stopped", "global", 5), ("stale-bar", "ES", 4)],
            [(c.alert_type, c.subject_id, c.fires) for c in found],
        )

    def test_same_subject_different_severity_are_separate_groups(self):
        rows = [
            *[fire("flap", "seat-1", "CRITICAL", d) for d in range(4)],
            *[fire("flap", "seat-1", "WARNING", d, hours=1) for d in range(5)],
        ]
        found = rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)
        self.assertEqual([("WARNING", 5), ("CRITICAL", 4)], [(c.severity, c.fires) for c in found])

    def test_rollups_counts_histogram_and_sources(self):
        rows = [
            fire("noisy", "seat-9", "WARNING", 2, delivered=True, source="a.sh"),
            fire("noisy", "seat-9", "WARNING", 2, delivered=False, source="a.sh", hours=1),
            fire("noisy", "seat-9", "WARNING", 1, delivered=False, source="b.py"),
            fire("noisy", "seat-9", "WARNING", 0, delivered=False, source="a.sh"),
        ]
        found = rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)
        self.assertEqual(1, len(found))
        item = found[0]
        self.assertEqual(4, item.fires)
        self.assertEqual(1, item.delivered_fires)
        self.assertEqual(3, item.suppressed_fires)
        self.assertEqual((NOW - timedelta(days=2, hours=1)), item.first_seen)
        self.assertEqual(NOW, item.last_seen)
        self.assertEqual(
            [((NOW - timedelta(days=2)).date(), 2), ((NOW - timedelta(days=1)).date(), 1), (NOW.date(), 1)],
            list(item.histogram),
        )
        self.assertEqual((("a.sh", 3), ("b.py", 1)), item.sources)

    def test_orders_by_fire_count_descending(self):
        rows = [
            *[fire("small", "s", "INFO", d) for d in range(4)],
            *[fire("big", "b", "INFO", d) for d in range(9)],
            *[fire("mid", "m", "INFO", d) for d in range(6)],
        ]
        self.assertEqual(["big", "mid", "small"], [c.alert_type for c in rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)])

    def test_excludes_alert_types_case_insensitively(self):
        rows = [
            *[fire("repeat-alert-killer", "filed", "INFO", d) for d in range(6)],
            *[fire("real", "x", "INFO", d) for d in range(6)],
        ]
        found = rak.group_fires(rows, threshold=3, exclude_alert_types=["Repeat-Alert-Killer"], **self.ISOLATED_GATES)
        self.assertEqual(["real"], [c.alert_type for c in found])

    def test_naive_timestamps_and_text_booleans_are_coerced(self):
        naive = NOW.replace(tzinfo=None)
        rows = [("t", "s", "warning", naive - timedelta(days=i), "t" if i else "f", "src", None) for i in range(5)]
        item = rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)[0]
        self.assertEqual("WARNING", item.severity)
        self.assertEqual(5, item.fires)
        self.assertEqual(4, item.delivered_fires)
        self.assertEqual(timezone.utc, item.last_seen.tzinfo)

    def test_threshold_is_a_parameter_not_a_constant(self):
        rows = [fire("t", "s", "INFO", d) for d in range(5)]
        self.assertEqual(1, len(rak.group_fires(rows, threshold=4, **self.ISOLATED_GATES)))
        self.assertEqual(0, len(rak.group_fires(rows, threshold=5, **self.ISOLATED_GATES)))

    def test_non_actionable_outcomes_never_reach_the_gates(self):
        """V5.4 (#1802/#1781): forward-test suppression and benign close lag
        are forensic rows, not chronic pages — a 5-day flood of them files
        nothing."""
        rows = [
            *[fire("reconcile_mismatch", "1054:GC.v.0", "CRITICAL", d,
                   delivered=False, outcome="expected_suppressed") for d in range(5)],
            *[fire("reconcile_mismatch", "1084:SI.v.0", "CRITICAL", d,
                   delivered=False, outcome="benign_close_lag") for d in range(5)],
        ]
        self.assertEqual(0, len(rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)))

    def test_unknown_or_null_outcome_stays_actionable(self):
        """Fail-open (#1781 forbids blanket-ignoring drops): NULL — the legacy
        shape — and an unknown literal must both still escalate."""
        rows = [
            *[fire("t", "s-null", "CRITICAL", d, delivered=False) for d in range(5)],
            *[fire("t", "s-mystery", "CRITICAL", d, delivered=False, outcome="mystery") for d in range(5)],
        ]
        self.assertEqual(2, len(rak.group_fires(rows, threshold=3, **self.ISOLATED_GATES)))

    def test_fires_sql_filters_non_actionable_outcomes_fail_open(self):
        """The production SELECT itself must drop the classified-expected rows
        and COALESCE NULL to actionable."""
        self.assertIn(
            "COALESCE(outcome, 'actionable') NOT IN "
            "('expected_suppressed', 'benign_close_lag')",
            rak.FIRES_SQL,
        )

    def test_fires_sql_aliases_the_table_for_the_derivation(self):
        """Regression (Grok cross-vendor review, blocking finding 2):
        outcome_sql('af') references af.* — FROM must carry the alias or the
        nightly query dies on `missing FROM-clause entry for table "af"`."""
        self.assertIn("FROM alert_fires af", rak.FIRES_SQL)
        self.assertIn(rak.outcome_sql("af"), rak.FIRES_SQL)


class SpreadAndSeverityGateTests(unittest.TestCase):
    def test_hand_built_candidate_defaults_effective_count_to_raw(self):
        item = candidate(fires=11)
        self.assertEqual((11, 0), (item.effective_fires, item.burst_suppressed_fires))

    def test_burst_only_group_is_dropped_by_spread_gate(self):
        rows = [fire("burst", "x", "CRITICAL", 0, seconds=i) for i in range(20)]
        self.assertEqual([], rak.group_fires(rows))

    def test_burst_collapse_arithmetic_and_disable_switches(self):
        rows = (
            [fire("burst", "x", "CRITICAL", 2, seconds=-i) for i in range(18)]
            + [fire("burst", "x", "CRITICAL", 1, seconds=-i) for i in range(2)]
            + [fire("burst", "x", "CRITICAL", 0, seconds=-i) for i in range(2)]
        )
        item = rak.group_fires(rows)[0]
        self.assertEqual((6, 22, 16, 3), (item.effective_fires, item.fires, item.burst_suppressed_fires, item.distinct_days))
        self.assertEqual(22, rak.group_fires(rows, max_fires_per_minute=0)[0].effective_fires)
        single_day = [fire("single", "x", "CRITICAL", 0, seconds=i) for i in range(5)]
        self.assertEqual(1, len(rak.group_fires(single_day, min_distinct_days=0, max_fires_per_minute=0)))

    def test_live_daily_digest_shape_is_severity_dropped_and_collapses_to_22(self):
        shape = [(7, 10, 2), (7, 225, 18), (6, 10, 2), (5, 10, 2), (5, 874, 9),
                 (5, 875, 9), (2, 10, 3), (1, 10, 3), (0, 10, 3), (0, 1292, 18), (-1, 10, 3)]
        rows = [fire("daily_digest", "global", "DIGEST", days, minutes=minute, seconds=-i)
                for days, minute, count in shape for i in range(count)]
        self.assertEqual([], rak.group_fires(rows))
        item = rak.group_fires(rows, severities=None)[0]
        self.assertEqual((72, 22, 7), (item.fires, item.effective_fires, item.distinct_days))

    def test_spread_critical_and_warning_survive_but_info_does_not(self):
        critical = [fire("overnight_follower_heartbeat_alert", "global", "CRITICAL", d, minutes=i)
                    for d in range(9) for i in range(9)] + [fire("overnight_follower_heartbeat_alert", "global", "CRITICAL", 0, minutes=20+i) for i in range(4)]
        warning = [fire("warn", "x", "WARNING", d) for d in range(4)]
        info = [fire("archetype_verify_completed", "x", "INFO", d, minutes=i) for d in range(7) for i in range(2)]
        found = rak.group_fires(critical + warning + info)
        self.assertEqual(["overnight_follower_heartbeat_alert", "warn"], [c.alert_type for c in found])
        self.assertEqual(85, found[0].effective_fires)
        self.assertEqual(1, len(rak.group_fires(info, severities=(*rak.DEFAULT_ESCALATE_SEVERITIES, "INFO"))))

    def test_ranking_uses_effective_count(self):
        bursty = [fire("bursty", "x", "CRITICAL", d, seconds=-i) for d in range(3) for i in range(20)]
        spread = [fire("spread", "x", "CRITICAL", d, minutes=i) for d in range(3) for i in range(8)]
        self.assertEqual(["spread", "bursty"], [c.alert_type for c in rak.group_fires(bursty + spread)])

    def test_severity_matching_is_case_insensitive(self):
        rows = [fire("info", "x", "info", d) for d in range(4)]
        self.assertEqual(1, len(rak.group_fires(rows, severities=["INFO"])))

    def test_threshold_is_applied_after_burst_collapse(self):
        rows = [fire("burst", "x", "CRITICAL", d, seconds=-i) for d in range(3) for i in range(10)]
        self.assertEqual([], rak.group_fires(rows, threshold=6))
        self.assertEqual(1, len(rak.group_fires(rows, threshold=6, max_fires_per_minute=0)))

    def test_grouping_stats_audit_each_gate(self):
        rows = (
            [fire("info", "x", "INFO", d) for d in range(5)]
            + [fire("low", "x", "CRITICAL", d) for d in range(3)]
            + [fire("one-day", "x", "CRITICAL", 0, minutes=i) for i in range(4)]
            + [fire("kept", "x", "CRITICAL", d, seconds=-i) for d in range(3) for i in range(5)]
        )
        found, stats = rak.group_fires_detailed(rows)
        self.assertEqual(["kept"], [c.alert_type for c in found])
        self.assertEqual((4, 1, 1, 1, 9), (stats.groups, stats.severity_dropped, stats.threshold_dropped, stats.spread_dropped, stats.burst_suppressed_fires))

    def test_title_body_and_marker_use_effective_count(self):
        item = replace(candidate(fires=22), effective_fires=6)
        title = rak.build_issue_title(item, 7)
        body = rak.build_issue_body(item, window_days=7, threshold=3, now=NOW)
        self.assertIn("fired 6x", title)
        self.assertIn("| Raw fires (uncollapsed) | 22 |", body)
        self.assertIn("| Suppressed by burst collapse | 16 (max 2/minute) |", body)
        self.assertIn("| Distinct days with >= 1 fire | 1 (floor: >= 3) |", body)
        self.assertIn(rak.count_marker(6), body)


class MarkerTests(unittest.TestCase):
    def test_marker_is_the_exact_documented_format(self):
        self.assertEqual(
            "<!-- routine:repeat-alert:engine-stopped:global -->",
            rak.marker("engine-stopped", "global"),
        )

    def test_marker_ignores_severity_so_one_alert_gets_one_issue(self):
        self.assertEqual(rak.marker("flap", "seat-1"), rak.marker("flap", "seat-1"))

    def test_ordinary_names_are_left_readable(self):
        self.assertEqual("engine-stopped", rak.encode_marker_field("engine-stopped"))
        self.assertEqual("BX-1", rak.encode_marker_field("BX-1"))
        self.assertEqual("copy_trade.pnl", rak.encode_marker_field("copy_trade.pnl"))

    def test_body_carries_marker_count_marker_and_required_sections(self):
        item = candidate(fires=11, delivered=4)
        body = rak.build_issue_body(item, window_days=7, threshold=3, now=NOW)
        self.assertIn(rak.marker("engine-stopped", "global"), body)
        self.assertIn("<!-- routine:repeat-alert-count:11 -->", body)
        self.assertIn("#1309", body)
        self.assertIn("engine-stopped", body)
        self.assertIn("CRITICAL", body)
        self.assertIn("probe.py", body)
        self.assertIn("**11**", body)
        self.assertIn("| Delivered | 4 |", body)
        self.assertIn("| 7 |", body)  # not-delivered split = 11 - 4
        self.assertIn("Fires per day (UTC)", body)
        # every day of the window appears in the histogram, zero days included
        for offset in range(7):
            self.assertIn((NOW.date() - timedelta(days=offset)).isoformat(), body)

    def test_labels_are_p1_for_critical_and_p2_otherwise(self):
        self.assertEqual(["reliability", "P1"], rak.issue_labels(candidate(severity="CRITICAL")))
        self.assertEqual(["reliability", "P2"], rak.issue_labels(candidate(severity="WARNING")))
        self.assertEqual(["reliability", "P2"], rak.issue_labels(candidate(severity="INFO")))

    def test_recorded_count_is_the_highest_marker_across_body_and_comments(self):
        texts = ["body <!-- routine:repeat-alert-count:5 -->", "comment <!-- routine:repeat-alert-count:9 -->"]
        self.assertEqual(9, rak.parse_recorded_count(texts))
        self.assertIsNone(rak.parse_recorded_count(["no marker here"]))


class MarkerSanitizationTests(unittest.TestCase):
    """Regressions for the marker-corruption defects.

    Before the fix:

      * ``subject_id='seat--> x'`` rendered
        ``<!-- routine:repeat-alert:engine-stopped:seat--> x -->``. The index
        regex stopped at the INJECTED terminator and stored
        ``...:seat-->`` while the lookup asked for the full string. Guaranteed
        miss -> a duplicate issue filed on every single run.
      * ``('copy_trade:divergence','seat-341')`` and
        ``('copy_trade','divergence:seat-341')`` rendered byte-identical
        markers, so the second alert was permanently reported as tracked by the
        first one's issue.
    """

    TERMINATOR_KEY = ("engine-stopped", "seat--> x")
    ALIAS_A = ("copy_trade:divergence", "seat-341")
    ALIAS_B = ("copy_trade", "divergence:seat-341")

    def test_injected_terminator_never_reaches_the_marker(self):
        rendered = rak.marker(*self.TERMINATOR_KEY)
        # The ONLY "-->" in the marker is the real terminator at the very end.
        self.assertEqual(1, rendered.count("-->"))
        self.assertTrue(rendered.endswith(" -->"))
        self.assertIn("%3E", rendered)

    def test_marker_with_an_injected_terminator_round_trips_through_the_regex(self):
        rendered = rak.marker(*self.TERMINATOR_KEY)
        found = rak.MARKER_RE.findall(rendered)
        self.assertEqual(1, len(found), "the marker must parse as exactly one match")
        # What the index would store is byte-identical to what a lookup asks for.
        self.assertEqual(rendered, rak._render_marker(*found[0]))
        # And the encoding is lossless, so the marker still identifies the key.
        self.assertEqual(list(self.TERMINATOR_KEY), [unquote(part) for part in found[0]])

    def test_colon_in_a_field_cannot_alias_two_distinct_keys(self):
        self.assertNotEqual(
            rak.marker(*self.ALIAS_A),
            rak.marker(*self.ALIAS_B),
            "distinct alert keys must never share one marker",
        )
        for key in (self.ALIAS_A, self.ALIAS_B):
            rendered = rak.marker(*key)
            fields = rak.MARKER_RE.findall(rendered)[0]
            self.assertEqual(list(key), [unquote(part) for part in fields])

    def test_encoding_is_injective_against_pre_encoded_input(self):
        # 'a:b' and the literal string 'a%3Ab' must not collapse onto one marker.
        self.assertNotEqual(rak.marker("a:b", "s"), rak.marker("a%3Ab", "s"))

    def test_index_round_trips_a_marker_built_from_a_hostile_key(self):
        gh = FakeGh()
        item = candidate(alert_type=self.TERMINATOR_KEY[0], subject_id=self.TERMINATOR_KEY[1])
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process([item], limit=5, now=NOW)
            index = rak.load_marker_index("jdrolls/ralph-trades-v3")
        self.assertEqual(1, summary["filed"])
        self.assertIn(
            rak.marker(*self.TERMINATOR_KEY),
            index,
            "the marker read back out of the filed body must equal the lookup key",
        )

    def test_hostile_keys_file_once_and_never_again(self):
        gh = FakeGh()
        items = [
            candidate(alert_type=t, subject_id=s)
            for t, s in (self.TERMINATOR_KEY, self.ALIAS_A, self.ALIAS_B)
        ]
        with mock.patch.object(rak, "_run_gh", gh):
            first, _ = rak.process(items, limit=9, now=NOW)
            second, _ = rak.process(items, limit=9, now=NOW)

        self.assertEqual(3, first["filed"], "the aliasing pair must file two SEPARATE issues")
        self.assertEqual(0, first["collisions"])
        self.assertEqual(0, second["filed"], "second pass must file zero")
        self.assertEqual(3, second["existing"])
        self.assertEqual(0, second["errors"])
        self.assertEqual(3, len(gh.issues))
        self.assertEqual(3, gh.count("issue create"))


class IdempotencyTests(unittest.TestCase):
    def test_second_run_files_zero_duplicates(self):
        gh = FakeGh()
        items = [candidate(alert_type="a", subject_id="1"), candidate(alert_type="b", subject_id="2")]
        with mock.patch.object(rak, "_run_gh", gh):
            first, _ = rak.process(items, limit=5, now=NOW)
            self.assertEqual(2, first["filed"])
            self.assertEqual(2, len(gh.issues))

            second, lines = rak.process(items, limit=5, now=NOW)

        self.assertEqual(0, second["filed"], "second run must file zero duplicates")
        self.assertEqual(2, second["existing"])
        self.assertEqual(0, second["errors"])
        self.assertEqual(2, len(gh.issues), "tracker must still hold exactly the two originals")
        self.assertEqual(2, gh.count("issue create"), "no create call in the second run")
        self.assertTrue(any("SUMMARY:" in line for line in lines))

    def test_marker_lookup_never_uses_github_search(self):
        # GitHub's search index does not reliably match text inside HTML
        # comments, and lags reality by minutes besides — which is exactly the
        # window two back-to-back runs live in. `search_blind` makes any search
        # return nothing; idempotency must survive it because no search happens.
        gh = FakeGh(search_blind=True)
        item = candidate(alert_type="a", subject_id="1")
        with mock.patch.object(rak, "_run_gh", gh):
            first, _ = rak.process([item], limit=5, now=NOW)
            second, _ = rak.process([item], limit=5, now=NOW)
        self.assertEqual(1, first["filed"])
        self.assertEqual(0, second["filed"])
        self.assertEqual(1, second["existing"])
        self.assertEqual(1, len(gh.issues))
        self.assertFalse(
            any("--search" in call for call in gh.calls),
            "marker lookup must read issue bodies, never the search index",
        )

    def test_marker_index_reads_open_and_closed_issues_once_per_run(self):
        gh = FakeGh()
        items = [candidate(alert_type=f"t{i}", subject_id=str(i)) for i in range(3)]
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process(items, limit=5, now=NOW)
            index_calls = [c for c in gh.calls if c[:2] == ["issue", "list"]]
        self.assertEqual(2, len(index_calls), "one open listing and one closed listing per run")
        states = {c[c.index("--state") + 1] for c in index_calls}
        self.assertEqual({"open", "closed"}, states)
        for call in index_calls:
            self.assertNotIn("--label", call, "a de-labelled issue must still be seen")
            self.assertIn("--json", call)
            fields = call[call.index("--json") + 1]
            self.assertIn("number", fields)
            self.assertIn("body", fields)
            self.assertIn("state", fields)
            self.assertIn("closedAt", fields)
            self.assertFalse(
                any("--search" in arg for arg in call),
                "marker lookup must read issue bodies, never the search index",
            )

    def test_critical_issue_is_reused_when_one_off_alert_becomes_chronic(self):
        gh = FakeGh()
        item = candidate(alert_type="unit:failure", subject_id="seat/1")
        critical_marker = rak.marker(item.alert_type, item.subject_id).replace(
            "routine:repeat-alert:", "routine:critical-alert:",
        )
        gh.issues[7] = {
            "title": "Existing critical alert", "body": critical_marker,
            "labels": [], "comments": [], "state": "open",
        }
        with mock.patch.object(rak, "_run_gh", gh):
            for _ in range(2):
                summary, _ = rak.process([item], now=NOW)
                self.assertEqual(1, summary["existing"])
                self.assertEqual(0, summary["filed"])
                self.assertEqual(0, summary["errors"])
        self.assertEqual(0, gh.count("issue create"))

    def test_repeat_marker_wins_over_critical_marker_in_either_api_order(self):
        item = candidate()
        for critical_number, repeat_number in [(7, 9), (9, 7)]:
            gh = FakeGh()
            for number, body in [
                (critical_number, rak.marker(item.alert_type, item.subject_id).replace(
                    "routine:repeat-alert:", "routine:critical-alert:",
                )),
                (repeat_number, rak.marker(item.alert_type, item.subject_id)),
            ]:
                gh.issues[number] = {
                    "title": "Tracked", "body": body, "labels": [],
                    "comments": [], "state": "open",
                }
            with mock.patch.object(rak, "_run_gh", gh):
                index = rak.load_marker_index("jdrolls/ralph-trades-v3")
            self.assertEqual(
                repeat_number,
                index[rak.marker(item.alert_type, item.subject_id)].number,
            )

    def test_critical_note_marker_does_not_hide_an_untracked_alert(self):
        gh = FakeGh()
        item = candidate()
        gh.issues[7] = {
            "title": "Unrelated note", "body": rak.marker(item.alert_type, item.subject_id).replace(
                "routine:repeat-alert:", "routine:critical-alert-note:",
            ), "labels": [], "comments": [], "state": "open",
        }
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process([item], now=NOW)
        self.assertEqual(1, summary["filed"])

    def test_untrustworthy_index_is_fail_closed_not_a_duplicate(self):
        gh = FakeGh()
        item = candidate(alert_type="a", subject_id="1")
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process([item], limit=5, now=NOW)
            with mock.patch.object(rak, "load_marker_index", return_value=None):
                second, lines = rak.process([item], limit=5, now=NOW)
        self.assertEqual(0, second["filed"], "an unprovable lookup must never file")
        self.assertEqual(1, second["errors"])
        self.assertEqual(1, len(gh.issues))
        self.assertTrue(any("fail-closed" in line for line in lines))

    def test_saturated_scan_window_yields_no_index(self):
        gh = FakeGh()
        for number in range(3):
            gh.issues[number] = {
                "title": "t", "body": "b", "labels": [], "comments": [], "state": "open",
            }
        with mock.patch.object(rak, "_run_gh", gh):
            self.assertIsNone(
                rak.load_marker_index("jdrolls/ralph-trades-v3", limit=3),
                "a saturated window cannot prove absence, so it must not be trusted",
            )

    def test_existence_is_proven_by_exact_marker_not_a_near_miss(self):
        gh = FakeGh()
        # A near-miss issue whose body mentions a DIFFERENT subject: a fuzzy
        # search hit must not be accepted as this candidate's issue.
        gh.issues[7] = {
            "title": "unrelated",
            "body": "see " + rak.marker("a", "999"),
            "labels": [],
            "comments": [],
            "state": "open",
        }
        gh._list = lambda args: (0, json.dumps([{"number": 7, "body": gh.issues[7]["body"]}]), "")
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process([candidate(alert_type="a", subject_id="1")], limit=5, now=NOW)
        self.assertEqual(1, summary["filed"])

    def test_closed_issue_does_not_refile_when_last_seen_is_stale(self):
        gh = FakeGh()
        item = candidate(alert_type="a", subject_id="1")
        closed_at = item.last_seen.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(rak, "_run_gh", gh):
            first, _ = rak.process([item], limit=5, now=NOW)
            self.assertEqual(1, first["filed"])
            number = next(iter(gh.issues))
            gh.issues[number]["state"] = "closed"
            gh.issues[number]["closedAt"] = closed_at
            second, lines = rak.process([item], limit=5, now=NOW)
        self.assertEqual(0, second["filed"], "a sticky close must not mint a duplicate")
        self.assertEqual(1, second["skipped_closed"])
        self.assertEqual(1, len(gh.issues))
        self.assertTrue(any("closed-stale" in line for line in lines))

    def test_closed_issue_with_last_fire_inside_grace_is_stale(self):
        """#1747 closed 17:33:18; last fire 17:33:51 — same incident, not a relapse."""
        gh = FakeGh()
        last_seen = NOW - timedelta(hours=2)
        item = replace(candidate(alert_type="a", subject_id="1"), last_seen=last_seen)
        closed_at = (last_seen - timedelta(seconds=33)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gh.issues[1747] = {
            "title": "prior",
            "body": rak.marker("a", "1"),
            "labels": [],
            "comments": [],
            "state": "closed",
            "closedAt": closed_at,
        }
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process([item], limit=5, now=NOW)
        self.assertEqual(0, summary["filed"])
        self.assertEqual(1, summary["skipped_closed"])
        self.assertEqual(0, gh.count("issue create"))
        self.assertTrue(any("closed-stale" in line for line in lines))

    def test_closed_issue_relapse_reopens_instead_of_filing(self):
        gh = FakeGh()
        last_seen = NOW - timedelta(hours=2)
        item = replace(candidate(alert_type="a", subject_id="1"), last_seen=last_seen)
        closed_at = (last_seen - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gh.issues[1747] = {
            "title": "prior",
            "body": rak.marker("a", "1"),
            "labels": [],
            "comments": [],
            "state": "closed",
            "closedAt": closed_at,
        }
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process([item], limit=5, now=NOW)
        self.assertEqual(0, summary["filed"])
        self.assertEqual(1, summary["reopened"])
        self.assertEqual("open", gh.issues[1747]["state"])
        self.assertEqual(0, gh.count("issue create"))
        self.assertEqual(1, gh.count("issue reopen"))
        self.assertTrue(any("REOPENED #1747" in line for line in lines))

    def test_acked_key_is_skipped_even_with_no_github_issue(self):
        gh = FakeGh()
        item = candidate(alert_type="copier_coverage_critical", subject_id="copier_coverage")
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process(
                [item], limit=5, now=NOW,
                acked={("copier_coverage_critical", "copier_coverage")},
            )
        self.assertEqual(0, summary["filed"])
        self.assertEqual(1, summary["skipped_acked"])
        self.assertEqual(0, gh.count("issue create"))
        self.assertTrue(any("SKIP acked" in line for line in lines))

    def test_lookup_failure_is_fail_closed(self):
        gh = FakeGh(fail_on={"issue list"})
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process([candidate()], limit=5, now=NOW)
        self.assertEqual(0, summary["filed"])
        self.assertEqual(1, summary["errors"])
        self.assertEqual(0, gh.count("issue create"))
        self.assertTrue(any("fail-closed" in line for line in lines))

    def test_same_subject_two_severities_yield_one_issue(self):
        gh = FakeGh()
        items = [
            candidate(alert_type="flap", subject_id="seat-1", severity="WARNING", fires=9),
            candidate(alert_type="flap", subject_id="seat-1", severity="CRITICAL", fires=4),
        ]
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process(items, limit=5, now=NOW)
        self.assertEqual(1, summary["filed"])
        self.assertEqual(1, summary["collisions"])
        self.assertEqual(1, len(gh.issues))

    def test_dry_run_creates_nothing(self):
        gh = FakeGh()
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process([candidate()], limit=5, dry_run=True, now=NOW)
        self.assertEqual(1, summary["filed"], "dry-run reports what it would file")
        self.assertEqual({}, gh.issues)
        self.assertEqual(0, gh.count("issue create"))
        self.assertTrue(any(line.startswith("WOULD FILE") for line in lines))


class LimitTests(unittest.TestCase):
    def test_failed_creates_consume_the_attempt_limit(self):
        gh = FakeGh(fail_on={"issue create"})
        items = [candidate(alert_type=f"t{i}") for i in range(7)]
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process(items, limit=2, now=NOW)
        self.assertEqual(2, gh.count("issue create"))
        self.assertEqual((0, 2, 5), (summary["filed"], summary["errors"], summary["deferred"]))

    def test_limit_caps_issues_filed_per_run(self):
        gh = FakeGh()
        items = [candidate(alert_type=f"t{i}", subject_id=str(i), fires=10 - i) for i in range(7)]
        with mock.patch.object(rak, "_run_gh", gh):
            summary, lines = rak.process(items, limit=2, now=NOW)
        self.assertEqual(2, summary["filed"])
        self.assertEqual(5, summary["deferred"])
        self.assertEqual(2, gh.count("issue create"))
        self.assertEqual(["t0", "t1"], [gh.issues[n]["title"].split()[1] for n in sorted(gh.issues)])
        self.assertEqual(5, sum(1 for line in lines if line.startswith("DEFERRED")))

    def test_deferred_candidates_are_filed_on_the_next_run(self):
        gh = FakeGh()
        items = [candidate(alert_type=f"t{i}", subject_id=str(i), fires=10 - i) for i in range(3)]
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process(items, limit=2, now=NOW)
            summary, _ = rak.process(items, limit=2, now=NOW)
        self.assertEqual(1, summary["filed"])
        self.assertEqual(3, len(gh.issues))

    def test_limit_zero_files_nothing(self):
        gh = FakeGh()
        with mock.patch.object(rak, "_run_gh", gh):
            summary, _ = rak.process([candidate()], limit=0, now=NOW)
        self.assertEqual(0, summary["filed"])
        self.assertEqual(1, summary["deferred"])
        self.assertEqual(0, gh.count("issue create"))


class GrowthCommentTests(unittest.TestCase):
    def test_no_comment_without_material_growth(self):
        self.assertFalse(rak.should_comment(6, 5, 2.0))
        self.assertFalse(rak.should_comment(5, 5, 2.0))
        self.assertFalse(rak.should_comment(4, 5, 2.0))
        self.assertFalse(rak.should_comment(10, None, 2.0))
        self.assertTrue(rak.should_comment(10, 5, 2.0))
        self.assertTrue(rak.should_comment(11, 5, 2.0))

    def test_doubling_comments_once_and_then_stays_quiet(self):
        gh = FakeGh()
        small = candidate(alert_type="a", subject_id="1", fires=5)
        doubled = candidate(alert_type="a", subject_id="1", fires=10)
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process([small], limit=5, now=NOW)
            grew, _ = rak.process([doubled], limit=5, now=NOW)
            again, _ = rak.process([doubled], limit=5, now=NOW)
        self.assertEqual(1, grew["commented"])
        self.assertEqual(0, again["commented"], "growth is measured from the LAST comment")
        self.assertEqual(1, gh.count("issue comment"))
        self.assertIn("5 -> 10", list(gh.issues.values())[0]["comments"][0])

    def test_no_comment_flag_disables_commenting(self):
        gh = FakeGh()
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process([candidate(alert_type="a", subject_id="1", fires=5)], limit=5, now=NOW)
            summary, _ = rak.process(
                [candidate(alert_type="a", subject_id="1", fires=50)],
                limit=5, allow_comments=False, now=NOW,
            )
        self.assertEqual(0, summary["commented"])
        self.assertEqual(0, gh.count("issue comment"))


class CliTests(unittest.TestCase):
    def test_filing_errors_fail_the_service_exit_status(self):
        rows = [fire("engine-stopped", "global", "CRITICAL", d) for d in range(5)]
        with mock.patch.object(rak, "db_connect", return_value=FakeConn(rows)), \
             mock.patch.object(rak, "_run_gh", FakeGh(fail_on={"issue create"})), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, rak.main([]))

    def test_window_threshold_and_limit_are_flags(self):
        args = rak.build_parser().parse_args(["--window-days", "14", "--threshold", "9", "--limit", "1"])
        self.assertEqual((14, 9, 1), (args.window_days, args.threshold, args.limit))

    def test_defaults_match_the_issue_contract(self):
        args = rak.build_parser().parse_args([])
        self.assertEqual((7, 3, 5), (args.window_days, args.threshold, args.limit))
        self.assertEqual((3, 2, None), (args.min_distinct_days, args.max_fires_per_minute, args.include_severity))
        self.assertEqual(("CRITICAL", "WARNING"), rak.DEFAULT_ESCALATE_SEVERITIES)
        self.assertFalse(args.dry_run)

    def test_include_severity_is_additive_and_all_is_an_escape_hatch(self):
        self.assertEqual(["info"], rak.build_parser().parse_args(["--include-severity", "info"]).include_severity)
        self.assertEqual(["info", "ALL"], rak.build_parser().parse_args(["--include-severity", "info", "--include-severity", "ALL"]).include_severity)

    def test_main_resolves_include_severity_and_all(self):
        rows = [fire("info", "x", "INFO", d) for d in range(4)]
        captured = []
        real_group = rak.group_fires_detailed

        def capture(*args, **kwargs):
            captured.append(kwargs["severities"])
            return real_group(*args, **kwargs)

        for flags, expected in ((["--include-severity", "info"], ("CRITICAL", "INFO", "WARNING")),
                                (["--include-severity", "ALL"], None)):
            with mock.patch.object(rak, "db_connect", return_value=FakeConn(rows)), \
                 mock.patch.object(rak, "group_fires_detailed", side_effect=capture), \
                 mock.patch.object(rak, "_run_gh", FakeGh()), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, rak.main(["--dry-run", *flags]))
            self.assertEqual(expected, captured.pop())

    def test_main_reports_and_exits_1_when_the_table_is_unreadable(self):
        with mock.patch.object(rak, "gh_available", return_value=True), \
             mock.patch.object(rak, "db_connect", side_effect=RuntimeError("relation does not exist")), \
             mock.patch("sys.stdout") as out:
            self.assertEqual(1, rak.main([]))
        printed = " ".join(str(call) for call in out.write.call_args_list)
        self.assertIn("ALARM", printed)

    def test_main_refuses_a_live_run_without_gh(self):
        with mock.patch.object(rak, "gh_available", return_value=False), \
             mock.patch.object(rak, "db_connect", side_effect=AssertionError("must not touch the DB")), \
             mock.patch("sys.stdout"):
            self.assertEqual(1, rak.main([]))

    def test_main_dry_run_end_to_end_reads_window_and_files_nothing(self):
        rows = [
            *[fire("engine-stopped", "global", "CRITICAL", d) for d in range(5)],
            *[fire("repeat-alert-killer", "filed", "INFO", d) for d in range(6)],
        ]
        conn = FakeConn(rows)
        gh = FakeGh()
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", gh), \
             contextlib.redirect_stdout(buffer):
            self.assertEqual(0, rak.main(["--dry-run", "--window-days", "7", "--threshold", "3"]))
        printed = buffer.getvalue()
        self.assertIn("WOULD FILE type=engine-stopped", printed)
        self.assertNotIn("repeat-alert-killer", printed, "own alert type is excluded by default")
        self.assertIn("filed=1", printed)
        self.assertEqual(0, gh.count("issue create"))
        self.assertTrue(conn.closed)
        self.assertTrue(conn.readonly)
        self.assertEqual((7, rak.DEFAULT_MAX_ROWS), conn.params)

    def test_main_clamps_spread_gate_and_prints_parseable_filters(self):
        rows = [fire("engine-stopped", "global", "CRITICAL", d, minutes=i) for d in range(2) for i in range(4)]
        conn = FakeConn(rows)
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", FakeGh()), \
             contextlib.redirect_stdout(buffer):
            self.assertEqual(0, rak.main(["--dry-run", "--window-days", "2", "--min-distinct-days", "5"]))
        filters = next(line for line in buffer.getvalue().splitlines() if line.startswith("FILTERS:"))
        for key in ("groups", "severity_dropped", "threshold_dropped", "spread_dropped", "burst_suppressed_fires", "escalate_severities", "min_distinct_days", "max_fires_per_minute"):
            self.assertIn(f"{key}=", filters)
        self.assertIn("min_distinct_days=2", filters)
        self.assertIn("WOULD FILE type=engine-stopped", buffer.getvalue())

    def test_json_summary_includes_filter_observability(self):
        conn = FakeConn([fire("engine-stopped", "global", "CRITICAL", d) for d in range(4)])
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", FakeGh()), \
             contextlib.redirect_stdout(buffer):
            self.assertEqual(0, rak.main(["--dry-run", "--json"]))
        summary = json.loads(buffer.getvalue().splitlines()[-1])
        self.assertEqual((1, ("CRITICAL", "WARNING")), (summary["groups"], tuple(summary["escalate_severities"])))

    def test_summary_line_shape_is_parseable_by_the_wrapper(self):
        gh = FakeGh()
        with mock.patch.object(rak, "_run_gh", gh):
            _, lines = rak.process([candidate()], limit=5, now=NOW)
        summary_line = [line for line in lines if line.startswith("SUMMARY:")][-1]
        self.assertIsNotNone(re.search(r"filed=(\d+)", summary_line))
        self.assertIsNotNone(re.search(r"errors=(\d+)", summary_line))


class OutcomeGateTests(unittest.TestCase):
    """#1781: every numeric gate counts actionable/unclassified rows only."""

    def _dry_run(self, rows, *flags):
        conn = FakeConn(rows)
        gh = FakeGh()
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", gh), \
             contextlib.redirect_stdout(buffer):
            code = rak.main(["--dry-run", "--json", *flags])
        return code, gh, buffer.getvalue()

    def test_benign_replay_corpus_files_nothing(self):
        # 12 subjects x 4 CRITICAL reconcile_mismatch fires over 4 distinct
        # days: the OLD severity-only gates would have filed a dozen issues.
        outcomes = ["benign_close_lag", "expected_suppressed"]
        rows = [
            fire("reconcile_mismatch", f"{5 + s}:NQ", "CRITICAL", d, minutes=s, outcome=outcomes[s % 2])
            for s in range(12)
            for d in range(4)
        ]
        found, stats = rak.group_fires_detailed(rows)
        self.assertEqual([], found)
        self.assertEqual(48, stats.lifecycle_or_suppressed)

        code, gh, printed = self._dry_run(rows)
        self.assertEqual(0, code)
        summary = json.loads(printed.splitlines()[-1])
        self.assertEqual((0, 0, 0), (summary["candidates"], summary["filed"], summary["commented"]))
        self.assertEqual(48, summary["lifecycle_or_suppressed"])
        self.assertIn("lifecycle_or_suppressed=48", printed)
        self.assertNotIn("WOULD FILE", printed)
        self.assertEqual(0, gh.count("issue create"))
        self.assertEqual(0, gh.count("issue comment"))

    def test_lifecycle_only_key_never_becomes_a_candidate(self):
        outcomes = ["lifecycle_start", "lifecycle_progress", "lifecycle_success"]
        rows = [
            fire("weekend_winner_refresh_alert", "global", "CRITICAL", d, minutes=d * 2 + i,
                 outcome=outcomes[(d + i) % 3])
            for d in range(5)
            for i in range(2)
        ]
        found, stats = rak.group_fires_detailed(rows)
        self.assertEqual([], found)
        self.assertEqual(10, stats.lifecycle_or_suppressed)

    def test_actionable_fires_below_threshold_under_lifecycle_noise_do_not_file(self):
        # The #1762/#1765 inflation fix: 2 actionable + 8 lifecycle rows over
        # 4 days cleared the old >3 gate on noise alone.
        rows = (
            [fire("reconcile_mismatch", "5:NQ", "CRITICAL", d, minutes=1, outcome="actionable")
             for d in range(2)]
            + [fire("reconcile_mismatch", "5:NQ", "CRITICAL", d, minutes=2 + i, outcome="lifecycle_progress")
               for d in range(4)
               for i in range(2)]
        )
        found, stats = rak.group_fires_detailed(rows)
        self.assertEqual([], found)
        self.assertEqual(8, stats.lifecycle_or_suppressed)

    def test_genuine_signal_files_and_noise_surfaces_as_a_display_stat(self):
        actionable = [
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", 6, minutes=1, outcome="actionable"),
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", 6, minutes=2, outcome="actionable"),
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", 5, minutes=1, outcome="actionable"),
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", 5, minutes=2, outcome="actionable"),
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", 4, minutes=1, outcome="actionable"),
        ]
        noise = [
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", d, minutes=9, outcome="lifecycle_resolved")
            for d in range(4)
        ]
        found, stats = rak.group_fires_detailed(actionable + noise)
        self.assertEqual(1, len(found))
        item = found[0]
        # 5 actionable fires over 3 distinct days survive on their own; the
        # lifecycle noise neither dilutes nor inflates them.
        self.assertEqual((5, 3, 4), (item.effective_fires, item.distinct_days, item.lifecycle_or_suppressed))
        self.assertEqual(4, stats.lifecycle_or_suppressed)

        body = rak.build_issue_body(item, window_days=7, threshold=3, now=NOW)
        self.assertIn("| Lifecycle/suppressed fires (not counted, #1781) | 4 |", body)

        code, _, printed = self._dry_run(actionable + noise)
        self.assertEqual(0, code)
        self.assertIn("WOULD FILE type=reconcile_mismatch", printed)
        self.assertIn("lifecycle_or_suppressed=4", printed)

    def test_legacy_null_outcome_derives_through_classify_legacy_mirror(self):
        # alert_fires rows written before the outcome column existed select as
        # NULL; FIRES_SQL derives their verdict at read time. The test mirrors
        # that derivation with alert_outcome.classify_legacy (the executable
        # spec of the SQL) so the derivation semantics stay exercised here.
        fired_at = NOW - timedelta(days=2, minutes=5)
        event = {
            "event_type": "position_mismatch",
            "strategy_id": 5,
            "instrument": "NQ",
            "reason": "db_pos=3 nt_pos=0",
            "action_taken": "alert_skipped_forward_test",
            "detected_at": fired_at.replace(tzinfo=None) + timedelta(minutes=2),
        }
        derived = ao.classify_legacy("reconcile_mismatch", "drop", "5:NQ", fired_at, [event])
        self.assertEqual(ao.OUTCOME_BENIGN_CLOSE_LAG, derived)
        rows = [
            fire("reconcile_mismatch", "5:NQ", "CRITICAL", d, minutes=1 + i, outcome=derived)
            for d in (6, 5, 4)
            for i in range(2)
        ]
        found, stats = rak.group_fires_detailed(rows)
        self.assertEqual([], found)
        self.assertEqual(6, stats.lifecycle_or_suppressed)


class IncidentTests(unittest.TestCase):
    """#1781: correlated candidate bursts file ONE incident, not a dozen issues."""

    TYPE = "reconcile_mismatch"
    BASE = NOW - timedelta(days=6, hours=3)

    @classmethod
    def _row(cls, subject, fired_at, outcome="actionable"):
        return (cls.TYPE, subject, "CRITICAL", fired_at, True, "probe.py", outcome)

    @classmethod
    def _burst_rows(cls):
        rows = []
        # 12 candidate subjects, 5 actionable fires over 4 distinct days each,
        # FIRST actionable fires chaining 1 minute apart -> one cluster.
        for s in range(12):
            subject = f"{5 + s}:NQ"
            first = cls.BASE + timedelta(minutes=s)
            rows.append(cls._row(subject, first))
            rows.append(cls._row(subject, first + timedelta(days=1)))
            rows.append(cls._row(subject, first + timedelta(days=2)))
            rows.append(cls._row(subject, first + timedelta(days=2, minutes=1)))
            rows.append(cls._row(subject, first + timedelta(days=3)))
        # One sub-gate subject with 2 actionable fires inside the expanded
        # window (BASE-15m .. BASE+11m+15m): must join the incident's subject
        # list without becoming a candidate itself.
        rows.append(cls._row("7:ES", cls.BASE + timedelta(minutes=5)))
        rows.append(cls._row("7:ES", cls.BASE + timedelta(minutes=20)))
        return rows

    def test_incident_marker_format_is_the_documented_contract(self):
        stamp = datetime(2026, 9, 2, 14, 5, tzinfo=timezone.utc)
        self.assertEqual(
            "<!-- routine:alert-incident:reconcile_mismatch:20260902T1405 -->",
            rak.incident_marker(self.TYPE, stamp),
        )
        rendered = rak.incident_marker("a:b-->c", stamp)
        found = rak.INCIDENT_MARKER_RE.findall(rendered)
        self.assertEqual(1, len(found))
        self.assertEqual(
            rendered, rak._render_marker(found[0][0], found[0][1], namespace="alert-incident")
        )

    def test_incident_marker_naive_input_is_read_as_utc(self):
        """A naive window_start must render as UTC, never host-local time.

        R1 and R2 render the same incident marker from the same window; if
        either side interpreted naive datetimes as local time the two routines
        would fork the marker string and one burst could be tracked twice.
        """
        aware = datetime(2026, 9, 2, 14, 5, tzinfo=timezone.utc)
        naive = datetime(2026, 9, 2, 14, 5)
        self.assertEqual(
            rak.incident_marker(self.TYPE, aware),
            rak.incident_marker(self.TYPE, naive),
        )

    def test_marker_index_picks_up_incident_markers(self):
        gh = FakeGh()
        gh.issues[42] = {
            "title": "incident", "body": rak.incident_marker(self.TYPE, self.BASE),
            "labels": [], "comments": [], "state": "open",
        }
        with mock.patch.object(rak, "_run_gh", gh):
            index = rak.load_marker_index("jdrolls/ralph-trades-v3")
        self.assertEqual(42, index[rak.incident_marker(self.TYPE, self.BASE)].number)

    def test_correlated_burst_files_one_incident_with_full_subject_list(self):
        rows = self._burst_rows()
        conn = FakeConn(rows)
        gh = FakeGh()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", gh), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, rak.main([]))

        self.assertEqual(1, len(gh.issues), "one incident, zero per-key issues")
        self.assertEqual(1, gh.count("issue create"))
        issue = next(iter(gh.issues.values()))
        self.assertEqual(["reliability", "P1"], issue["labels"])
        self.assertIn("[alert-incident] reconcile_mismatch — 13 subjects correlated burst", issue["title"])
        self.assertIn(rak.incident_marker(self.TYPE, self.BASE), issue["body"])
        self.assertIn("#1781", issue["body"])
        self.assertIn("deliberately NOT filed", issue["body"])
        # Full affected-subject list: all 12 candidates PLUS the sub-gate key.
        for s in range(12):
            self.assertIn(f"`{5 + s}:NQ` | 1 |", issue["body"])
        self.assertIn("| `7:ES` | 2 |", issue["body"])

    def test_dry_run_prints_the_incident_and_absorbed_skips(self):
        rows = self._burst_rows()
        conn = FakeConn(rows)
        gh = FakeGh()
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=conn), \
             mock.patch.object(rak, "_run_gh", gh), \
             contextlib.redirect_stdout(buffer):
            self.assertEqual(0, rak.main(["--dry-run"]))
        printed = buffer.getvalue()
        self.assertIn("WOULD FILE INCIDENT type=reconcile_mismatch subjects=13", printed)
        self.assertIn(f"  marker: {rak.incident_marker(self.TYPE, self.BASE)}", printed)
        self.assertIn("  affected: `7:ES` fires=2", printed)
        self.assertEqual(
            12,
            sum(1 for line in printed.splitlines() if line.startswith("SKIP (absorbed by incident)")),
        )
        self.assertEqual({}, gh.issues)

    def test_second_run_refiles_nothing_and_absorbed_keys_stay_silent(self):
        rows = self._burst_rows()
        gh = FakeGh()

        def run():
            buffer = io.StringIO()
            with mock.patch.object(rak, "db_connect", return_value=FakeConn(rows)), \
                 mock.patch.object(rak, "_run_gh", gh), \
                 contextlib.redirect_stdout(buffer):
                code = rak.main(["--json"])
            self.assertEqual(0, code)
            return json.loads(buffer.getvalue().splitlines()[-1])

        first = run()
        self.assertEqual((1, 1, 0, 0), (first["incidents"], first["filed"], first["errors"], first["existing"]))
        second = run()
        self.assertEqual((0, 0, 0), (second["filed"], second["commented"], second["errors"]))
        self.assertEqual(1, second["existing"], "the incident itself is recognized, not refiled")
        self.assertEqual(12, second["absorbed"])
        self.assertEqual(1, len(gh.issues))
        self.assertEqual(1, gh.count("issue create"))
        self.assertEqual(0, gh.count("issue comment"))

    def test_raising_min_subjects_falls_back_to_per_key_filing(self):
        rows = self._burst_rows()
        gh = FakeGh()
        buffer = io.StringIO()
        with mock.patch.object(rak, "db_connect", return_value=FakeConn(rows)), \
             mock.patch.object(rak, "_run_gh", gh), \
             contextlib.redirect_stdout(buffer):
            self.assertEqual(0, rak.main(["--dry-run", "--incident-min-subjects", "13"]))
        printed = buffer.getvalue()
        self.assertNotIn("WOULD FILE INCIDENT", printed)
        self.assertEqual(
            5, sum(1 for line in printed.splitlines() if line.startswith("WOULD FILE "))
        )

    def test_incident_flags_default_to_the_alert_incidents_contract(self):
        args = rak.build_parser().parse_args([])
        self.assertEqual(
            (rak.DEFAULT_INCIDENT_MIN_SUBJECTS, rak.DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES),
            (args.incident_min_subjects, args.incident_cluster_gap_minutes),
        )
        self.assertEqual(5, rak.DEFAULT_INCIDENT_MIN_SUBJECTS)
        self.assertEqual(15, rak.DEFAULT_INCIDENT_CLUSTER_GAP_MINUTES)


if __name__ == "__main__":
    unittest.main()
