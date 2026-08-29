#!/usr/bin/env python3
"""Hermetic direct ``unittest`` safety contract for issue #1593.

This file deliberately imports the script by path and supplies a statement
factory to its database adapter: neither pytest nor SQLAlchemy is required.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from decimal import Decimal
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).parents[1] / "six_instrument_bracket_canary.py"
spec = importlib.util.spec_from_file_location("six_instrument_bracket_canary", SCRIPT)
assert spec and spec.loader
canary = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = canary
spec.loader.exec_module(canary)
NOW = datetime(2026, 8, 29, tzinfo=timezone.utc)


def event(id, order_id, *, instrument="ES 09-26", kind="Market", action="Buy", qty=1,
          price=None, stop=None, oco="oco", account=canary.TEST_ACCOUNT, state="Accepted", at=NOW,
          order_name=None):
    return canary.NativeOrderEvent(id, order_id, account, instrument, action, qty, state, kind, oco, at, price, stop, at, order_name)


def fill(id, execution_id, order_id, *, instrument="ES 09-26", action="Buy", qty=1,
         at=NOW, price=5000.0, account=canary.TEST_ACCOUNT):
    return canary.NativeExecution(id, execution_id, order_id, account, instrument, action, qty, price, at)


def copier_xml(*, master="Live", follower="Follower", hidden=""):
    return f"<Root><ApexCopierRootNode><Controls><account>{master}</account><instrument>ES 09-26</instrument></Controls><Account1><account>{follower}</account><onoff>true</onoff></Account1></ApexCopierRootNode>{hidden}</Root>"


class Row:
    def __init__(self, **values): self._mapping = values


class Result:
    def __init__(self, rows): self.rows = rows
    def fetchall(self): return self.rows


class AdapterSession:
    def __init__(self, *, limit_price=None, stop_price=None, execution_price=5000.0):
        self.queries = []
        self.limit_price, self.stop_price, self.execution_price = limit_price, stop_price, execution_price
    def execute(self, statement, parameters):
        sql = str(statement); self.queries.append((sql, parameters))
        if "SELECT id, order_id" in sql:
            return Result([Row(id=2, order_id="entry", account=canary.TEST_ACCOUNT, instrument="ES 09-26", order_action="Buy", quantity=1, order_state="Accepted", order_type="Market", oco_id="", nt_time=NOW, limit_price=self.limit_price, stop_price=self.stop_price, received_at=NOW, order_name="marker")])
        if "SELECT id, execution_id" in sql:
            return Result([Row(id=3, execution_id="fill", order_id="entry", account=canary.TEST_ACCOUNT, instrument="ES 09-26", side="Long", quantity=1, price=self.execution_price, nt_time=NOW)])
        if "to_regclass" in sql: return Result([Row(present=None)])
        raise AssertionError(sql)


class SessionContext:
    def __init__(self, session):
        self.session = session
        self.entered_thread = None
        self.exited_thread = None
        self.closed = False
    def __enter__(self):
        self.entered_thread = threading.get_ident()
        return self.session
    def __exit__(self, exc_type, exc, traceback):
        self.exited_thread = threading.get_ident()
        self.closed = True
        return False


class FactorySession(AdapterSession):
    def __init__(self):
        super().__init__()
        self.execute_threads = []
    def execute(self, statement, parameters):
        self.execute_threads.append(threading.get_ident())
        return super().execute(statement, parameters)


class SessionContextFactory:
    def __init__(self): self.contexts = []
    def __call__(self):
        context = SessionContext(FactorySession())
        self.contexts.append(context)
        return context


class FakeLease:
    def assert_held(self): return None
    def release(self): return None


class FakeSource:
    def __init__(self, *, events=None, fills=None):
        self.marker = "simralph-canary-run-ES"
        self._events = events if events is not None else [event(2, "entry", order_name=self.marker), event(3, "tp", kind="Limit", action="Sell", price=5002.5), event(4, "sl", kind="Stop Market", action="Sell", stop=4997.5)]
        self._fills = fills if fills is not None else [fill(2, "entry-fill", "entry"), fill(5, "tp-fill", "tp", action="Sell")]
    def lifecycle_schema_present(self): return True
    def certifications(self, contract): return [canary.Certification(1, 9, contract, "pass", canary._now())]
    def tick_size(self, instrument_id): return .25
    def watermarks(self): return canary.Watermarks(1, 1)
    def events(self, watermark): return self._events
    def executions(self, watermark): return self._fills


class FakeTrader:
    def __init__(self, *, result=None, positions=None, orders=None, hang=False):
        self.result = result or SimpleNamespace(status="Sent", error=None)
        self.positions, self.orders, self.hang = positions or [], orders or [], hang
        self.flatten_calls = 0; self.flatten_strict_reads = []; self.place_calls = 0; self.bracket_requests = []
    async def get_positions(self, **kwargs): return self.positions
    async def get_orders(self, **kwargs): return self.orders
    async def place_bracket(self, **kwargs):
        self.place_calls += 1; self.bracket_requests.append(kwargs)
        if self.hang: await asyncio.Future()
        return self.result
    async def flatten_account(self, account, *, before_each_flatten=None, raise_on_degraded=False):
        assert account == canary.TEST_ACCOUNT
        if before_each_flatten is not None:
            before_each_flatten()
        self.flatten_strict_reads.append(raise_on_degraded)
        self.flatten_calls += 1; self.positions = []; self.orders = []
        return {"ok": True}
    async def cancel_all_orders(self, *args, **kwargs):
        raise AssertionError("global cancel API must never be used")


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.now = patch.object(canary, "_now", return_value=NOW)
        self.now.start()

    def tearDown(self):
        self.now.stop()

    # 1. Public dry-run/account/atomic-operation envelope.
    def test_01_fixed_six_leg_public_sequence(self): self.assertEqual(canary.SYMBOL_SEQUENCE, ("ES", "MNQ", "GC", "MCL", "ZN", "PL"))
    def test_02_public_account_must_be_literal(self):
        for account in ("simralph-test", "SimRalphTest", "Live"):
            with self.subTest(account=account), self.assertRaises(ValueError): canary.run(account=account)
    def test_03_dry_run_has_all_legs_and_no_dispatch(self):
        with patch.object(canary, "_resolve_contract", side_effect=lambda s: f"{s} 09-26"):
            code, report = canary.run(execute=False)
        self.assertEqual((code, report.dispatched, len(report.legs)), (0, 0, 6)); self.assertTrue(report.dry_run)
    def test_03b_full_six_leg_run_has_exact_order_quantity_and_receipts(self):
        class FullSource(FakeSource):
            root = "ES"
            def events(self, watermark):
                contract = f"{self.root} 09-26"
                return [event(2, "entry", instrument=contract, order_name=self.marker), event(3, "tp", instrument=contract, kind="Limit", action="Sell", price=5002.5), event(4, "sl", instrument=contract, kind="Stop Market", action="Sell", stop=4997.5)]
            def executions(self, watermark):
                contract = f"{self.root} 09-26"
                return [fill(2, "entry-fill", "entry", instrument=contract), fill(5, "tp-fill", "tp", instrument=contract, action="Sell")]
        source = FullSource()
        class FullTrader(FakeTrader):
            def __init__(self): super().__init__(); self.calls = []
            async def place_bracket(self, **kwargs):
                self.calls.append(kwargs); source.root = kwargs["instrument_id"].split(".", 1)[0]; source.marker = kwargs["order_id"]
                return await super().place_bracket(**kwargs)
        trader = FullTrader()
        with patch.object(canary, "_resolve_contract", side_effect=lambda s: f"{s} 09-26"), patch.object(canary, "_now", return_value=NOW):
            code, report = canary.run(execute=True, trader=trader, evidence_source=source, ownership_factory=lambda: FakeLease(), copier_reader=copier_xml, poll_seconds=.001)
        self.assertEqual((code, report.passed, report.natural_tp, report.final_test_position_count, report.final_test_working_order_count), (0, 6, 6, 0, 0))
        self.assertEqual([call["instrument_id"] for call in trader.calls], [f"{symbol}.v.0" for symbol in canary.SYMBOL_SEQUENCE])
        self.assertTrue(all(call["account_name"] == canary.TEST_ACCOUNT and call["action"] == "Buy" and call["quantity"] == 1 and call["tp_ticks"] == call["sl_ticks"] == 10 for call in trader.calls))
        self.assertEqual([call["order_id"] for call in trader.calls], [f"simralph-canary-{report.run_uuid}-{symbol}" for symbol in canary.SYMBOL_SEQUENCE])

    def test_04_maintenance_predicate_is_explicit_not_normal_gate(self):
        self.assertTrue(canary._maintenance_canary_eligible(canary.TEST_ACCOUNT)); self.assertFalse(canary._maintenance_canary_eligible("simralph-test"))
    def test_05_no_dispatch_when_schema_is_absent(self):
        class Absent(FakeSource):
            def lifecycle_schema_present(self): return False
        with patch.object(canary, "_resolve_contract", side_effect=lambda s: f"{s} 09-26"):
            code, report = canary.run(execute=True, evidence_source=Absent(), trader=FakeTrader(), ownership_factory=lambda: FakeLease(), copier_reader=copier_xml)
        self.assertEqual(code, 1); self.assertEqual(report.dispatched, 0); self.assertEqual(report.lifecycle_schema, "missing")

    # 2. Exact lifecycle contracts and receipts.
    def test_06_entry_requires_dispatch_watermark(self):
        with self.assertRaises(canary.CanaryFailure): canary._post_watermark_entry([event(2, "e", at=NOW-timedelta(seconds=1))], [fill(2, "x", "e")], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")
    def test_07_entry_requires_one_accepted_market_buy(self):
        for rows in ([], [event(2, "e"), event(3, "f")], [event(2, "e", action="Sell")]):
            with self.subTest(rows=rows), self.assertRaises(canary.CanaryFailure): canary._post_watermark_entry(rows, [], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")
    def test_07b_entry_requires_exact_native_order_name_marker(self):
        accepted = event(2, "entry", order_name="marker")
        self.assertEqual(
            canary._post_watermark_entry([accepted], [fill(2, "fill", "entry")], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")[0],
            accepted,
        )
        for name in (None, "external-marker"):
            with self.subTest(name=name), self.assertRaises(canary.CanaryFailure):
                canary._post_watermark_entry([event(2, "entry", order_name=name)], [fill(2, "fill", "entry")], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")

    def test_08_entry_fill_requires_exact_long_one_lot(self):
        with self.assertRaises(canary.CanaryFailure): canary._post_watermark_entry([event(2, "e", order_name="marker")], [fill(2, "x", "e", qty=2)], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")
    def test_09_entry_fill_rejects_blank_identity_and_early_time(self):
        for row in (fill(2, "", "e"), fill(2, "x", "e", at=NOW-timedelta(microseconds=1))):
            with self.subTest(row=row), self.assertRaises(canary.CanaryFailure): canary._post_watermark_entry([event(2, "e", order_name="marker")], [row], canary.Watermarks(1, 1), "ES 09-26", NOW, "marker")
    def test_10_acceptance_to_fill_is_bounded(self):
        self.assertEqual(canary._validate_time_pair(NOW, NOW + timedelta(seconds=2)), 2000)
        with self.assertRaises(canary.CanaryFailure): canary._validate_time_pair(NOW, NOW + timedelta(seconds=2.001))
    def test_11_protective_children_require_exact_topology(self):
        entry = fill(2, "x", "entry")
        tp, sl, topology = canary._protective_topology([event(3, "tp", kind="Limit", action="Sell", price=5002.5), event(4, "sl", kind="Stop Market", action="Sell", stop=4997.5)], canary.Watermarks(1, 1), "ES 09-26", entry, .25)
        self.assertEqual((tp.order_id, sl.order_id, topology["oco_id"]), ("tp", "sl", "oco"))
    def test_12_protective_children_reject_bad_state_or_oco(self):
        entry = fill(2, "x", "entry")
        bad = [event(3, "tp", kind="Limit", action="Sell", price=5002.5, state="Rejected"), event(4, "sl", kind="Stop Market", action="Sell", stop=4997.5, oco="other")]
        with self.assertRaises(canary.CanaryFailure): canary._protective_topology(bad, canary.Watermarks(1, 1), "ES 09-26", entry, .25)
    def test_13_natural_exit_requires_correct_contract_and_id(self):
        tp, sl = event(3, "tp", kind="Limit", action="Sell", price=5002.5), event(4, "sl", kind="Stop Market", action="Sell", stop=4997.5)
        with self.assertRaises(canary.CanaryFailure): canary._natural_exit([fill(5, "x", "tp", action="Sell", instrument="MNQ 09-26")], canary.Watermarks(1, 1), tp, sl, "ES 09-26", fill(2, "in", "entry"))
    def test_14_natural_tp_and_sl_are_distinguished(self):
        tp, sl = event(3, "tp", kind="Limit", action="Sell", price=5002.5), event(4, "sl", kind="Stop Market", action="Sell", stop=4997.5)
        self.assertEqual(canary._natural_exit([fill(5, "x", "tp", action="Sell")], canary.Watermarks(1, 1), tp, sl, "ES 09-26", fill(2, "in", "entry"))[0], "natural_tp")
        self.assertEqual(canary._natural_exit([fill(5, "x", "sl", action="Sell")], canary.Watermarks(1, 1), tp, sl, "ES 09-26", fill(2, "in", "entry"))[0], "natural_sl")
    def test_15_native_non_test_rows_always_fail(self):
        with self.assertRaises(canary.CanaryFailure): canary._assert_no_non_test_native_mutation([event(2, "x", account="Live-1")], [])
    def test_16_normalized_observed_test_account_is_reserved(self):
        snapshot = ([SimpleNamespace(account_name="simralph-test", net_pos=1)], [{"account": "SimRalphTest"}])
        self.assertEqual(canary._test_state(snapshot), (1, 1))
        class Malformed(FakeTrader):
            async def get_orders(self, **kwargs): return [{"bad": "missing account"}]
        with self.assertRaises(canary.CanaryFailure): asyncio.run(canary._strict_snapshot(Malformed()))

    # 3. Certifications, adapter and copier fences.
    def test_17_all_enabled_seats_must_pass_fresh_exact_contract(self):
        rows = [canary.Certification(1, 9, "ES 09-26", "pass", NOW), canary.Certification(2, 10, "ES 09-26", "pass", NOW)]
        self.assertEqual(len(canary._passing_certifications(rows, "ES 09-26", NOW)), 2)
    def test_18_certification_rejects_missing_stale_failed_duplicate(self):
        bad = ([], [canary.Certification(1, 9, "ES 09-26", "fail", NOW)], [canary.Certification(1, 9, "ES 09-26", "pass", NOW-timedelta(minutes=6))], [canary.Certification(1, 9, "ES 09-26", "pass", NOW), canary.Certification(2, 9, "ES 09-26", "pass", NOW)])
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(canary.CanaryFailure): canary._passing_certifications(rows, "ES 09-26", NOW)
    def test_19_adapter_uses_injected_statement_factory(self):
        session = AdapterSession(); adapter = canary.PostgresEvidence(session, text_factory=lambda sql: sql)
        self.assertEqual(adapter.events(canary.Watermarks(1, 1))[0].action, "Buy"); self.assertEqual(adapter.executions(canary.Watermarks(1, 1))[0].action, "Buy")
        self.assertIn("order_action", "\n".join(q for q, _ in session.queries)); self.assertIn("received_at", "\n".join(q for q, _ in session.queries)); self.assertIn("side", "\n".join(q for q, _ in session.queries))
    def test_19a_adapter_converts_numeric_prices_to_finite_floats(self):
        session = AdapterSession(limit_price=Decimal("80.20"), stop_price=Decimal("80.00"), execution_price=Decimal("80.10"))
        adapter = canary.PostgresEvidence(session, text_factory=lambda sql: sql)
        event_row, execution_row = adapter.events(canary.Watermarks(1, 1))[0], adapter.executions(canary.Watermarks(1, 1))[0]
        self.assertEqual((event_row.limit_price, event_row.stop_price, execution_row.price), (80.2, 80.0, 80.1))
        for value in (Decimal("NaN"), Decimal("Infinity"), None):
            with self.subTest(value=value), self.assertRaises(canary.CanaryFailure):
                canary.PostgresEvidence(AdapterSession(execution_price=value), text_factory=lambda sql: sql).executions(canary.Watermarks(1, 1))

    def test_19b_adapter_factory_mode_opens_and_closes_fresh_worker_contexts(self):
        factory = SessionContextFactory()
        adapter = canary.PostgresEvidence(session_context_factory=factory, text_factory=lambda sql: sql)
        events, executions = asyncio.run(canary._read_lifecycle(adapter, canary.Watermarks(1, 1)))
        self.assertEqual((events[0].order_id, executions[0].execution_id), ("entry", "fill"))
        self.assertEqual(len(factory.contexts), 2)
        self.assertIsNot(factory.contexts[0].session, factory.contexts[1].session)
        for context in factory.contexts:
            self.assertTrue(context.closed)
            self.assertEqual(context.entered_thread, context.exited_thread)
            self.assertEqual(context.session.execute_threads, [context.entered_thread])
            self.assertNotEqual(context.entered_thread, threading.get_ident())

    def test_19c_adapter_rejects_missing_or_ambiguous_session_ownership(self):
        with self.assertRaises(ValueError): canary.PostgresEvidence(text_factory=lambda sql: sql)
        with self.assertRaises(ValueError): canary.PostgresEvidence(AdapterSession(), session_context_factory=SessionContextFactory(), text_factory=lambda sql: sql)

    def test_20_adapter_schema_absence_is_explicit_no_dispatch(self): self.assertFalse(canary.PostgresEvidence(AdapterSession(), text_factory=lambda sql: sql).lifecycle_schema_present())
    def test_21_adapter_fails_closed_for_unknown_native_values(self):
        self.assertEqual(canary.PostgresEvidence._execution_action("Short"), "Sell")
        with self.assertRaises(canary.CanaryFailure): canary.PostgresEvidence._order_action("SellShort")
        with self.assertRaises(canary.CanaryFailure): canary.PostgresEvidence._execution_action("Flat")
    def test_22_copier_blocks_direct_normalized_master(self):
        with self.assertRaises(canary.CanaryFailure): canary._assert_copier_isolated(copier_xml(master="simralph-test"))
    def test_23_copier_blocks_direct_normalized_follower(self):
        with self.assertRaises(canary.CanaryFailure): canary._assert_copier_isolated(copier_xml(follower="SimRalphTest"))
    def test_24_copier_blocks_hidden_route_and_malformed_xml(self):
        with self.assertRaises(canary.CanaryFailure): canary._assert_copier_isolated(copier_xml(hidden="<Wrapper account='simralph_test'/>"))
        with self.assertRaises(canary.CanaryFailure): canary._assert_copier_isolated("<broken")

    # 4. Dispatch failure, containment, receipts, and deadline behavior.
    def test_25_success_receipts_native_ids_and_counter(self):
        report = canary.CanaryReport("run", "revision", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "_now", return_value=NOW):
            leg = asyncio.run(canary._execute_leg(FakeTrader(), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual((leg.entry_order_id, leg.exit_execution_id, report.natural_tp), ("entry", "tp-fill", 1))
    def test_26_rejected_submission_is_not_retried_and_is_contained(self):
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False); trader = FakeTrader(result=SimpleNamespace(status="Rejected", error="no"))
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(trader, FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(trader.place_calls, 1); self.assertEqual((report.forced_cleanup, len(report.legs)), (1, 1))
        self.assertEqual(trader.flatten_strict_reads, [True])
    def test_27_unknown_submission_is_contained(self):
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(FakeTrader(result=SimpleNamespace(status="Mystery", error=None)), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(report.legs[0].forced_cleanup, True)
    def test_28_timeout_submission_is_contained(self):
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "BROKER_CALL_TIMEOUT_SECONDS", .001), patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(FakeTrader(hang=True), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(report.forced_cleanup, 1); self.assertEqual(report.legs[0].deadline_seconds, canary.LEG_TIMEOUT_SECONDS)
    def test_29_cancelled_dispatch_runs_cleanup_then_reraises(self):
        class CancelTrader(FakeTrader):
            async def place_bracket(self, **kwargs): raise asyncio.CancelledError()
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(asyncio.CancelledError): asyncio.run(canary._execute_leg(CancelTrader(), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(report.forced_cleanup, 1); self.assertEqual(len(report.legs), 1)
    def test_29b_keyboard_interrupt_dispatch_runs_cleanup_then_reraises(self):
        class InterruptTrader(FakeTrader):
            async def place_bracket(self, **kwargs): raise KeyboardInterrupt()
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(KeyboardInterrupt):
            asyncio.run(canary._execute_leg(InterruptTrader(), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(report.forced_cleanup, 1)
        self.assertEqual(len(report.legs), 1)

    def test_30_delayed_acceptance_with_exposure_reflattens(self):
        trader = FakeTrader(result=SimpleNamespace(status="Rejected", error="no"))
        class Delayed(FakeSource):
            def events(self, watermark):
                trader.positions = [SimpleNamespace(account_name=canary.TEST_ACCOUNT, net_pos=1)]
                return [event(2, "entry")]
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", .01), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(trader, Delayed(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertGreaterEqual(trader.flatten_calls, 2)
    def test_30b_containment_sweeps_off_target_test_exposure_without_global_cancel(self):
        trader = FakeTrader(result=SimpleNamespace(status="Rejected", error="no"))
        class OffTargetExposure(FakeSource):
            def events(self, watermark):
                trader.positions = [SimpleNamespace(account_name=canary.TEST_ACCOUNT, net_pos=1, instrument="MNQ 09-26")]
                return [event(2, "entry", order_name="wrong-marker")]
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", .01), self.assertRaises(canary.CanaryFailure):
            asyncio.run(canary._execute_leg(trader, OffTargetExposure(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertGreaterEqual(trader.flatten_calls, 2)
        self.assertEqual((trader.positions, trader.orders), ([], []))

    def test_31_final_cleanup_receipts_numeric_counts(self):
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(FakeTrader(result=SimpleNamespace(status="Rejected", error="x")), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual((report.final_test_position_count, report.final_test_working_order_count), (0, 0)); self.assertIn("settled", report.legs[0].cleanup_detail)
    def test_32_copier_mutation_after_dispatch_is_terminal(self):
        calls = iter((copier_xml(), copier_xml(hidden="<X>simralph-test</X>")))
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(FakeTrader(), FakeSource(), FakeLease(), "ES", "ES 09-26", lambda: next(calls), report, .001))
        self.assertEqual(len(report.legs), 1)
    def test_33_non_test_snapshot_mutation_is_terminal(self):
        class MutatingTrader(FakeTrader):
            reads = 0
            async def get_positions(self, **kwargs):
                self.reads += 1
                return [] if self.reads == 1 else [SimpleNamespace(account_name="Live", net_pos=1)]
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(MutatingTrader(), FakeSource(), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertEqual(report.dispatched, 1)
    def test_34_native_non_test_after_watermark_is_terminal(self):
        report = canary.CanaryReport("r", "v", canary.TEST_ACCOUNT, False)
        with patch.object(canary, "QUIESCENCE_SECONDS", 0), self.assertRaises(canary.CanaryFailure): asyncio.run(canary._execute_leg(FakeTrader(), FakeSource(events=[event(2, "bad", account="Live")]), FakeLease(), "ES", "ES 09-26", copier_xml, report, .001))
        self.assertGreaterEqual(report.non_test_mutation_count, 1)
    def test_34b_run_stops_before_next_symbol_after_failed_leg(self):
        class Unsafe(FakeSource):
            def events(self, watermark): return [event(2, "live", account="Live")]
        trader = FakeTrader()
        with patch.object(canary, "_resolve_contract", side_effect=lambda s: f"{s} 09-26"), patch.object(canary, "QUIESCENCE_SECONDS", 0):
            code, report = canary.run(execute=True, trader=trader, evidence_source=Unsafe(), ownership_factory=lambda: FakeLease(), copier_reader=copier_xml, poll_seconds=.001)
        self.assertEqual((code, trader.place_calls, len(report.legs)), (1, 1, 1))

    def test_35_dirty_revision_cannot_be_clean_sha(self):
        with patch("subprocess.run") as run:
            run.side_effect = [SimpleNamespace(stdout="a" * 40), SimpleNamespace(stdout=" M scripts/x.py\n")]
            value = canary._source_revision()
        self.assertRegex(value, r"^git:a{40}\+dirty:sha256:[0-9a-f]{64}$")
    def test_36_clean_revision_or_hash_is_receipted(self): self.assertRegex(canary._source_revision(), r"^(git:[0-9a-f]{40}(\+dirty:sha256:[0-9a-f]{64})?|sha256:[0-9a-f]{64})$")


if __name__ == "__main__": unittest.main()
