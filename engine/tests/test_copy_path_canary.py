"""Database-free regression tests for the #1268 copy-path canary.

Every acceptance criterion that can be proven without touching a real broker is
proven here. The live-order path is exercised through fakes so the flatten-and-
verify contract — the most dangerous code in the script — is tested on the
exception and timeout branches, not just the happy path.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import unittest
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timezone
from pathlib import Path

_CANARY = Path(__file__).resolve().parents[2] / "scripts" / "copy_path_canary.py"
_SPEC = importlib.util.spec_from_file_location("copy_path_canary", _CANARY)
assert _SPEC is not None and _SPEC.loader is not None
canary = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = canary
_SPEC.loader.exec_module(canary)
# Keep the DB layer dependency-free: fakes inspect the generated SQL directly.
canary._text = lambda sql: sql


def _pair(leader: str, follower: str, sim_account_id: int = 1) -> object:
    return canary.Pair(leader, follower, "goat", sim_account_id)


_PAIRS = [
    _pair("SimCT-Bulenox-2", "BX-M103090050562", 34),
    _pair("SimCT-Goat-2", "GFTEEODJONATHAN28127", 67),
    _pair("SimCT-Goat-3", "GFTEEODJONATHAN10653", 71),
    _pair("SimCT-Tradeify-1", "TDFYSL50820595056", 24),
    _pair("SimCT-Tradeify-2", "TDFYSL50762429131", 25),
]


class FakeRow:
    def __init__(self, **values: object) -> None:
        self._mapping = values


class FakeResult:
    def __init__(self, rows: list[FakeRow] | None = None) -> None:
        self.rows = rows or []

    def fetchall(self) -> list[FakeRow]:
        return self.rows

    def fetchone(self) -> FakeRow | None:
        return self.rows[0] if self.rows else None


class FillDb:
    """Serves fill counts and webhook-netting queries by account, not SQL literals."""

    def __init__(
        self, leader_fills: int, mirror_fills: int, *, net: int = 1,
        unknown_sides: int = 0, netting_fills: int = 2,
        leader_fill_sequence: list[int] | None = None,
    ) -> None:
        self.leader_fills = leader_fills
        self.mirror_fills = mirror_fills
        self.net = net
        self.unknown_sides = unknown_sides
        # Non-zero by default: the netting cross-check only proves flat when the
        # window actually CONTAINS fills that sum to zero (#1427).
        self.netting_fills = netting_fills
        self.leader_fill_sequence = list(leader_fill_sequence or [])
        self.queries: list[str] = []
        self.leader = _PAIRS[1].leader
        self.follower = _PAIRS[1].follower

    def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        self.queries.append(sql)
        if "FROM nt_executions" not in sql:
            raise AssertionError(f"unexpected SQL: {sql}")
        if "unknown_sides" in sql or "AS net" in sql:
            return FakeResult([FakeRow(
                net=self.net, fills=self.netting_fills, unknown_sides=self.unknown_sides,
            )])
        account = params["account"]
        if account == self.leader:
            fills = (
                self.leader_fill_sequence.pop(0)
                if self.leader_fill_sequence else self.leader_fills
            )
        elif account == self.follower:
            fills = self.mirror_fills
        else:
            raise AssertionError(f"unexpected account: {account}")
        return FakeResult([FakeRow(fills=fills)])


class FakePosition:
    def __init__(self, instrument: str, net_pos: int) -> None:
        self.instrument = instrument
        self.net_pos = net_pos


class FakeOrderResult:
    def __init__(self, error: str | None = None) -> None:
        self.error = error


class FakeTrader:
    """Records order/flatten traffic and serves scripted position reads."""

    def __init__(
        self, *, entry_error: str | None = None,
        open_after_flatten: set[str] | None = None,
        raise_on_place: bool = False,
    ) -> None:
        self.entry_error = entry_error
        self.open_after_flatten = set(open_after_flatten or ())
        self.raise_on_place = raise_on_place
        self.orders: list[tuple[str, str]] = []
        self.flattens: list[tuple[str, str]] = []

    async def place_order(self, *, account_name: str, instrument_id: str, **_: object) -> FakeOrderResult:
        self.orders.append((account_name, instrument_id))
        if self.raise_on_place:
            raise RuntimeError("webhook exploded")
        return FakeOrderResult(self.entry_error)

    async def flatten_position(self, account_name: str, instrument_id: str) -> bool:
        self.flattens.append((account_name, instrument_id))
        self.open_after_flatten.discard(account_name)
        return True

    async def get_positions(self, account_name: str, raise_on_degraded: bool = False) -> list[FakePosition]:
        assert raise_on_degraded, "flat verification MUST fail closed on a degraded read"
        if account_name in self.open_after_flatten:
            return [FakePosition("MES SEP26", 1)]
        return []


class StubbornTrader(FakeTrader):
    """A follower position that no flatten can clear — the SYSTEM-CRITICAL case."""

    async def flatten_position(self, account_name: str, instrument_id: str) -> bool:
        self.flattens.append((account_name, instrument_id))
        return True


class SettlingTrader(FakeTrader):
    """Reports an open leader position for one sweep, then its settled state."""

    def __init__(self) -> None:
        super().__init__()
        self.leader_reads = 0

    async def get_positions(self, account_name: str, raise_on_degraded: bool = False) -> list[FakePosition]:
        assert raise_on_degraded
        if account_name == _PAIRS[1].leader:
            self.leader_reads += 1
            if self.leader_reads == 1:
                return [FakePosition("MES SEP26", 1)]
        return []


class DegradedTrader(FakeTrader):
    async def get_positions(self, account_name: str, raise_on_degraded: bool = False) -> list[FakePosition]:
        assert raise_on_degraded
        raise RuntimeError("degraded positions response")


class RotationTests(unittest.TestCase):
    def test_same_date_selects_same_pair(self) -> None:
        day = date(2026, 7, 27)
        first = canary.select_pair_for_date(_PAIRS, day)
        second = canary.select_pair_for_date(list(reversed(_PAIRS)), day)
        self.assertEqual(first, second)

    def test_rotation_covers_every_pair_in_five_sessions(self) -> None:
        selected = {
            canary.select_pair_for_date(_PAIRS, date(2026, 7, 27 + offset)).leader
            for offset in range(len(_PAIRS))
        }
        self.assertEqual(selected, {p.leader for p in _PAIRS})

    def test_consecutive_days_do_not_repeat(self) -> None:
        a = canary.select_pair_for_date(_PAIRS, date(2026, 7, 27))
        b = canary.select_pair_for_date(_PAIRS, date(2026, 7, 28))
        self.assertNotEqual(a.leader, b.leader)

    def test_empty_pair_set_raises(self) -> None:
        with self.assertRaises(ValueError):
            canary.select_pair_for_date([], date(2026, 7, 27))


class HoldFloorTests(unittest.TestCase):
    def test_below_floor_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            canary.resolve_hold_seconds(canary.HOLD_FLOOR_SECONDS - 1)
        self.assertIn("floor", str(ctx.exception))

    def test_floor_itself_is_accepted(self) -> None:
        self.assertEqual(
            canary.resolve_hold_seconds(canary.HOLD_FLOOR_SECONDS), canary.HOLD_FLOOR_SECONDS
        )

    def test_zero_and_negative_rejected(self) -> None:
        for value in (0, -1, 1):
            with self.assertRaises(ValueError):
                canary.resolve_hold_seconds(value)

    def test_default_is_at_or_above_floor(self) -> None:
        self.assertGreaterEqual(canary.resolve_hold_seconds(None), canary.HOLD_FLOOR_SECONDS)

    def test_main_rejects_sub_floor_hold_without_placing_orders(self) -> None:
        code, outcome = canary.run(
            instrument="MES", hold_seconds=30, leader_wait_seconds=30,
            mirror_wait_seconds=60, margin_seconds=120, dry_run=False, enabled=True,
        )
        self.assertEqual(code, 1)
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertEqual(outcome.orders_placed, 0)


class InstrumentDisjointTests(unittest.TestCase):
    def test_refuses_when_instrument_is_live_traded(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            canary.assert_instrument_disjoint("MNQ", ["MNQ", "NQ", "YM", "ZF", "ZN", "ZT"])
        self.assertIn("MNQ", str(ctx.exception))

    def test_allows_disjoint_instrument(self) -> None:
        canary.assert_instrument_disjoint("MES", ["MNQ", "NQ", "YM", "ZF", "ZN", "ZT"])

    def test_newly_added_colliding_seat_causes_refusal(self) -> None:
        """A seat rotating onto MES must break the canary, not be ignored."""
        live = ["MNQ", "NQ", "YM", "ZF", "ZN", "ZT"]
        canary.assert_instrument_disjoint("MES", live)
        with self.assertRaises(ValueError):
            canary.assert_instrument_disjoint("MES", live + ["MES"])

    def test_match_is_case_and_whitespace_insensitive(self) -> None:
        with self.assertRaises(ValueError):
            canary.assert_instrument_disjoint("mes", [" MES "])


class DeadlineTests(unittest.TestCase):
    def test_fits_when_early_enough(self) -> None:
        now = datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(canary.fits_completion_deadline(now, 150, 120))

    def test_skips_when_it_would_finish_after_open(self) -> None:
        # 13:27:00 + 150s hold + 120s margin = 13:31:30, past the 13:30 open.
        now = datetime(2026, 7, 27, 13, 27, tzinfo=timezone.utc)
        self.assertFalse(canary.fits_completion_deadline(now, 150, 120))

    def test_boundary_exactly_at_deadline_fits(self) -> None:
        # 13:25:30 + 270s lands exactly on 13:30:00.
        now = datetime(2026, 7, 27, 13, 25, 30, tzinfo=timezone.utc)
        self.assertTrue(canary.fits_completion_deadline(now, 150, 120))

    def test_one_second_past_boundary_does_not_fit(self) -> None:
        now = datetime(2026, 7, 27, 13, 25, 31, tzinfo=timezone.utc)
        self.assertFalse(canary.fits_completion_deadline(now, 150, 120))

    def test_naive_timestamp_treated_as_utc(self) -> None:
        self.assertTrue(canary.fits_completion_deadline(datetime(2026, 7, 27, 12, 0), 150, 120))


class VerdictTests(unittest.TestCase):
    def test_no_leader_fill_is_layer1_never_no_mirror(self) -> None:
        verdict = canary.classify_verdict(leader_fills=0, mirror_fills=0)
        self.assertEqual(verdict, canary.VERDICT_LAYER1)
        self.assertNotEqual(verdict, canary.VERDICT_FAIL_NO_MIRROR)

    def test_leader_filled_without_mirror_is_no_mirror(self) -> None:
        self.assertEqual(
            canary.classify_verdict(leader_fills=1, mirror_fills=0), canary.VERDICT_FAIL_NO_MIRROR
        )

    def test_leader_and_mirror_is_pass(self) -> None:
        self.assertEqual(canary.classify_verdict(leader_fills=1, mirror_fills=1), canary.VERDICT_PASS)


class DatabaseFillTests(unittest.TestCase):
    def test_leader_count_is_null_safe_and_subtractive_for_incident_classes(self) -> None:
        db = FillDb(leader_fills=2, mirror_fills=0)
        fills = canary.count_fills(
            db, _PAIRS[1].leader, canary.LEADER_EXCLUDED_CLASSIFICATIONS, "MES",
            datetime.now(timezone.utc),
        )
        self.assertEqual(fills, 2)  # pre_session_test and NULL are both webhook rows to count.
        sql = db.queries[-1]
        self.assertIn("classification IS NULL OR classification NOT IN ('mirror')", sql)
        self.assertNotIn("matched_order", sql)

    def test_mirror_count_has_no_classification_predicate_when_nothing_is_excluded(self) -> None:
        db = FillDb(leader_fills=0, mirror_fills=1)
        fills = canary.count_fills(
            db, _PAIRS[1].follower, canary.MIRROR_EXCLUDED_CLASSIFICATIONS, "MES",
            datetime.now(timezone.utc),
        )
        self.assertEqual(fills, 1)
        sql = db.queries[-1]
        self.assertNotIn("classification", sql)
        self.assertIn("WHERE account = :account\n           AND UPPER", sql)

    def test_single_quote_in_excluded_literal_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            canary.count_fills(FillDb(0, 0), _PAIRS[1].leader, ("bad'value",), "MES", datetime.now(timezone.utc))

    def test_netting_unknown_side_is_none(self) -> None:
        db = FillDb(0, 0, net=0, unknown_sides=1)
        self.assertIsNone(canary.net_fill_position(db, _PAIRS[1].leader, "MES", datetime.now(timezone.utc)))

    def test_netting_with_zero_fill_rows_is_none_not_flat(self) -> None:
        """Absence of fills is absence of evidence, never proof of flat.

        A follower whose position poll says OPEN while its webhook rows have not
        landed yet sums to net=0 over an EMPTY window. Returning 0 here would let
        the cross-check rescue it and silently bypass the SYSTEM-CRITICAL page.
        """
        db = FillDb(0, 0, net=0, netting_fills=0)
        self.assertIsNone(canary.net_fill_position(db, _PAIRS[1].leader, "MES", datetime.now(timezone.utc)))

    def test_netting_with_fills_summing_to_zero_is_zero(self) -> None:
        """The incident's own shape: Long+Short in-window, net 0 — usable proof."""
        db = FillDb(0, 0, net=0, netting_fills=2)
        self.assertEqual(
            canary.net_fill_position(db, _PAIRS[1].leader, "MES", datetime.now(timezone.utc)), 0,
        )


