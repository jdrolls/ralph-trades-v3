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
"""

import contextlib
import io
import json
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import repeat_alert_killer as rak  # noqa: E402


NOW = datetime(2026, 7, 28, 9, 0, tzinfo=timezone.utc)


def fire(alert_type, subject_id, severity, days_ago, *, delivered=True, source="probe.py", hours=0):
    """One alert_fires row in the tuple shape psycopg2 returns."""
    fired_at = NOW - timedelta(days=days_ago, hours=hours)
    return (alert_type, subject_id, severity, fired_at, delivered, source)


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

    def __init__(self, rows):
        self.rows = rows
        self.params = None
        self.readonly = False
        self.closed = False

    def set_session(self, **kwargs):
        self.readonly = bool(kwargs.get("readonly"))

    def cursor(self):
        outer = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, _sql, params=None):
                outer.params = params

            def fetchall(self):
                return list(outer.rows)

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
        head = " ".join(args[:2])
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
        return 1, "", f"unsupported: {args}"

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _flag(args, name):
        return args[args.index(name) + 1] if name in args else None

    def _list(self, args):
        search = self._flag(args, "--search")
        if search is None:
            # Plain listing: the issues API, immediately consistent. This is the
            # only path the routine is allowed to take.
            label = self._flag(args, "--label")
            hits = [
                {"number": number, "body": issue["body"]}
                for number, issue in sorted(self.issues.items())
                if issue["state"] == "open" and (label is None or label in issue["labels"])
            ]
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
        body = Path(self._flag(args, "--body-file")).read_text()
        labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
        number = self.next_number
        self.next_number += 1
        self.issues[number] = {
            "title": self._flag(args, "--title"),
            "body": body,
            "labels": labels,
            "comments": [],
            "state": "open",
        }
        return 0, f"https://github.com/jdrolls/ralph-trades-v3/issues/{number}\n", ""

    def _comment(self, args):
        number = int(args[2])
        if number not in self.issues:
            return 1, "", "not found"
        self.issues[number]["comments"].append(Path(self._flag(args, "--body-file")).read_text())
        return 0, "", ""

    def count(self, head):
        return sum(1 for call in self.calls if " ".join(call[:2]) == head)


class GroupingTests(unittest.TestCase):
    def test_groups_by_type_subject_severity_and_applies_threshold(self):
        rows = [
            *[fire("engine-stopped", "global", "CRITICAL", d) for d in range(5)],
            *[fire("stale-bar", "ES", "WARNING", d) for d in range(4)],
            *[fire("quiet", "x", "INFO", d) for d in range(3)],  # exactly 3 -> below "> 3"
        ]
        found = rak.group_fires(rows, threshold=3)
        self.assertEqual(
            [("engine-stopped", "global", 5), ("stale-bar", "ES", 4)],
            [(c.alert_type, c.subject_id, c.fires) for c in found],
        )

    def test_same_subject_different_severity_are_separate_groups(self):
        rows = [
            *[fire("flap", "seat-1", "CRITICAL", d) for d in range(4)],
            *[fire("flap", "seat-1", "WARNING", d, hours=1) for d in range(5)],
        ]
        found = rak.group_fires(rows, threshold=3)
        self.assertEqual([("WARNING", 5), ("CRITICAL", 4)], [(c.severity, c.fires) for c in found])

    def test_rollups_counts_histogram_and_sources(self):
        rows = [
            fire("noisy", "seat-9", "WARNING", 2, delivered=True, source="a.sh"),
            fire("noisy", "seat-9", "WARNING", 2, delivered=False, source="a.sh", hours=1),
            fire("noisy", "seat-9", "WARNING", 1, delivered=False, source="b.py"),
            fire("noisy", "seat-9", "WARNING", 0, delivered=False, source="a.sh"),
        ]
        found = rak.group_fires(rows, threshold=3)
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
        self.assertEqual(["big", "mid", "small"], [c.alert_type for c in rak.group_fires(rows, threshold=3)])

    def test_excludes_alert_types_case_insensitively(self):
        rows = [
            *[fire("repeat-alert-killer", "filed", "INFO", d) for d in range(6)],
            *[fire("real", "x", "INFO", d) for d in range(6)],
        ]
        found = rak.group_fires(rows, threshold=3, exclude_alert_types=["Repeat-Alert-Killer"])
        self.assertEqual(["real"], [c.alert_type for c in found])

    def test_naive_timestamps_and_text_booleans_are_coerced(self):
        naive = NOW.replace(tzinfo=None)
        rows = [("t", "s", "warning", naive - timedelta(days=i), "t" if i else "f", "src") for i in range(5)]
        item = rak.group_fires(rows, threshold=3)[0]
        self.assertEqual("WARNING", item.severity)
        self.assertEqual(5, item.fires)
        self.assertEqual(4, item.delivered_fires)
        self.assertEqual(timezone.utc, item.last_seen.tzinfo)

    def test_threshold_is_a_parameter_not_a_constant(self):
        rows = [fire("t", "s", "INFO", d) for d in range(5)]
        self.assertEqual(1, len(rak.group_fires(rows, threshold=4)))
        self.assertEqual(0, len(rak.group_fires(rows, threshold=5)))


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

    def test_marker_index_reads_every_open_issue_once_per_run(self):
        gh = FakeGh()
        items = [candidate(alert_type=f"t{i}", subject_id=str(i)) for i in range(3)]
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process(items, limit=5, now=NOW)
            index_calls = [c for c in gh.calls if c[:2] == ["issue", "list"]]
        self.assertEqual(1, len(index_calls), "one listing per run, not one per candidate")
        self.assertNotIn("--label", index_calls[0], "a de-labelled issue must still be seen")
        self.assertIn("--json", index_calls[0])
        self.assertIn("number,body", index_calls[0])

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

    def test_closed_issue_does_not_block_refiling(self):
        gh = FakeGh()
        item = candidate(alert_type="a", subject_id="1")
        with mock.patch.object(rak, "_run_gh", gh):
            rak.process([item], limit=5, now=NOW)
            for issue in gh.issues.values():
                issue["state"] = "closed"
            summary, _ = rak.process([item], limit=5, now=NOW)
        self.assertEqual(1, summary["filed"])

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
    def test_window_threshold_and_limit_are_flags(self):
        args = rak.build_parser().parse_args(["--window-days", "14", "--threshold", "9", "--limit", "1"])
        self.assertEqual((14, 9, 1), (args.window_days, args.threshold, args.limit))

    def test_defaults_match_the_issue_contract(self):
        args = rak.build_parser().parse_args([])
        self.assertEqual((7, 3, 5), (args.window_days, args.threshold, args.limit))
        self.assertFalse(args.dry_run)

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

    def test_summary_line_shape_is_parseable_by_the_wrapper(self):
        gh = FakeGh()
        with mock.patch.object(rak, "_run_gh", gh):
            _, lines = rak.process([candidate()], limit=5, now=NOW)
        summary_line = [line for line in lines if line.startswith("SUMMARY:")][-1]
        self.assertIsNotNone(re.search(r"filed=(\d+)", summary_line))
        self.assertIsNotNone(re.search(r"errors=(\d+)", summary_line))


if __name__ == "__main__":
    unittest.main()
