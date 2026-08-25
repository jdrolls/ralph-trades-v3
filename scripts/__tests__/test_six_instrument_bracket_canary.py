"""Hermetic contract tests for the isolated #1593 bracket canary."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_SCRIPT = Path(__file__).resolve().parents[1] / "six_instrument_bracket_canary.py"
_SPEC = importlib.util.spec_from_file_location("six_instrument_bracket_canary", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
canary = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = canary
_SPEC.loader.exec_module(canary)


@dataclass
class Position:
    account_name: str
    instrument: str
    net_pos: int
    avg_price: float = 0.0


@dataclass
class Result:
    status: str = "Sent"
    error: str | None = None
    entry_order_id: int = 101
    tp_order_id: int = 102
    sl_order_id: int = 103


@dataclass
class Follower:
    account: str
    on: bool = False


@dataclass
class CopierTab:
    master: str
    followers: list[Follower]


class FakeTrader:
    """Scripted strict-read broker double; it never talks to an external system."""

    def __init__(
        self,
        *,
        result: Result | None = None,
        protection_orders: list[dict] | None = None,
        fail_positions: bool = False,
        fail_orders: bool = False,
        mutate_follower: bool = False,
        natural_exit_after_polls: int = 2,
        cleanup_clear_after_polls: int = 1,
        extra_sim_after_cleanup_for: str | None = None,
    ) -> None:
        self.result = result or Result()
        self.protection_orders = protection_orders
        self.fail_positions = fail_positions
        self.fail_orders = fail_orders
        self.mutate_follower = mutate_follower
        self.natural_exit_after_polls = natural_exit_after_polls
        self.cleanup_clear_after_polls = cleanup_clear_after_polls
        self.extra_sim_after_cleanup_for = extra_sim_after_cleanup_for
        self.entered = False
        self.flattened = False
        self.current_symbol = "ES"
        self.position_polls = 0
        self.cleanup_polls = 0
        self.brackets: list[dict] = []
        self.flatten_calls: list[tuple[str, str]] = []
        self.position_calls: list[tuple[str | None, bool]] = []
        self.order_calls: list[tuple[str | None, bool]] = []

    async def place_bracket(self, **kwargs: object) -> Result:
        self.brackets.append(dict(kwargs))
        self.current_symbol = str(kwargs["instrument_id"]).split(".", 1)[0]
        self.entered = True
        self.flattened = False
        self.position_polls = 0
        self.cleanup_polls = 0
        return self.result

    async def flatten_position(self, account_name: str, instrument_id: str) -> bool:
        self.flatten_calls.append((account_name, instrument_id))
        self.flattened = True
        return True

    def _open(self) -> bool:
        return self.entered and not self.flattened and self.position_polls < self.natural_exit_after_polls

    async def get_positions(
        self, account_name: str | None = None, raise_on_degraded: bool = False,
    ) -> list[Position]:
        self.position_calls.append((account_name, raise_on_degraded))
        if self.fail_positions:
            raise RuntimeError("degraded positions")
        rows: list[Position] = []
        if self.entered and not self.flattened:
            self.position_polls += 1
            if self._open():
                rows.append(Position(canary.TEST_ACCOUNT, f"{self.current_symbol} 09-26", 1))
        if self.flattened:
            self.cleanup_polls += 1
            if self.cleanup_polls < self.cleanup_clear_after_polls:
                rows.append(Position(canary.TEST_ACCOUNT, f"{self.current_symbol} 09-26", 1))
            if self.extra_sim_after_cleanup_for == self.current_symbol:
                rows.append(Position(canary.TEST_ACCOUNT, "NQ 09-26", 1))
        if self.extra_sim_after_cleanup_for == self.current_symbol and not self._open():
            rows.append(Position(canary.TEST_ACCOUNT, "NQ 09-26", 1))
        if self.entered and self.mutate_follower:
            rows.append(Position("RealFollower", f"{self.current_symbol} 09-26", 1))
        return [row for row in rows if account_name is None or row.account_name == account_name]

    async def get_orders(
        self, account_name: str | None = None, raise_on_degraded: bool = False,
    ) -> list[dict]:
        self.order_calls.append((account_name, raise_on_degraded))
        if self.fail_orders:
            raise RuntimeError("degraded orders")
        if self.protection_orders is not None:
            rows = list(self.protection_orders)
        else:
            rows = [
                {"account": canary.TEST_ACCOUNT, "instrument": f"{self.current_symbol} 09-26", "orderType": "Stop Market", "orderId": "102"},
                {"account": canary.TEST_ACCOUNT, "instrument": f"{self.current_symbol} 09-26", "orderType": "Limit", "orderId": "103"},
            ]
        if not self._open() or self.flattened:
            rows = []
        return [row for row in rows if account_name is None or row["account"] == account_name]


def isolated_tabs() -> list[CopierTab]:
    return [CopierTab("UnrelatedMaster", [Follower("UnrelatedFollower", True)])]


def evidence_for(result: Result, symbol: str, _contract: str) -> object:
    now = datetime.now(timezone.utc)
    return canary.NtOrderEvidence(
        submission_id=str(result.entry_order_id),
        entry_order_id=str(result.entry_order_id),
        acceptance_at=now,
        fill_at=now + timedelta(milliseconds=250),
        fill_execution_id=f"fill-{symbol}",
    )


class BracketCanaryTests(unittest.TestCase):
    def test_dry_run_is_default_and_never_builds_a_trader(self) -> None:
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"), \
             patch.object(canary, "_build_trader", side_effect=AssertionError("must not build broker client")):
            code, report = canary.run()
        self.assertEqual(code, 0)
        self.assertTrue(report.dry_run)
        self.assertEqual([leg.symbol for leg in report.legs], list(canary.SYMBOL_SEQUENCE))
        self.assertTrue(all(leg.exit_mode == "dry_run" for leg in report.legs))

    def test_execute_fails_closed_without_submission_correlated_nt_evidence_seam(self) -> None:
        trader = FakeTrader()
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(execute=True, trader=trader, copier_tabs_reader=isolated_tabs)
        self.assertEqual(code, 1)
        self.assertEqual(trader.brackets, [])
        self.assertIn("cannot prove NT acceptance-to-fill", report.failure or "")

    def test_rejects_every_account_except_the_isolated_sim_account(self) -> None:
        with self.assertRaisesRegex(ValueError, "SimRalph-Test"):
            canary.run(account="RealFollower")

    def test_public_execute_path_has_no_partial_symbol_argument(self) -> None:
        with self.assertRaises(TypeError):
            canary.run(execute=True, symbols=("ES",))  # type: ignore[call-arg]

    def test_entry_path_uses_only_atomic_bracket_and_scoped_cleanup_apis(self) -> None:
        source = _SCRIPT.read_text()
        self.assertIn("trader.place_bracket(", source)
        self.assertIn("trader.flatten_position(TEST_ACCOUNT, instrument_id)", source)
        for forbidden in ("trader.place_order(", "trader.flatten_account(", "cancel_all_orders(", "send_webhook("):
            self.assertNotIn(forbidden, source)

    def test_executes_exact_dynamic_sequence_with_nt_correlated_lifecycle_evidence(self) -> None:
        trader = FakeTrader()
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=evidence_for, poll_seconds=0,
            )
        self.assertEqual(code, 0)
        self.assertEqual([call["instrument_id"] for call in trader.brackets], [
            f"{symbol}.v.0" for symbol in canary.SYMBOL_SEQUENCE
        ])
        self.assertTrue(all(call["quantity"] == 1 for call in trader.brackets))
        self.assertTrue(all(call["tp_ticks"] > 0 and call["sl_ticks"] > 0 for call in trader.brackets))
        self.assertTrue(all(leg.final_state == "flat" for leg in report.legs))
        self.assertTrue(all(leg.exit_mode == "natural_tp_sl_exit" for leg in report.legs))
        self.assertTrue(all(leg.accepted_at and leg.fill_observed_at for leg in report.legs))
        self.assertTrue(all(leg.entry_order_id and leg.fill_execution_id for leg in report.legs))
        self.assertTrue(all(leg.acceptance_to_fill_ms == 250 for leg in report.legs))
        self.assertTrue(all(leg.copier_isolated_before_dispatch for leg in report.legs))
        self.assertTrue(all(leg.follower_unchanged_after_entry and leg.follower_unchanged_after_cleanup for leg in report.legs))

    def test_unprovable_or_uncorrelated_nt_evidence_never_emits_a_passing_sla(self) -> None:
        trader = FakeTrader()
        bad = lambda _result, _symbol, _contract: None
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=bad, poll_seconds=0,
            )
        self.assertEqual(code, 1)
        self.assertIsNone(report.legs[0].acceptance_to_fill_ms)
        self.assertIn("cannot prove NT acceptance-to-fill", report.failure or "")

    def test_latency_above_two_seconds_fails_closed_from_nt_timestamps(self) -> None:
        trader = FakeTrader()

        def slow(result: Result, _symbol: str, _contract: str) -> object:
            now = datetime.now(timezone.utc)
            return canary.NtOrderEvidence(str(result.entry_order_id), str(result.entry_order_id), now, now + timedelta(seconds=2.001), "fill")

        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=slow, poll_seconds=0,
            )
        self.assertEqual(code, 1)
        self.assertIn("acceptance-to-fill exceeded", report.failure or "")

    def test_strict_position_or_order_read_failure_blocks_before_any_leg(self) -> None:
        for trader, expected in ((FakeTrader(fail_positions=True), "degraded positions"), (FakeTrader(fail_orders=True), "degraded orders")):
            with self.subTest(expected=expected), patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
                code, report = canary.run(
                    execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                    _nt_evidence_reader=evidence_for,
                )
            self.assertEqual(code, 1)
            self.assertEqual(trader.brackets, [])
            self.assertIn(expected, report.failure or "")

    def test_copier_schema_rejects_unknown_root_malformed_tab_and_empty_routes(self) -> None:
        fixtures = (
            "<Unknown />",
            "<Workspace><ApexCopierRootNode><Controls><account>SimRalph-Test</account></Controls></ApexCopierRootNode></Workspace>",
            "<Workspace />",
        )
        for xml in fixtures:
            with self.subTest(xml=xml), patch.object(canary.subprocess, "run", return_value=SimpleNamespace(stdout=xml)):
                with self.assertRaisesRegex(RuntimeError, "copier isolation"):
                    canary._read_copier_routes("unused")
        with self.assertRaisesRegex(RuntimeError, "copier isolation"):
            canary._assert_copier_isolated([])

    def test_copier_schema_rejects_hierarchy_controls_and_hidden_route_variants(self) -> None:
        fixtures = (
            # Arbitrary wrappers make the tree's relationship to the workspace unknown.
            "<Workspace><Nested><ApexCopierRootNode><Controls><account>SimOther</account>"
            "<instrument>ES 09-26</instrument></Controls><Account0><account>Other</account>"
            "<onoff>false</onoff></Account0></ApexCopierRootNode></Nested></Workspace>",
            # A duplicate Controls node can conceal which master applies to followers.
            "<Workspace><ApexCopierRootNode><Controls><account>SimOther</account>"
            "<instrument>ES 09-26</instrument></Controls><Controls><account>SimRalph-Test</account>"
            "<instrument>ES 09-26</instrument></Controls><Account0><account>Other</account>"
            "<onoff>false</onoff></Account0></ApexCopierRootNode></Workspace>",
            # Unknown child could wrap a route and hide an account relationship.
            "<Workspace><ApexCopierRootNode><Controls><account>SimOther</account>"
            "<instrument>ES 09-26</instrument></Controls><Hidden><account>SimRalph-Test</account>"
            "</Hidden><Account0><account>Other</account><onoff>false</onoff></Account0>"
            "</ApexCopierRootNode></Workspace>",
            # An unexpected wrapper around the sim account must never be ignored.
            "<Workspace><ApexCopierRootNode><Controls><account>SimOther</account>"
            "<instrument>ES 09-26</instrument></Controls><Account0><account>Other</account>"
            "<onoff>false</onoff></Account0><Routes><Account1><account>SimRalph-Test</account>"
            "<onoff>true</onoff></Account1></Routes></ApexCopierRootNode></Workspace>",
        )
        for xml in fixtures:
            with self.subTest(xml=xml), patch.object(canary.subprocess, "run", return_value=SimpleNamespace(stdout=xml)):
                with self.assertRaisesRegex(RuntimeError, "cannot prove copier isolation"):
                    canary._read_copier_routes("unused")

    def test_copier_schema_accepts_only_a_complete_direct_workspace_tab(self) -> None:
        xml = (
            "<Workspace><ApexCopierRootNode><Controls><account>SimOther</account>"
            "<instrument>ES 09-26</instrument></Controls><Account0><account>OtherFollower</account>"
            "<onoff>false</onoff></Account0></ApexCopierRootNode></Workspace>"
        )
        with patch.object(canary.subprocess, "run", return_value=SimpleNamespace(stdout=xml)):
            routes = canary._read_copier_routes("unused")
        self.assertEqual(routes[0].master, "SimOther")
        self.assertEqual(routes[0].followers[0].account, "OtherFollower")

    def test_copier_link_to_sim_account_blocks_dispatch(self) -> None:
        trader = FakeTrader()
        linked = lambda: [CopierTab(canary.TEST_ACCOUNT, [Follower("RealFollower", True)])]
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=linked,
                _nt_evidence_reader=evidence_for,
            )
        self.assertEqual(code, 1)
        self.assertEqual(trader.brackets, [])
        self.assertIn("copier isolation", report.failure or "")

    def test_rejected_and_unknown_brackets_fail_closed_with_scoped_cleanup(self) -> None:
        for status in ("Rejected", "Unknown"):
            with self.subTest(status=status):
                trader = FakeTrader(result=Result(status=status, error="broker outcome"))
                with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
                    code, report = canary.run(
                        execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                        _nt_evidence_reader=evidence_for,
                    )
                self.assertEqual(code, 1)
                self.assertEqual(len(trader.brackets), 1)
                self.assertEqual(trader.flatten_calls, [(canary.TEST_ACCOUNT, "ES.v.0")])
                self.assertIn(status, report.failure or "")

    def test_missing_protective_child_refuses_and_scoped_flattens(self) -> None:
        trader = FakeTrader(protection_orders=[
            {"account": canary.TEST_ACCOUNT, "instrument": "ES 09-26", "orderType": "Stop Market"},
        ])
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=evidence_for,
            )
        self.assertEqual(code, 1)
        self.assertIn("protective", report.failure or "")
        self.assertEqual(trader.flatten_calls, [(canary.TEST_ACCOUNT, "ES.v.0")])

    def test_delayed_scoped_cleanup_polls_to_entire_account_flatness(self) -> None:
        trader = FakeTrader(cleanup_clear_after_polls=3)
        report = canary.LegReport("ES", "ES.v.0", "ES 09-26", entry_order_id=101, tp_order_id=102, sl_order_id=103)
        deadline = asyncio.run(canary._deadline_after(0.1))
        cleaned = asyncio.run(canary._scoped_cleanup_until_clear(
            trader, "ES", "ES.v.0", deadline, 0, report,
        ))
        self.assertTrue(canary._sim_account_is_clear(cleaned))
        self.assertEqual(report.exit_mode, "timeout_scoped_flatten_position")
        self.assertEqual(report.final_state, "flat")
        self.assertGreaterEqual(trader.cleanup_polls, 3)
        self.assertEqual(trader.flatten_calls, [(canary.TEST_ACCOUNT, "ES.v.0")])
        self.assertTrue(all(strict for _, strict in trader.position_calls))
        self.assertTrue(all(strict for _, strict in trader.order_calls))

    def test_slow_scoped_cleanup_remains_loud_with_all_known_order_ids(self) -> None:
        trader = FakeTrader(cleanup_clear_after_polls=999)
        report = canary.LegReport("ES", "ES.v.0", "ES 09-26", entry_order_id=101, tp_order_id=102, sl_order_id=103)
        deadline = asyncio.run(canary._deadline_after(0))
        with self.assertRaisesRegex(RuntimeError, "entry_order_id=101.*tp_order_id=102.*sl_order_id=103"):
            asyncio.run(canary._scoped_cleanup_until_clear(
                trader, "ES", "ES.v.0", deadline, 0, report,
            ))
        self.assertEqual(report.final_state, "unverified")
        self.assertEqual(trader.flatten_calls, [(canary.TEST_ACCOUNT, "ES.v.0")])

    def test_non_target_sim_state_after_the_sixth_leg_fails_final_accountwide_check(self) -> None:
        trader = FakeTrader(extra_sim_after_cleanup_for="PL")
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=evidence_for, poll_seconds=0,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(trader.brackets), 6)
        self.assertEqual(report.legs[-1].symbol, "PL")
        self.assertIn("not flat", report.failure or "")

    def test_follower_mutation_and_first_failure_stop_the_sequence(self) -> None:
        trader = FakeTrader(mutate_follower=True)
        with patch.object(canary, "_resolve_contract", side_effect=lambda symbol: f"{symbol} 09-26"):
            code, report = canary.run(
                execute=True, trader=trader, copier_tabs_reader=isolated_tabs,
                _nt_evidence_reader=evidence_for,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(trader.brackets), 1)
        self.assertEqual(len(report.legs), 1)
        self.assertIn("follower changed", report.failure or "")


if __name__ == "__main__":
    unittest.main()