class ExecutionTests(unittest.TestCase):
    """End-to-end round-trip behaviour against fakes (no broker, no DB)."""

    def _execute(self, db: object, trader: object, hold: int = canary.HOLD_FLOOR_SECONDS) -> object:
        original_verify_flat = canary._verify_flat

        async def immediate_verify(*args: object, **kwargs: object) -> list[str]:
            kwargs["settle_seconds"] = 0
            return await original_verify_flat(*args[:3], **kwargs)

        with patch.object(canary, "_verify_flat", side_effect=immediate_verify):
            return asyncio.run(canary.execute_canary(
                db, trader, _PAIRS[1], "MES.v.0", "MES",
                hold_seconds=0,  # elapsed already exceeds 0 → no real sleep in tests
                leader_wait_seconds=0, mirror_wait_seconds=0,
                now_utc=datetime.now(timezone.utc),
            ))

    def test_1243_shape_leader_filled_follower_silent(self) -> None:
        """The exact #1243 fixture: master fills, follower never mirrors."""
        trader = FakeTrader()
        outcome = self._execute(FillDb(leader_fills=1, mirror_fills=0), trader)
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_NO_MIRROR)
        self.assertTrue(outcome.flat_verified)

    def test_healthy_path_is_pass(self) -> None:
        outcome = self._execute(FillDb(leader_fills=1, mirror_fills=1), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_PASS)
        self.assertTrue(outcome.flat_verified)

    def test_no_leader_fill_reports_layer1_not_copier_failure(self) -> None:
        outcome = self._execute(FillDb(leader_fills=0, mirror_fills=0), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_LAYER1)
        self.assertNotEqual(outcome.verdict, canary.VERDICT_FAIL_NO_MIRROR)

    def test_flattens_on_layer1_path(self) -> None:
        trader = FakeTrader()
        self._execute(FillDb(leader_fills=0, mirror_fills=0), trader)
        self.assertIn(("SimCT-Goat-2", "MES.v.0"), trader.flattens)

    def test_flattens_on_exception_path(self) -> None:
        trader = FakeTrader(raise_on_place=True)
        outcome = self._execute(FillDb(leader_fills=0, mirror_fills=0), trader)
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertIn(("SimCT-Goat-2", "MES.v.0"), trader.flattens)
        self.assertTrue(outcome.flat_verified)

    def test_rejected_entry_is_error_and_flattens(self) -> None:
        trader = FakeTrader(entry_error="account not found")
        outcome = self._execute(FillDb(leader_fills=0, mirror_fills=0), trader)
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertTrue(trader.flattens)

    def test_follower_left_open_falls_back_to_direct_flatten(self) -> None:
        trader = FakeTrader(open_after_flatten={"GFTEEODJONATHAN28127"})
        outcome = self._execute(FillDb(leader_fills=1, mirror_fills=1), trader)
        self.assertTrue(outcome.flat_verified)
        self.assertIn(("GFTEEODJONATHAN28127", "MES.v.0"), trader.flattens)

    def test_unflattenable_position_is_reported_not_swallowed(self) -> None:
        trader = StubbornTrader(open_after_flatten={"GFTEEODJONATHAN28127"})
        with patch.object(canary, "_verify_flat", new=AsyncMock(return_value=[_PAIRS[1].follower])):
            outcome = self._execute(FillDb(leader_fills=1, mirror_fills=1), trader)
        self.assertFalse(outcome.flat_verified)
        self.assertIn("NOT FLAT", outcome.reason)

    def test_unflattenable_position_pages_system_critical(self) -> None:
        trader = StubbornTrader(open_after_flatten={"GFTEEODJONATHAN28127"})
        with patch.object(canary, "_verify_flat", new=AsyncMock(return_value=[_PAIRS[1].follower])):
            outcome = self._execute(FillDb(leader_fills=1, mirror_fills=1), trader)
        lines = canary._output_lines(outcome, include_json=False)
        self.assertTrue(any("SYSTEM-CRITICAL" in line for line in lines), lines)

    def test_settle_poll_waits_for_a_second_flat_sweep(self) -> None:
        trader = SettlingTrader()
        flat, _, _ = asyncio.run(canary._flatten_and_verify(
            trader, _PAIRS[1], "MES.v.0", "MES", settle_seconds=0.01,
        ))
        self.assertTrue(flat)
        self.assertGreaterEqual(trader.leader_reads, 2)

    def test_netting_rescues_stale_position_poll(self) -> None:
        trader = StubbornTrader(open_after_flatten={_PAIRS[1].follower})
        db = FillDb(1, 1, net=0)
        with patch.object(canary, "_verify_flat", new=AsyncMock(return_value=[_PAIRS[1].follower])):
            flat, note, _ = asyncio.run(canary._flatten_and_verify(
                trader, _PAIRS[1], "MES.v.0", "MES", db, datetime.now(timezone.utc),
            ))
        self.assertTrue(flat)
        self.assertIn("flat by nt_executions netting (net=0)", note)

    def test_unknown_side_netting_keeps_system_critical(self) -> None:
        trader = StubbornTrader(open_after_flatten={_PAIRS[1].follower})
        db = FillDb(1, 1, net=0, unknown_sides=1)
        with patch.object(canary, "_verify_flat", new=AsyncMock(return_value=[_PAIRS[1].follower])):
            flat, _, _ = asyncio.run(canary._flatten_and_verify(
                trader, _PAIRS[1], "MES.v.0", "MES", db, datetime.now(timezone.utc),
            ))
        self.assertFalse(flat)

    def test_empty_netting_window_keeps_system_critical(self) -> None:
        """The fail-open case: poll says OPEN, and the webhook window is EMPTY.

        Zero rows sum to net=0. If that counted as proof, a follower holding a
        real position whose fills had not yet landed would be rescued as flat and
        the SYSTEM-CRITICAL page suppressed — the exact inversion of this
        cross-check's purpose.
        """
        trader = StubbornTrader(open_after_flatten={_PAIRS[1].follower})
        db = FillDb(1, 1, net=0, netting_fills=0)
        with patch.object(canary, "_verify_flat", new=AsyncMock(return_value=[_PAIRS[1].follower])):
            flat, reason, _ = asyncio.run(canary._flatten_and_verify(
                trader, _PAIRS[1], "MES.v.0", "MES", db, datetime.now(timezone.utc),
            ))
        self.assertFalse(flat)
        self.assertIn("NOT FLAT", reason)
        self.assertNotIn("flat by nt_executions netting", reason)

    def test_orders_placed_includes_entry_and_all_flatten_attempts(self) -> None:
        leader_only = self._execute(FillDb(1, 1), FakeTrader())
        self.assertEqual(leader_only.orders_placed, 2)
        follower_direct = self._execute(
            FillDb(1, 1), FakeTrader(open_after_flatten={_PAIRS[1].follower}),
        )
        self.assertEqual(follower_direct.orders_placed, 3)

    def test_lagged_leader_recheck_is_warning_not_layer1_alarm(self) -> None:
        outcome = self._execute(
            FillDb(0, 0, leader_fill_sequence=[0, 1]), FakeTrader(),
        )
        self.assertEqual(outcome.verdict, canary.VERDICT_LAYER1_UNOBSERVED)
        self.assertEqual(outcome.leader_fills, 1)
        text = "\n".join(canary._output_lines(outcome, include_json=False))
        self.assertIn("⚠️ WARNING: copy-path-canary", text)
        self.assertNotIn("🚨 ALARM:", text)
        self.assertNotIn("🚨 SYSTEM-CRITICAL:", text)

    def test_leader_absent_after_recheck_is_layer1_alarm(self) -> None:
        outcome = self._execute(FillDb(0, 0, leader_fill_sequence=[0, 0]), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_LAYER1)
        self.assertIn("🚨 ALARM:", "\n".join(canary._output_lines(outcome, include_json=False)))

    def test_degraded_flat_read_propagates(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "degraded positions response"):
            asyncio.run(canary._verify_flat(DegradedTrader(), [_PAIRS[1].leader], "MES", 0))

    def test_run_returns_zero_for_flat_lag_warning_only(self) -> None:
        class DbContext:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *_: object) -> None:
                return None

        warning = canary.CanaryOutcome(
            canary.VERDICT_LAYER1_UNOBSERVED, "detection lag", _PAIRS[1], "MES",
            leader_fills=1, flat_verified=True, orders_placed=2,
        )
        with patch.object(canary, "_get_db", return_value=DbContext()), \
             patch.object(canary, "load_live_instruments", return_value=[]), \
             patch.object(canary, "load_pairs", return_value=[_PAIRS[1]]), \
             patch.object(canary, "follower_is_active", return_value=True), \
             patch.object(canary, "has_open_canary_position", return_value=False), \
             patch.object(canary, "fits_completion_deadline", return_value=True), \
             patch.object(canary, "_build_and_execute", new=AsyncMock(return_value=warning)):
            code, _ = canary.run(
                instrument="MES", hold_seconds=canary.HOLD_FLOOR_SECONDS,
                leader_wait_seconds=1, mirror_wait_seconds=1, margin_seconds=1,
                dry_run=False, enabled=True,
            )
        self.assertEqual(code, 0)


