"""Database-free regression tests for the #1243 dark-seat actuator."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

_ACTUATOR = Path(__file__).resolve().parents[2] / "scripts" / "dark_seat_auto_disable.py"
_SPEC = importlib.util.spec_from_file_location("dark_seat_auto_disable", _ACTUATOR)
assert _SPEC is not None and _SPEC.loader is not None
actuator = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = actuator
_SPEC.loader.exec_module(actuator)


class FakeRow:
    def __init__(self, **values: object) -> None:
        self._mapping = values


class FakeResult:
    def __init__(self, rows: list[FakeRow] | None = None, *, rowcount: int = 0) -> None:
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchall(self) -> list[FakeRow]:
        return self.rows

    def fetchone(self) -> FakeRow | None:
        return self.rows[0] if self.rows else None


class ActionDb:
    """Records only the narrow query surface used by execute_actions."""

    def __init__(
        self, *, open_seats: set[int] = set(), money_seats: set[int] = set(),
        opens_after_precheck: set[int] = set(), update_rowcounts: list[int] | None = None,
    ) -> None:
        self.open_seats = open_seats
        self.money_seats = money_seats
        self.opens_after_precheck = opens_after_precheck
        self.prechecked: set[int] = set()
        self.update_rowcounts = list(update_rowcounts or [])
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        self.calls.append((sql, params))
        # Order matters: the guarded UPDATE now carries `AND NOT is_money_seat(:id)` as
        # #1377 defence-in-depth, so it ALSO contains the classifier substring. Dispatch on
        # the most specific pattern first, or the UPDATE is misrouted to the classifier
        # branch and silently reports no rows disabled.
        if "UPDATE live_strategies" in sql:
            # The real predicate re-reads both guards at write time. This models a
            # position opened after the diagnostic precheck but before the UPDATE.
            if params["id"] in self.money_seats or params["id"] in self.open_seats:
                return FakeResult(rowcount=0)
            return FakeResult(rowcount=self.update_rowcounts.pop(0))
        if "FROM live_positions" in sql:
            seat_id = params["id"]
            if seat_id in self.opens_after_precheck and seat_id not in self.prechecked:
                self.prechecked.add(seat_id)
                self.open_seats.add(seat_id)
                return FakeResult([FakeRow(has_open_position=False)])
            return FakeResult([FakeRow(has_open_position=seat_id in self.open_seats)])
        if "is_money_seat(" in sql:
            return FakeResult([FakeRow(is_money_seat=params["id"] in self.money_seats)])
        raise AssertionError(f"unexpected SQL: {sql}")

    @property
    def updates(self) -> list[tuple[str, dict[str, object]]]:
        return [call for call in self.calls if "UPDATE live_strategies" in call[0]]


class HistoryDb:
    """Stub rows for load_follower_histories; it has no engine or connection."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        self.calls.append((sql, params))
        if "FROM prop_farm_accounts" in sql:
            return FakeResult([FakeRow(
                account_name="PA-follower", firm="Apex", master_name="BROKER-MASTER", sim_account_id=7,
            )])
        if "master_fills" in sql:
            return FakeResult([FakeRow(master_fills=1, mirror_fills=0, has_snapshot=True)])
        raise AssertionError(f"unexpected SQL: {sql}")