class BaseSymbolTests(unittest.TestCase):
    def test_strips_nt_contract_month(self) -> None:
        self.assertEqual(canary.base_symbol("MES SEP26"), "MES")

    def test_bare_symbol_passes_through(self) -> None:
        self.assertEqual(canary.base_symbol("mes"), "MES")


class OutputTests(unittest.TestCase):
    def test_summary_always_emitted(self) -> None:
        outcome = canary.CanaryOutcome(canary.VERDICT_SKIP, "kill switch off")
        lines = canary._output_lines(outcome, include_json=False)
        self.assertTrue(any(line.startswith("SUMMARY: ") for line in lines))

    def test_no_mirror_emits_alarm(self) -> None:
        outcome = canary.CanaryOutcome(
            canary.VERDICT_FAIL_NO_MIRROR, "copy path broken", _PAIRS[0], "MES",
            leader_fills=1, flat_verified=True,
        )
        lines = canary._output_lines(outcome, include_json=False)
        self.assertTrue(any("FAIL_NO_MIRROR" in line and "ALARM" in line for line in lines))

    def test_layer1_alarm_is_distinct_from_copier_alarm(self) -> None:
        outcome = canary.CanaryOutcome(
            canary.VERDICT_LAYER1, "leader never filled", _PAIRS[0], "MES", flat_verified=True,
        )
        text = "\n".join(canary._output_lines(outcome, include_json=False))
        self.assertIn("LAYER-1", text)
        self.assertNotIn("FAIL_NO_MIRROR", text)

    def test_json_payload_is_serialisable(self) -> None:
        import json
        outcome = canary.CanaryOutcome(canary.VERDICT_PASS, "ok", _PAIRS[0], "MES")
        payload = json.loads(canary._output_lines(outcome, include_json=True)[-1])
        self.assertEqual(payload["verdict"], canary.VERDICT_PASS)


if __name__ == "__main__":
    unittest.main()