class CanaryExclusionTests(unittest.TestCase):
    """#1268: a canary mirror must not reset a seat's dark streak."""

    def setUp(self) -> None:
        self.text_patcher = patch.object(actuator, "_text", lambda sql: sql)
        self.text_patcher.start()
        self.addCleanup(self.text_patcher.stop)

    def test_mirror_count_excludes_the_canary_instrument(self) -> None:
        db = HistoryDb()
        windows = actuator.trailing_session_windows(
            datetime(2026, 7, 27, 20, 0, tzinfo=timezone.utc), 2
        )
        actuator.load_follower_histories(db, None, windows)
        window_calls = [c for c in db.calls if "master_fills" in c[0]]
        self.assertTrue(window_calls, "expected at least one window query")
        sql, params = window_calls[0]
        self.assertIn("SPLIT_PART(ne.instrument", sql)
        self.assertEqual(params["canary_symbol"], "MES")

    def test_master_window_query_uses_shared_subtractive_predicate(self) -> None:
        db = HistoryDb()
        windows = actuator.trailing_session_windows(
            datetime(2026, 7, 27, 20, 0, tzinfo=timezone.utc), 1
        )
        actuator.load_follower_histories(db, None, windows)
        window_calls = [call for call in db.calls if "master_fills" in call[0]]
        self.assertTrue(window_calls, "expected a master window query")
        sql = window_calls[0][0]
        self.assertIn(actuator.master_fill_predicate(), sql)
        self.assertNotIn("IN ('matched_order', 'matched_position')", sql)

    def test_mirror_count_requires_a_paired_counted_master_fill(self) -> None:
        """#1371: an unpaired mirror row must not prove copy health.

        The pre-market check writes its master leg as `pre_session_test` (excluded
        from master_fills) and the follower leg as plain `mirror`. Counting that row
        marked a session HEALTHY and reset the dark streak for a seat that mirrored
        none of the strategy's fills — a fail-open in the actuator that protects a
        funded account. Coverage now requires the pairing, and the pairing window is
        the same 120s the #1057 pager uses.
        """
        db = HistoryDb()
        windows = actuator.trailing_session_windows(
            datetime(2026, 8, 7, 20, 0, tzinfo=timezone.utc), 1
        )
        actuator.load_follower_histories(db, None, windows)
        sql, params = [call for call in db.calls if "master_fills" in call[0]][0]
        mirror_clause = sql.split("AS master_fills", 1)[1].split("AS mirror_fills", 1)[0]
        self.assertIn("EXISTS", mirror_clause)
        self.assertIn(actuator.master_fill_predicate("m.classification"), mirror_clause)
        self.assertEqual(timedelta(seconds=120), params["pair_window"])
        self.assertEqual(
            timedelta(seconds=actuator._DEFAULT_PAIR_WINDOW_SECONDS), params["pair_window"],
        )

    def test_mirror_pairing_rejects_opposite_or_differently_sized_fills(self) -> None:
        """Same symbol alone must not make a real-money seat look healthy."""
        db = HistoryDb()
        windows = actuator.trailing_session_windows(
            datetime(2026, 8, 7, 20, 0, tzinfo=timezone.utc), 1
        )
        actuator.load_follower_histories(db, None, windows)
        sql = [call for call in db.calls if "master_fills" in call[0]][0][0]
        mirror_clause = sql.split("AS master_fills", 1)[1].split("AS mirror_fills", 1)[0]
        self.assertIn("m.side = ne.side", mirror_clause)
        self.assertIn("m.quantity = ne.quantity", mirror_clause)
        self.assertIn("m.nt_time <= ne.nt_time", mirror_clause)
        self.assertIn("m.nt_time >= :window_start", mirror_clause)
        self.assertIn("m.nt_time < :window_end", mirror_clause)

    def test_load_follower_histories_rejects_nonpositive_pair_window(self) -> None:
        with self.assertRaisesRegex(ValueError, "pair_window_seconds must be > 0"):
            actuator.load_follower_histories(
                HistoryDb(), None,
                actuator.trailing_session_windows(
                    datetime(2026, 8, 7, 20, 0, tzinfo=timezone.utc), 1),
                pair_window_seconds=0,
            )

    def test_canary_symbol_honours_env_override(self) -> None:
        with patch.dict(os.environ, {"COPY_PATH_CANARY_INSTRUMENT": "m2k "}):
            self.assertEqual(actuator.canary_symbol(), "M2K")

    def test_canary_symbol_strips_contract_month(self) -> None:
        with patch.dict(os.environ, {"COPY_PATH_CANARY_INSTRUMENT": "MES SEP26"}):
            self.assertEqual(actuator.canary_symbol(), "MES")


class DarkSeatAutoDisableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text_patcher = patch.object(actuator, "_text", lambda sql: sql)
        self.text_patcher.start()
        self.addCleanup(self.text_patcher.stop)
        start = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)
        self.window = actuator.SessionWindow(start, start + timedelta(days=1))

    def observation(self, state: str) -> object:
        facts = {
            "DARK": (1, 0, True),
            "HEALTHY": (1, 1, True),
            "SKIPPED": (0, 0, False),
        }[state]
        return actuator.WindowObservation(self.window, *facts)

    def follower(self, states: list[str], *, sim_account_id: int = 7) -> object:
        return actuator.FollowerObservation(
            "PA-follower", "Apex", "MASTER", sim_account_id,
            tuple(self.observation(state) for state in states),
        )

    def seat(self, seat_id: int = 11) -> object:
        return actuator.SeatCandidate(seat_id, "PA-follower", "Apex", "MASTER", 2)

    def test_threshold_dark_windows_is_a_candidate(self) -> None:
        candidates = actuator.evaluate_auto_disable([self.follower(["DARK", "DARK"])], 2, 1)
        self.assertEqual(1, len(candidates))
        self.assertEqual(2, candidates[0].sessions)

    def test_one_less_than_threshold_is_not_a_candidate(self) -> None:
        candidates = actuator.evaluate_auto_disable([self.follower(["DARK"])], 2, 1)
        self.assertEqual((), candidates)

    def test_healthy_window_resets_dark_streak(self) -> None:
        candidates = actuator.evaluate_auto_disable(
            [self.follower(["DARK", "HEALTHY", "DARK", "DARK"])], 2, 1)
        self.assertEqual((), candidates)

    def test_skipped_windows_are_transparent_to_dark_streak(self) -> None:
        candidates = actuator.evaluate_auto_disable(
            [self.follower(["DARK", "SKIPPED", "DARK"])], 2, 1)
        self.assertEqual(1, len(candidates))
        self.assertEqual(2, candidates[0].sessions)

    def test_open_position_is_skipped_without_an_update(self) -> None:
        db = ActionDb(open_seats={11})
        disabled, skipped, skipped_money, cap_exceeded = actuator.execute_actions(
            db, [self.seat()], enabled=True, dry_run=False, max_disables=5)
        self.assertEqual([], disabled)
        self.assertEqual([self.seat()], skipped)
        self.assertEqual([], skipped_money)
        self.assertFalse(cap_exceeded)
        self.assertEqual([], db.updates)

    def test_position_opening_between_precheck_and_update_refuses_disable(self) -> None:
        """The UPDATE's own guard closes the demonstrated open-position race."""
        db = ActionDb(opens_after_precheck={11}, update_rowcounts=[1])
        disabled, skipped_open, skipped_money, cap_exceeded = actuator.execute_actions(
            db, [self.seat()], enabled=True, dry_run=False, max_disables=5,
        )
        self.assertEqual([], disabled)
        self.assertEqual([], skipped_open)  # It was flat when the diagnostic check ran.
        self.assertEqual([], skipped_money)
        self.assertFalse(cap_exceeded)
        self.assertEqual(1, len(db.updates))
        update_sql, _ = db.updates[0]
        normalised = " ".join(update_sql.split())
        self.assertIn("NOT EXISTS ( SELECT 1 FROM live_positions lp", normalised)
        self.assertIn("lp.live_strategy_id = live_strategies.id", normalised)
        self.assertIn("lp.closed_at IS NULL", normalised)

    def test_guarded_update_carries_the_money_seat_predicate(self) -> None:
        """#1377: the UPDATE must re-check the guard itself, not trust the pre-filter.

        Cross-vendor audit found a TOCTOU: classification and disable are separate
        statements, so an account activated in between could let a now-money seat be
        disabled. The predicate below is what closes that window — pin it so a future
        edit cannot quietly drop it back to a pre-filter-only guard.
        """
        sim_seat = self.seat(21)
        db = ActionDb(update_rowcounts=[1])
        actuator.execute_actions(
            db, [sim_seat], enabled=True, dry_run=False, max_disables=5,
        )
        update_sql, _ = db.updates[0]
        normalised = " ".join(update_sql.split())
        self.assertIn("AND NOT is_money_seat(:id)", normalised)

    def test_money_seat_is_skipped_while_sim_seat_is_disabled(self) -> None:
        """#1377: paid seats are spared; the sim-only dark-seat path still works."""
        money_seat = self.seat(11)
        sim_seat = self.seat(12)
        db = ActionDb(money_seats={money_seat.seat_id}, update_rowcounts=[1])

        disabled, skipped_open, skipped_money, cap_exceeded = actuator.execute_actions(
            db, [money_seat, sim_seat], enabled=True, dry_run=False, max_disables=5,
        )

        self.assertEqual([sim_seat], disabled)
        self.assertEqual([], skipped_open)
        self.assertEqual([money_seat], skipped_money)
        self.assertFalse(cap_exceeded)
        self.assertEqual([12], [params["id"] for _, params in db.updates])
        lines = actuator._output_lines({
            "followers_checked": 1, "candidates": 2, "disabled": 1,
            "skipped_open_position": 0, "skipped_money_seat": 1, "errors": 0,
            "cap_exceeded": False, "max_disables": 5, "enabled": True,
            "dry_run": False, "disabled_seats": disabled, "skipped_open_seats": [],
            "skipped_money_seats": skipped_money,
        }, False)
        self.assertTrue(any("SKIPPED_MONEY_SEAT seat=11" in line for line in lines))

    def test_kill_switch_only_exact_one_enables_writes(self) -> None:
        payload = {
            "followers_checked": 0, "candidates": 0, "disabled": 0, "skipped_open_position": 0,
            "skipped_money_seat": 0, "errors": 0, "cap_exceeded": False,
            "max_disables": 5, "enabled": False, "dry_run": False,
            "disabled_seats": [], "skipped_open_seats": [], "skipped_money_seats": [],
        }
        observed_enabled: list[bool] = []

        def fake_run(*args: object) -> tuple[int, dict[str, object]]:
            observed_enabled.append(args[5])
            return 0, payload

        for value, expected in ((None, False), ("0", False), ("1", True), ("01", False)):
            env = {} if value is None else {"DARK_SEAT_AUTO_DISABLE_ENABLED": value}
            with patch.dict(os.environ, env, clear=True), patch.object(actuator, "run", fake_run), \
                    patch.object(sys, "argv", [str(_ACTUATOR)]), patch("sys.stdout", new_callable=StringIO):
                self.assertEqual(0, actuator.main())
            self.assertEqual(expected, observed_enabled.pop())

        for enabled in (False,):
            db = ActionDb(update_rowcounts=[1])
            disabled, _, _, _ = actuator.execute_actions(
                db, [self.seat()], enabled=enabled, dry_run=False, max_disables=5)
            self.assertEqual([], disabled)
            self.assertEqual([], db.updates)

    def test_dry_run_never_writes_even_when_enabled(self) -> None:
        db = ActionDb(update_rowcounts=[1])
        disabled, _, _, _ = actuator.execute_actions(
            db, [self.seat()], enabled=True, dry_run=True, max_disables=5)
        self.assertEqual([], disabled)
        self.assertEqual([], db.updates)

    def test_cap_exceeded_performs_no_disables_and_reports_alarm(self) -> None:
        db = ActionDb(update_rowcounts=[1, 1])
        disabled, _, _, cap_exceeded = actuator.execute_actions(
            db, [self.seat(11), self.seat(12)], enabled=True, dry_run=False, max_disables=1)
        self.assertEqual([], disabled)
        self.assertTrue(cap_exceeded)
        self.assertEqual([], db.updates)
        payload = {
            "followers_checked": 2, "candidates": 2, "disabled": 0, "skipped_open_position": 0,
            "skipped_money_seat": 0, "errors": 0, "cap_exceeded": True,
            "max_disables": 1, "enabled": True, "dry_run": False,
            "disabled_seats": [], "skipped_open_seats": [], "skipped_money_seats": [],
        }
        lines = actuator._output_lines(payload, False)
        self.assertTrue(any("DISABLE_CAP_EXCEEDED" in line for line in lines))

    def test_session_windows_are_dst_safe_at_spring_and_fall_boundaries(self) -> None:
        eastern = ZoneInfo("America/New_York")
        # The endpoints straddle Mar 8 (spring forward) and Nov 1 (fall back) in 2026.
        for now in (datetime(2026, 3, 10, 18, tzinfo=timezone.utc),
                    datetime(2026, 11, 3, 18, tzinfo=timezone.utc)):
            windows = actuator.trailing_session_windows(now, 5)
            oldest_first = tuple(reversed(windows))
            self.assertEqual(5, len(windows))
            for window in windows:
                for boundary in (window.start, window.end):
                    local = boundary.astimezone(eastern)
                    self.assertEqual((9, 30), (local.hour, local.minute))
            for earlier, later in zip(oldest_first, oldest_first[1:]):
                self.assertEqual(earlier.end, later.start)
                self.assertLess(earlier.start, earlier.end)

    def test_master_resolution_uses_broker_override_for_master_fills(self) -> None:
        db = HistoryDb()
        with patch.object(actuator, "_text", lambda sql: sql):
            histories = actuator.load_follower_histories(db, None, (self.window,))
        self.assertIn("COALESCE(sa.broker_account_name, sa.name)", db.calls[0][0])
        self.assertEqual("BROKER-MASTER", histories[0].master_name)
        self.assertEqual("BROKER-MASTER", db.calls[1][1]["master_name"])

    def test_main_emits_exactly_one_summary_on_all_paths(self) -> None:
        normal = {
            "followers_checked": 1, "candidates": 0, "disabled": 0, "skipped_open_position": 0,
            "skipped_money_seat": 0, "errors": 0, "cap_exceeded": False,
            "max_disables": 5, "enabled": False, "dry_run": False,
            "disabled_seats": [], "skipped_open_seats": [], "skipped_money_seats": [],
        }
        capped = dict(normal, candidates=6, cap_exceeded=True)
        cases = ((0, normal), (0, normal), (1, capped))  # success, no candidates, cap exceeded
        for code, payload in cases:
            with patch.object(actuator, "run", return_value=(code, payload)), \
                    patch.object(sys, "argv", [str(_ACTUATOR)]), patch("sys.stdout", new_callable=StringIO) as out:
                self.assertEqual(code, actuator.main())
            self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in out.getvalue().splitlines()))
        with patch.object(actuator, "run", side_effect=RuntimeError("read failed")), \
                patch.object(sys, "argv", [str(_ACTUATOR)]), patch("sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(1, actuator.main())
        self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in out.getvalue().splitlines()))

    def test_guarded_update_includes_id_and_enabled_predicate_and_rerun_is_noop(self) -> None:
        db = ActionDb(update_rowcounts=[0])
        disabled, skipped, skipped_money, cap_exceeded = actuator.execute_actions(
            db, [self.seat()], enabled=True, dry_run=False, max_disables=5)
        self.assertEqual([], disabled)
        self.assertEqual([], skipped)
        self.assertEqual([], skipped_money)
        self.assertFalse(cap_exceeded)
        self.assertEqual(1, len(db.updates))
        statement = db.updates[0][0]
        self.assertIn("id = :id", statement)
        self.assertIn("is_enabled = TRUE", statement)


if __name__ == "__main__":
    unittest.main()
