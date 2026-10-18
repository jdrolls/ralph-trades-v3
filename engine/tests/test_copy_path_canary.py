"""Database-free regression tests for the #1268 copy-path canary.

Every acceptance criterion that can be proven without touching a real broker is
proven here. The live-order path is exercised through fakes so the flatten-and-
verify contract — the most dangerous code in the script — is tested on the
exception and timeout branches, not just the happy path.
"""

from __future__ import annotations

import asyncio
import contextlib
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


def _pair(leader: str, follower: str, sim_account_id: int = 1, instrument: str = "MES") -> object:
    return canary.Pair(leader, follower, "goat", sim_account_id, instrument, 5.0, 1.25, 2.0)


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
        leader_receipt: tuple[float, float, float] = (1, 1, 1.0),
        mirror_receipt: tuple[float, float, float] = (1, 1, 1.0),
        leader_account: str | None = None, follower_account: str | None = None,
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
        self.leader = leader_account or _PAIRS[1].leader
        self.follower = follower_account or _PAIRS[1].follower
        self.receipts = {self.leader: leader_receipt, self.follower: mirror_receipt}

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
        if "cash_flow_points" in sql:
            entry, exit_qty, cash_flow = self.receipts[account]
            return FakeResult([FakeRow(
                entry_quantity=entry, exit_quantity=exit_qty,
                cash_flow_points=cash_flow, fills=2, invalid_fills=0,
            )])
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


@contextlib.contextmanager
def all_patches(patches: list):
    """Enter a list of patchers as one context manager."""
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield


class LeaseDb:
    """Records the ownership-lease traffic #1538 added, in order.

    Doubles as the `_get_db()` context manager so `run()` can be exercised
    end-to-end. Anything that is not lease SQL is answered generically, which
    keeps this usable for the run-level tests that patch out the DB helpers.
    """

    def __init__(self, *, fail_on_insert: bool = False) -> None:
        self.fail_on_insert = fail_on_insert
        self.events: list[tuple[str, dict]] = []
        self.commits = 0

    # -- context manager -------------------------------------------------
    def __enter__(self) -> "LeaseDb":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    # -- session ---------------------------------------------------------
    def execute(self, statement: object, params: dict | None = None) -> FakeResult:
        sql = " ".join(str(statement).split())
        params = dict(params or {})
        if "INSERT INTO copy_path_canary_leases" in sql:
            if self.fail_on_insert:
                raise RuntimeError("lease insert refused (simulated)")
            self.events.append(("acquire", params))
            return FakeResult()
        if "UPDATE copy_path_canary_leases" in sql:
            self.events.append(("release", params))
            return FakeResult()
        self.events.append(("other", params))
        return FakeResult()

    def commit(self) -> None:
        self.commits += 1
        self.events.append(("commit", {}))

    # -- helpers ---------------------------------------------------------
    @property
    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events if kind != "commit"]

    def last(self, kind: str) -> dict:
        for seen, params in reversed(self.events):
            if seen == kind:
                return params
        raise AssertionError(f"no {kind} event recorded: {self.events!r}")


class FakePosition:
    def __init__(self, instrument: str, net_pos: int) -> None:
        self.instrument = instrument
        self.net_pos = net_pos


class FakeOrderResult:
    def __init__(self, error: str | None = None) -> None:
        self.error = error


class ClosedClient:
    """Records client closes so guard tests can prove the trader was torn down."""

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


class GuardTrader:
    """Broker read-back for the #1875 recovery guards (leader AND follower legs).

    `positions`/`orders`/`raise_on_*` script the LEADER leg (the common case);
    `by_account` overrides any leg per account name with a `_leg()` tuple, so a
    leader-clear / follower-open state is scriptable — the shape that must
    refuse (#1875).
    """

    def __init__(
        self, *, positions: list | None = None, orders: list | None = None,
        raise_on_positions: Exception | None = None,
        raise_on_orders: Exception | None = None,
        by_account: dict | None = None,
    ) -> None:
        self.default = _leg(positions, orders, raise_on_positions, raise_on_orders)
        self.by_account = dict(by_account or {})
        self.client = ClosedClient()
        self.reads: list[tuple[str, str]] = []

    def _leg_for(self, account_name: str) -> tuple:
        return self.by_account.get(account_name, self.default)

    async def get_positions(self, account_name: str, raise_on_degraded: bool = False) -> list:
        assert raise_on_degraded, "broker position guard MUST fail closed on a degraded read"
        self.reads.append(("positions", account_name))
        positions, _, raise_exc, _ = self._leg_for(account_name)
        if raise_exc:
            raise raise_exc
        return positions

    async def get_orders(self, account_name: str, raise_on_degraded: bool = False) -> list:
        assert raise_on_degraded, "broker order guard MUST fail closed on a degraded read"
        self.reads.append(("orders", account_name))
        _, orders, _, raise_exc = self._leg_for(account_name)
        if raise_exc:
            raise raise_exc
        return orders


def _leg(
    positions: list | None = None, orders: list | None = None,
    raise_positions: Exception | None = None, raise_orders: Exception | None = None,
) -> tuple:
    return (list(positions or []), list(orders or []), raise_positions, raise_orders)


class GuardDb:
    """Context-manager DB scripting the #1875 recovery-guard EXISTS answers.

    The recovery guards read live_positions (open rows on the leader identity),
    live_orders (in-flight rows on the sim account) and live_strategies
    (mid-signal durable proxy); every other statement gets a no-row result,
    mirroring LeaseDb's generality for run-level tests.
    """

    def __init__(
        self, *, open_position: bool = False, working_orders: bool = False,
        mid_signal: object = None,
    ) -> None:
        self.open_position = open_position
        self.working_orders = working_orders
        self.mid_signal = mid_signal
        self.queries: list[str] = []
        self.params: list[dict] = []
        self.commits = 0

    def __enter__(self) -> "GuardDb":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1

    def execute(self, statement: object, params: dict | None = None) -> FakeResult:
        sql = " ".join(str(statement).split())
        self.queries.append(sql)
        self.params.append(dict(params or {}))
        if "FROM live_orders" in sql:
            return FakeResult([FakeRow(has_working=self.working_orders)])
        if "last_signal_time" in sql:
            if self.mid_signal is None:
                return FakeResult([])  # no strategy signalled inside the window
            return FakeResult([FakeRow(last_signal_time=self.mid_signal)])
        return FakeResult([FakeRow(has_open=self.open_position)])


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


class CopierRouteTests(unittest.TestCase):
    XML = """<Workspace>
<ApexCopierRootNode><Controls><account>SimCT-Tradeify-3</account><instrument>M2K SEP26</instrument></Controls><Account0><account>TDFYSL50948981871</account><onoff>true</onoff></Account0></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Tradeify-1</account><instrument>MNQ SEP26</instrument></Controls><Account0><account>TDFYSL50762429131</account><onoff>false</onoff></Account0><Account1><account>TDFYSL50820595056</account><onoff>true</onoff></Account1><Account2><account>TDFYSL50948981871</account><onoff>false</onoff></Account2></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Tradeify-2</account><instrument>GC AUG26</instrument></Controls><Account0><account>TDFYSL50762429131</account><onoff>true</onoff></Account0><Account1><account>SimRalph-131</account><onoff>false</onoff></Account1></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Bulenox-2</account><instrument>MNQ SEP26</instrument></Controls><Account0><account>SimCT-Bulenox-1</account><onoff>false</onoff></Account0><Account1><account>SimCT-Bulenox-2</account><onoff>false</onoff></Account1><Account2><account>SimCT-Bulenox-3</account><onoff>false</onoff></Account2><Account3><account>BX-M103090050562</account><onoff>true</onoff></Account3><Account4><account>BX103090-06</account><onoff>false</onoff></Account4></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Bulenox-1</account><instrument>MYM SEP26</instrument></Controls><Account0><account>BX-M103090050562</account><onoff>false</onoff></Account0><Account1><account>BX103090-06</account><onoff>false</onoff></Account1><Account2><account>BX-M103090070163</account><onoff>true</onoff></Account2></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Apex-1</account><instrument>NQ SEP26</instrument></Controls><Account0><account>APEX2573690000058</account><onoff>true</onoff></Account0></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Apex-2</account><instrument>PL OCT26</instrument></Controls><Account0><account>SimCT-Apex-1</account><onoff>false</onoff></Account0><Account1><account>SimCT-Apex-2</account><onoff>false</onoff></Account1><Account2><account>SimCT-Apex3</account><onoff>false</onoff></Account2><Account3><account>APEX2573690000058</account><onoff>false</onoff></Account3><Account4><account>APEX2573690000059</account><onoff>true</onoff></Account4></ApexCopierRootNode>
<ApexCopierRootNode><Controls><account>SimCT-Apex3</account><instrument>NQ SEP26</instrument></Controls><Account0><account>SimCT-Apex-1</account><onoff>false</onoff></Account0><Account1><account>SimCT-Apex-2</account><onoff>false</onoff></Account1><Account2><account>SimCT-Apex3</account><onoff>false</onoff></Account2><Account3><account>APEX2573690000058</account><onoff>false</onoff></Account3><Account4><account>APEX2573690000059</account><onoff>false</onoff></Account4><Account5><account>APEX2573690000060</account><onoff>true</onoff></Account5></ApexCopierRootNode>
</Workspace>"""

    def test_real_fleet_routes_and_has_no_mes_tab(self) -> None:
        tabs = canary.parse_copier_tabs(self.XML)
        cases = [
            ("SimCT-Bulenox-1", "BX-M103090070163", "MYM", canary.ROUTE_ARMED),
            ("SimCT-Bulenox-1", "BX-M103090070163", "MES", canary.ROUTE_NO_TAB),
            ("SimCT-Bulenox-1", "BX-M103090050562", "MYM", canary.ROUTE_FOLLOWER_OFF),
            ("SimCT-Apex3", "APEX2573690000060", "NQ", canary.ROUTE_ARMED),
            ("SimCT-Apex-3", "APEX2573690000060", "NQ", canary.ROUTE_ARMED),
        ]
        for master, follower, symbol, expected in cases:
            self.assertEqual(canary.copier_route_status(tabs, master, follower, symbol)[0], expected)
        self.assertFalse(any(canary.symbol_root_from_copier_instrument(tab.instrument) == "MES" for tab in tabs))

    def _mgc_tab(self, instrument: str = "MGC 12-26") -> list[object]:
        return canary.parse_copier_tabs(f"""<Workspace>
          <ApexCopierRootNode>
            <Controls><account>SimCT-MGC-1</account><instrument>{instrument}</instrument></Controls>
            <Account0><account>MGC-Follower</account><onoff>true</onoff></Account0>
          </ApexCopierRootNode>
        </Workspace>""")

    def test_equivalent_contract_formats_arm_the_route(self) -> None:
        status, _ = canary.copier_route_status(
            self._mgc_tab(), "SimCT-MGC-1", "MGC-Follower", "MGC", "MGC DEC26",
        )

        self.assertEqual(status, canary.ROUTE_ARMED)

    def test_different_or_root_only_contract_refuses_the_route(self) -> None:
        for recent_contract in ("MGC FEB27", "MGC"):
            with self.subTest(recent_contract=recent_contract):
                status, _ = canary.copier_route_status(
                    self._mgc_tab(), "SimCT-MGC-1", "MGC-Follower", "MGC", recent_contract,
                )
                self.assertEqual(status, canary.ROUTE_NO_TAB)

    def test_identical_invalid_numeric_or_malformed_contract_refuses_the_route(self) -> None:
        for contract in (
            "MGC 00-26", "MGC 13-26", "MGC 1-226", "MGC 12--26", "MGC 12-2²",
            "MGC ²²-26", "MGC 12-26 EXTRA",
        ):
            with self.subTest(contract=contract):
                status, _ = canary.copier_route_status(
                    self._mgc_tab(contract), "SimCT-MGC-1", "MGC-Follower", "MGC", contract,
                )
                self.assertEqual(status, canary.ROUTE_NO_TAB)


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

    def test_1502_two_contract_source_with_one_mirror_exit_fails_parity(self) -> None:
        """Exact 2026-08-24 recurrence: flat later, but one of two exits is absent."""
        leader = canary.RoundTripReceipt(2, 2, -590.0, 3)
        mirror = canary.RoundTripReceipt(2, 1, -280.0, 2)
        ok, reason = canary.assess_roundtrip_parity(leader, mirror, 2, 40.0)
        self.assertFalse(ok)
        self.assertIn("mirror entry/exit=2/1", reason)

    def test_complete_roundtrip_within_configured_slippage_is_parity(self) -> None:
        leader = canary.RoundTripReceipt(1, 1, -30.0, 2)
        mirror = canary.RoundTripReceipt(1, 1, -40.0, 2)
        ok, _ = canary.assess_roundtrip_parity(leader, mirror, 1, 20.0)
        self.assertTrue(ok)

    def test_complete_quantities_with_excess_pnl_divergence_fail_parity(self) -> None:
        leader = canary.RoundTripReceipt(1, 1, -590.0, 2)
        mirror = canary.RoundTripReceipt(1, 1, -280.0, 2)
        ok, reason = canary.assess_roundtrip_parity(leader, mirror, 1, 80.0)
        self.assertFalse(ok)
        self.assertIn("$310.00 exceeds", reason)

    def test_direct_follower_flatten_cannot_prove_copier_exit(self) -> None:
        receipt = canary.RoundTripReceipt(1, 1, -30.0, 2)
        ok, reason = canary.assess_roundtrip_parity(
            receipt, receipt, 1, 20.0, direct_follower_flatten=True,
        )
        self.assertFalse(ok)
        self.assertIn("flatten the follower directly", reason)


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

    def _execute(
        self, db: object, trader: object, hold: int = canary.HOLD_FLOOR_SECONDS,
        *, pair: object | None = None, instrument_id: str = "MES.v.0", symbol: str = "MES",
    ) -> object:
        return asyncio.run(self._execute_async(
            db, trader, hold, pair=pair, instrument_id=instrument_id, symbol=symbol,
        ))

    async def _execute_async(
        self, db: object, trader: object, hold: int = canary.HOLD_FLOOR_SECONDS,
        *, pair: object | None = None, instrument_id: str = "MES.v.0", symbol: str = "MES",
    ) -> object:
        original_verify_flat = canary._verify_flat

        async def immediate_verify(*args: object, **kwargs: object) -> list[str]:
            kwargs["settle_seconds"] = 0
            return await original_verify_flat(*args[:3], **kwargs)

        with patch.object(canary, "_verify_flat", side_effect=immediate_verify):
            return await canary.execute_canary(
                db, trader, pair or _PAIRS[1], instrument_id, symbol,
                hold_seconds=0,  # elapsed already exceeds 0 → no real sleep in tests
                leader_wait_seconds=0, mirror_wait_seconds=0,
                now_utc=datetime.now(timezone.utc),
            )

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
        self.assertTrue(outcome.parity_verified)
        self.assertEqual(outcome.mirror_exit_quantity, 1)

    def test_1502_incomplete_mirror_exit_fails_real_execution_path(self) -> None:
        """The canary must reject the recurrence even when both brokers read flat."""
        receipts = (
            canary.RoundTripReceipt(2, 2, -590.0, 3),
            canary.RoundTripReceipt(2, 1, -280.0, 2),
        )
        with patch.object(
            canary, "_poll_for_roundtrip_receipts",
            new=AsyncMock(return_value=receipts),
        ):
            outcome = self._execute(FillDb(1, 1), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_PARITY)
        self.assertTrue(outcome.flat_verified)
        self.assertFalse(outcome.parity_verified)
        self.assertIn("mirror entry/exit=2/1", outcome.reason)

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
        DbContext = LeaseDb

        warning = canary.CanaryOutcome(
            canary.VERDICT_LAYER1_UNOBSERVED, "detection lag", _PAIRS[1], "MES",
            leader_fills=1, flat_verified=True, orders_placed=2,
        )
        with patch.object(canary, "_get_db", return_value=DbContext()), \
             patch.object(canary, "load_pairs", return_value=[_PAIRS[1]]), \
             patch.object(canary, "read_copier_tabs", return_value=[]), \
             patch.object(canary, "latest_contract_for", return_value=None), \
             patch.object(canary, "copier_route_status", return_value=(canary.ROUTE_ARMED, "armed")), \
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


class PairAndRunTests(unittest.TestCase):
    def test_load_pairs_normalizes_one_pair_per_instrument(self) -> None:
        class Db:
            def execute(self, statement: object) -> FakeResult:
                self.sql = str(statement)
                return FakeResult([
                    FakeRow(leader="SimCT-Bulenox-1", follower="BX-M103090070163", firm="Bulenox", sim_account_id=1, instrument="MYM", point_value=0.5, tick_value=0.5, slippage_pessimistic_ticks=2),
                    FakeRow(leader="SimCT-Bulenox-1", follower="BX-M103090070163", firm="Bulenox", sim_account_id=1, instrument="MYM.v.0", point_value=0.5, tick_value=0.5, slippage_pessimistic_ticks=2),
                ])
        db = Db()
        pairs = canary.load_pairs(db)
        self.assertEqual([pair.instrument_root for pair in pairs], ["MYM", "MYM"])
        self.assertIn("JOIN winners", db.sql)
        self.assertIn("JOIN instruments", db.sql)

    def test_same_leader_instrument_routes_sort_deterministically(self) -> None:
        pairs = [_pair("leader", "follower", instrument="MYM"), _pair("leader", "follower", instrument="NQ")]
        self.assertEqual(
            canary.select_pair_for_date(pairs, date(2026, 8, 4)),
            canary.select_pair_for_date(list(reversed(pairs)), date(2026, 8, 4)),
        )

    def test_run_resolves_mym_seat_not_old_mes_default(self) -> None:
        class DbContext:
            def __enter__(self) -> object: return self
            def __exit__(self, *_: object) -> None: return None
        pair = _pair("SimCT-Bulenox-1", "BX-M103090070163", instrument="MYM")
        with patch.object(canary, "_get_db", return_value=DbContext()), \
             patch.object(canary, "load_pairs", return_value=[pair]), \
             patch.object(canary, "read_copier_tabs", return_value=[]), \
             patch.object(canary, "latest_contract_for", return_value=None), \
             patch.object(canary, "copier_route_status", return_value=(canary.ROUTE_ARMED, "armed")), \
             patch.object(canary, "follower_is_active", return_value=True), \
             patch.object(canary, "has_open_canary_position", return_value=False), \
             patch.object(canary, "fits_completion_deadline", return_value=True):
            _, outcome = canary.run(instrument=None, hold_seconds=120, leader_wait_seconds=1,
                mirror_wait_seconds=1, margin_seconds=1, dry_run=True, enabled=False)
        self.assertEqual(outcome.instrument, "MYM")
        self.assertNotEqual(outcome.instrument, "MES")

    def test_unarmed_and_unverifiable_routes_skip_without_orders(self) -> None:
        class DbContext:
            def __enter__(self) -> object: return self
            def __exit__(self, *_: object) -> None: return None
        pair = _pair("leader", "follower")
        common = dict(return_value=DbContext())
        with patch.object(canary, "_get_db", **common), patch.object(canary, "load_pairs", return_value=[pair]), \
             patch.object(canary, "read_copier_tabs", return_value=[]), \
             patch.object(canary, "latest_contract_for", return_value=None), \
             patch.object(canary, "copier_route_status", return_value=(canary.ROUTE_NO_TAB, "no tab")):
            _, outcome = canary.run(instrument=None, hold_seconds=120, leader_wait_seconds=1, mirror_wait_seconds=1, margin_seconds=1, dry_run=False, enabled=True)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP_NO_ROUTE)
        self.assertEqual(outcome.orders_placed, 0)
        with patch.object(canary, "_get_db", **common), patch.object(canary, "load_pairs", return_value=[pair]), \
             patch.object(canary, "read_copier_tabs", side_effect=RuntimeError("ssh down")):
            _, outcome = canary.run(instrument=None, hold_seconds=120, leader_wait_seconds=1, mirror_wait_seconds=1, margin_seconds=1, dry_run=False, enabled=True)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP_ROUTE_UNKNOWN)
        self.assertEqual(outcome.orders_placed, 0)


class BaseSymbolTests(unittest.TestCase):
    def test_strips_nt_contract_month(self) -> None:
        self.assertEqual(canary.base_symbol("MES SEP26"), "MES")

    def test_bare_symbol_passes_through(self) -> None:
        self.assertEqual(canary.base_symbol("mes"), "MES")


class TaggingTests(unittest.TestCase):
    def test_tags_bounded_rows_and_refuses_excess(self) -> None:
        class Result(FakeResult):
            rowcount = 2
        class Db:
            def __init__(self, count: int) -> None: self.count, self.sql = count, []
            def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
                self.sql.append(str(statement))
                if "SELECT COUNT" in str(statement): return FakeResult([FakeRow(fills=self.count)])
                return Result()
        now = datetime.now(timezone.utc)
        db = Db(2)
        self.assertEqual(canary.tag_canary_mirror_fills(db, "follower", "MES", now, now, 4), (2, ""))
        self.assertEqual(sum("UPDATE" in query for query in db.sql), 1)
        zero = Db(0)
        self.assertEqual(canary.tag_canary_mirror_fills(zero, "follower", "MES", now, now, 4), (0, ""))
        self.assertEqual(sum("UPDATE" in query for query in zero.sql), 0)
        excess = Db(5)
        tagged, note = canary.tag_canary_mirror_fills(excess, "follower", "MES", now, now, 4)
        self.assertEqual(tagged, 0)
        self.assertTrue(note)
        self.assertEqual(sum("UPDATE" in query for query in excess.sql), 0)

    def test_tagging_only_claims_rows_this_canary_could_own(self) -> None:
        """The predicate must be narrow enough that a real fill cannot be re-stamped.

        Mis-stamping a live mirror fill would hide it from the money-path audit —
        strictly worse than the contamination tagging exists to prevent.
        """
        class Db:
            def __init__(self) -> None: self.sql, self.params = [], []
            def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
                self.sql.append(str(statement))
                self.params.append(params)
                return FakeResult([FakeRow(fills=0)])
        db = Db()
        started = datetime(2026, 8, 4, 12, 45, tzinfo=timezone.utc)
        ended = datetime(2026, 8, 4, 12, 48, tzinfo=timezone.utc)
        canary.tag_canary_mirror_fills(db, "BX-M103090070163", "MYM", started, ended, 4)
        sql = db.sql[0]
        for clause in ("account = :follower", "nt_time >= :since", "nt_time <= :until"):
            self.assertIn(clause, sql)
        # Anything the reconciler owns other than a plain mirror is off limits.
        self.assertIn("classification IS NULL OR classification IN", sql)
        for foreign in ("matched_order", "matched_position", "pre_session_test"):
            self.assertNotIn(f"'{foreign}'", sql)
        # Account and symbol are bound, never interpolated.
        self.assertEqual(db.params[0]["follower"], "BX-M103090070163")
        self.assertNotIn("BX-M103090070163", sql)

    def test_tagging_failure_never_changes_the_copier_verdict(self) -> None:
        class Db:
            def execute(self, *_: object, **__: object) -> FakeResult:
                raise RuntimeError("connection reset")
        outcome = canary.CanaryOutcome(
            canary.VERDICT_PASS, "mirror observed", _pair("l", "f"), "MYM",
            leader_fills=1, mirror_fills=1, flat_verified=True, orders_placed=2,
        )
        tagged = canary._tag_outcome(
            Db(), _pair("l", "f"), "MYM", datetime.now(timezone.utc), outcome,
        )
        self.assertEqual(tagged.verdict, canary.VERDICT_PASS)
        self.assertTrue(tagged.flat_verified)
        self.assertEqual(tagged.mirror_fills_tagged, 0)
        self.assertIn("connection reset", tagged.tagging_note)


class ReviewHardeningTests(unittest.TestCase):
    """Guards added from the PR #1436 adversarial review."""

    class _DbContext:
        def __enter__(self) -> object: return self
        def __exit__(self, *_: object) -> None: return None

    def _run(self, **kwargs: object) -> tuple[int, object]:
        defaults = dict(
            instrument=None, hold_seconds=120, leader_wait_seconds=1,
            mirror_wait_seconds=1, margin_seconds=1, dry_run=False, enabled=True,
        )
        defaults.update(kwargs)
        return canary.run(**defaults)

    def test_skip_route_check_cannot_place_real_orders(self) -> None:
        """A testing flag must not become a production bypass of the last guard.

        With assert_instrument_disjoint deleted, the copier route check is the ONLY
        thing standing between rotation and a live order. --skip-route-check reaching
        execution would hand that away to anyone who types it.
        """
        trader = FakeTrader()
        with patch.object(canary, "_get_db", return_value=self._DbContext()), \
             patch.object(canary, "load_pairs", return_value=[_PAIRS[1]]), \
             patch.object(canary, "_build_trader", return_value=trader):
            code, outcome = self._run(skip_route_check=True)
        self.assertEqual(code, 1)
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertIn("--skip-route-check", outcome.reason)
        self.assertEqual(trader.orders, [], "refusal must precede any order")

    def test_skip_route_check_still_works_for_dry_runs(self) -> None:
        with patch.object(canary, "_get_db", return_value=self._DbContext()), \
             patch.object(canary, "load_pairs", return_value=[_PAIRS[1]]), \
             patch.object(canary, "follower_is_active", return_value=True), \
             patch.object(canary, "has_open_canary_position", return_value=False), \
             patch.object(canary, "fits_completion_deadline", return_value=True):
            code, outcome = self._run(skip_route_check=True, dry_run=True, enabled=False)
        self.assertEqual(code, 0)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP)

    def test_contract_month_aliases_arm_but_month_drift_and_invalid_contracts_do_not(self) -> None:
        tabs = canary.parse_copier_tabs(CopierRouteTests.XML)
        route = (tabs, "SimCT-Bulenox-1", "BX-M103090070163", "MYM")

        self.assertEqual(
            canary.copier_route_status(*route, "MYM 09-26")[0],
            canary.ROUTE_ARMED,
        )
        for observed in ("MYM DEC26", "MYM invalid"):
            self.assertEqual(
                canary.copier_route_status(*route, observed)[0],
                canary.ROUTE_NO_TAB,
            )

    def test_contract_month_drift_is_not_a_copier_failure(self) -> None:
        """A tab pinned to a rolled-off month routes nothing.

        Without this the canary places a real order and pages FAIL_NO_MIRROR —
        blaming the copy path for contract drift, the exact misattribution #1428
        exists to remove.
        """
        tabs = canary.parse_copier_tabs(CopierRouteTests.XML)
        status, detail = canary.copier_route_status(
            tabs, "SimCT-Bulenox-1", "BX-M103090070163", "MYM", "MYM JUN26",
        )
        self.assertEqual(status, canary.ROUTE_NO_TAB)
        self.assertIn("drift", detail)
        # The month the master actually trades still arms, whitespace-insensitively.
        for observed in ("MYM SEP26", "  MYM   SEP26 "):
            self.assertEqual(
                canary.copier_route_status(
                    tabs, "SimCT-Bulenox-1", "BX-M103090070163", "MYM", observed,
                )[0],
                canary.ROUTE_ARMED,
            )
        # No observed contract is not a drift claim — a first-ever probe must run.
        self.assertEqual(
            canary.copier_route_status(
                tabs, "SimCT-Bulenox-1", "BX-M103090070163", "MYM", None,
            )[0],
            canary.ROUTE_ARMED,
        )

    def test_tagging_refuses_when_the_follower_has_a_second_armed_master(self) -> None:
        outcome = canary.CanaryOutcome(
            canary.VERDICT_PASS, "ok", _PAIRS[1], "MNQ", leader_fills=2, orders_placed=2,
        )
        guarded = canary._tag_outcome(
            object(), _PAIRS[1], "MNQ", datetime.now(timezone.utc), outcome,
            tag_guard="not tagged: 2 armed masters",
        )
        self.assertEqual(guarded.mirror_fills_tagged, 0)
        self.assertIn("2 armed masters", guarded.tagging_note)

    def test_tagging_is_skipped_when_no_order_was_placed(self) -> None:
        """Nothing of ours is in the window, so anything there belongs to someone else."""
        class ExplodingDb:
            def execute(self, *_: object, **__: object) -> object:
                raise AssertionError("must not query when no order was placed")
        outcome = canary.CanaryOutcome(canary.VERDICT_SKIP, "gated", _PAIRS[1], "MNQ")
        same = canary._tag_outcome(
            ExplodingDb(), _PAIRS[1], "MNQ", datetime.now(timezone.utc), outcome,
        )
        self.assertEqual(same, outcome)

    def test_tagging_cap_allows_the_round_trip_pair_and_no_more(self) -> None:
        """#1538: the cap is TWO legs per observed leader fill — entry and exit.

        The pre-#1538 cap was one leg per observed leader fill, and the leader
        count is sampled at entry-poll time (so it is 1 by construction). Every
        completed round trip therefore produced two follower rows against a cap
        of one and refused to tag ANY of them — logged as "refused to tag 2
        follower rows ... expected <= 1" on 2026-08-05, -06, -07 and -10.

        The bound still exists and is still hard: it is 2x, not unbounded, and
        `_MAX_TAGGABLE_MIRROR_FILLS` remains the absolute ceiling.
        """
        seen: list[int] = []

        def spy(_db, _follower, _symbol, _since, _until, max_rows):
            seen.append(max_rows)
            return 0, ""

        outcome = canary.CanaryOutcome(
            canary.VERDICT_PASS, "ok", _PAIRS[1], "MNQ", leader_fills=1, orders_placed=2,
        )
        with patch.object(canary, "tag_canary_mirror_fills", spy):
            canary._tag_outcome(object(), _PAIRS[1], "MNQ", datetime.now(timezone.utc), outcome)
        self.assertEqual(seen, [2])
        self.assertLessEqual(seen[0], canary._MAX_TAGGABLE_MIRROR_FILLS)

    def test_tagging_cap_stays_bounded_by_the_absolute_ceiling(self) -> None:
        """A high leader count cannot buy unbounded re-classification."""
        seen: list[int] = []

        def spy(_db, _follower, _symbol, _since, _until, max_rows):
            seen.append(max_rows)
            return 0, ""

        outcome = canary.CanaryOutcome(
            canary.VERDICT_PASS, "ok", _PAIRS[1], "MNQ", leader_fills=50, orders_placed=2,
        )
        with patch.object(canary, "tag_canary_mirror_fills", spy):
            canary._tag_outcome(object(), _PAIRS[1], "MNQ", datetime.now(timezone.utc), outcome)
        self.assertEqual(seen, [canary._MAX_TAGGABLE_MIRROR_FILLS])


class OutputTests(unittest.TestCase):
    def test_summary_always_emitted(self) -> None:
        outcome = canary.CanaryOutcome(canary.VERDICT_SKIP, "kill switch off")
        lines = canary._output_lines(outcome, include_json=False)
        self.assertTrue(any(line.startswith("SUMMARY: ") for line in lines))

    def test_tagging_note_is_warning_and_summary_reports_count(self) -> None:
        outcome = canary.CanaryOutcome(canary.VERDICT_PASS, "ok", mirror_fills_tagged=2, tagging_note="db unavailable")
        text = "\n".join(canary._output_lines(outcome, include_json=False))
        self.assertIn("COULD NOT TAG MIRROR FILLS", text)
        self.assertIn("mirror_fills_tagged=2", text)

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


class CanaryLeaseTests(unittest.TestCase):
    """#1538 — the ownership lease the canary and the reconciler now share."""

    def _run_kwargs(self, **overrides: object) -> dict:
        kwargs = dict(
            instrument="GC", hold_seconds=canary.HOLD_FLOOR_SECONDS,
            leader_wait_seconds=1, mirror_wait_seconds=1, margin_seconds=1,
            dry_run=False, enabled=True,
        )
        kwargs.update(overrides)
        return kwargs

    def _patches(self, db: LeaseDb, execute: object) -> list:
        return [
            patch.object(canary, "_get_db", return_value=db),
            patch.object(canary, "load_pairs", return_value=[_PAIRS[0]]),
            patch.object(canary, "read_copier_tabs", return_value=[]),
            patch.object(canary, "latest_contract_for", return_value=None),
            patch.object(
                canary, "copier_route_status", return_value=(canary.ROUTE_ARMED, "armed"),
            ),
            patch.object(canary, "follower_is_active", return_value=True),
            patch.object(canary, "has_open_canary_position", return_value=False),
            patch.object(canary, "fits_completion_deadline", return_value=True),
            patch.object(canary, "_build_and_execute", new=execute),
        ]

    # -- bounds ----------------------------------------------------------

    def test_lease_seconds_cover_the_whole_run_and_stay_bounded(self) -> None:
        seconds = canary.resolve_lease_seconds(150, 30, 60)
        self.assertGreaterEqual(seconds, 150)
        self.assertLessEqual(seconds, canary.LEASE_MAX_SECONDS)

    def test_a_hold_the_lease_cannot_cover_is_refused_before_any_order(self) -> None:
        """Half-covered is not an option: an uncoverable hold refuses outright.

        A lease that expired mid-hold would hand the position back to the
        reconciler and re-create the 2026-08-10 collision for the tail of the
        run — so the unrunnable configuration is rejected instead.
        """
        with self.assertRaises(ValueError) as caught:
            canary.resolve_lease_seconds(canary.LEASE_MAX_SECONDS + 1, 30, 60)
        self.assertIn("cannot be covered by an ownership lease", str(caught.exception))

        # The acquire is an independent second bound on the same property.
        with self.assertRaises(ValueError):
            canary.acquire_canary_lease(
                LeaseDb(), "run", "SimCT-Bulenox-2", "GC", canary.LEASE_MAX_SECONDS + 1,
            )

    def test_an_uncoverable_hold_reaches_the_operator_as_an_error(self) -> None:
        """run() surfaces it as ERROR with zero orders, not a silent skip."""
        db = LeaseDb()
        traded = []

        async def execute(*_args: object, **_kwargs: object) -> object:
            traded.append(True)
            return canary.CanaryOutcome(canary.VERDICT_PASS, "ok", _PAIRS[0], "GC")

        with all_patches(self._patches(db, execute)):
            code, outcome = canary.run(
                **self._run_kwargs(hold_seconds=canary.LEASE_MAX_SECONDS + 1)
            )

        self.assertEqual(code, 1)
        self.assertEqual(traded, [])
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertEqual(db.kinds, [], "no lease may be written for an uncoverable hold")

    def test_acquire_refuses_blank_keys(self) -> None:
        for run_id, account, symbol in (("", "a", "GC"), ("r", "", "GC"), ("r", "a", "")):
            with self.assertRaises(ValueError):
                canary.acquire_canary_lease(LeaseDb(), run_id, account, symbol, 60)

    # -- visibility ------------------------------------------------------

    def test_acquire_commits_so_the_executor_can_see_the_lease(self) -> None:
        """The explicit commit is the whole point, not boilerplate.

        `get_db()` commits only when its context manager exits, and the canary
        holds ONE session for the entire run. Without this commit the lease row
        would stay invisible to the executor's separate session for exactly the
        period it exists to cover.
        """
        db = LeaseDb()
        canary.acquire_canary_lease(db, "run-1", "SimCT-Bulenox-2", "gc", 300)
        self.assertEqual(db.kinds, ["acquire"])
        self.assertEqual(db.commits, 1)
        self.assertEqual(db.last("acquire")["account"], "SimCT-Bulenox-2")
        self.assertEqual(db.last("acquire")["symbol"], "GC")  # normalised on write
        self.assertEqual(db.last("acquire")["secs"], 300)

    def test_release_commits_and_no_ops_without_a_run_id(self) -> None:
        db = LeaseDb()
        canary.release_canary_lease(db, "run-1", "verdict=PASS flat_verified=True")
        self.assertEqual(db.kinds, ["release"])
        self.assertEqual(db.commits, 1)

        quiet = LeaseDb()
        canary.release_canary_lease(quiet, "", "nothing to release")
        self.assertEqual(quiet.events, [])

    # -- lifecycle -------------------------------------------------------

    def test_lease_is_acquired_before_the_entry_and_released_after(self) -> None:
        db = LeaseDb()
        order: list[str] = []

        async def execute(*_args: object, **_kwargs: object) -> object:
            order.append(db.kinds[-1])  # what the DB last saw before we trade
            return canary.CanaryOutcome(
                canary.VERDICT_PASS, "ok", _PAIRS[0], "GC",
                leader_fills=1, mirror_fills=1, flat_verified=True, orders_placed=2,
            )

        with all_patches(self._patches(db, execute)):
            code, outcome = canary.run(**self._run_kwargs())

        self.assertEqual(code, 0)
        self.assertEqual(order, ["acquire"], "lease must exist BEFORE the entry order")
        self.assertEqual(db.kinds, ["acquire", "release"])
        self.assertTrue(outcome.lease_run_id)
        self.assertIn("verdict=PASS", db.last("release")["note"])

    def test_lease_is_released_when_the_canary_crashes(self) -> None:
        """AC: an abandoned lease must not leave a position unmanaged.

        Two independent bounds hold here — this release on the crash path, and
        the DB CHECK that caps every lease at 15 minutes regardless.
        """
        db = LeaseDb()

        async def execute(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("canary died mid-hold")

        with all_patches(self._patches(db, execute)):
            code, outcome = canary.run(**self._run_kwargs())

        self.assertEqual(code, 1)
        self.assertEqual(db.kinds, ["acquire", "release"])
        self.assertIn("raised before producing an outcome", db.last("release")["note"])
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)

    def test_lease_is_released_even_when_flat_could_not_be_verified(self) -> None:
        """Holding a lease over an un-flattenable position would suppress the
        only automatic remediation that position has."""
        db = LeaseDb()

        async def execute(*_args: object, **_kwargs: object) -> object:
            return canary.CanaryOutcome(
                canary.VERDICT_PASS, "POSITION NOT FLAT on ['SimCT-Bulenox-2']",
                _PAIRS[0], "GC", leader_fills=1, mirror_fills=1,
                flat_verified=False, orders_placed=2,
            )

        with all_patches(self._patches(db, execute)):
            code, _ = canary.run(**self._run_kwargs())

        self.assertEqual(code, 1)
        self.assertEqual(db.kinds, ["acquire", "release"])
        self.assertIn("flat_verified=False", db.last("release")["note"])

    def test_a_lease_that_cannot_be_taken_places_no_orders(self) -> None:
        """Fail closed: no lease, no trade. The canary must never open a
        position it cannot claim — that is the 2026-08-10 collision."""
        db = LeaseDb(fail_on_insert=True)
        traded = []

        async def execute(*_args: object, **_kwargs: object) -> object:
            traded.append(True)
            return canary.CanaryOutcome(canary.VERDICT_PASS, "ok", _PAIRS[0], "GC")

        with all_patches(self._patches(db, execute)):
            code, outcome = canary.run(**self._run_kwargs())

        self.assertEqual(code, 1)
        self.assertEqual(traded, [], "no order may be placed without a lease")
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertIn("lease insert refused", outcome.reason)


class RecoveryAfterOpenTests(unittest.TestCase):
    """#1875 — supervised same-day recovery after the 13:30 UTC open.

    The deadline is load-bearing for audit isolation and must not move: the ONLY
    thing --recovery-after-open buys is a bypass that has already paid for
    itself in guards (no open live position, no working live orders, broker
    reads clean on both legs).
    """

    # After the 13:30 UTC session open — the exact shape of the 2026-09-11 408.
    _NOW = datetime(2026, 9, 11, 13, 45, tzinfo=timezone.utc)

    def _db(self, **kw: object) -> GuardDb:
        return GuardDb(**kw)

    def _trader(self, **kw: object) -> GuardTrader:
        return GuardTrader(**kw)

    def _patches(self, db: object, execute: object, trader: object) -> list:
        return [
            patch.object(canary, "_get_db", return_value=db),
            patch.object(canary, "load_pairs", return_value=[_PAIRS[1]]),
            patch.object(canary, "read_copier_tabs", return_value=[]),
            patch.object(canary, "latest_contract_for", return_value=None),
            patch.object(
                canary, "copier_route_status", return_value=(canary.ROUTE_ARMED, "armed"),
            ),
            patch.object(canary, "follower_is_active", return_value=True),
            patch.object(canary, "has_open_canary_position", return_value=False),
            patch.object(canary, "_build_trader", return_value=trader),
            patch.object(canary, "_build_and_execute", new=execute),
        ]

    def _run(self, **overrides: object) -> tuple[int, object]:
        kwargs = dict(
            instrument="MES", hold_seconds=canary.HOLD_FLOOR_SECONDS,
            leader_wait_seconds=1, mirror_wait_seconds=1, margin_seconds=1,
            dry_run=False, enabled=True, now_utc=self._NOW,
        )
        kwargs.update(overrides)
        return canary.run(**kwargs)

    def _pass_outcome(self) -> object:
        return canary.CanaryOutcome(
            canary.VERDICT_PASS, "mirror observed", _PAIRS[1], "MES",
            leader_fills=1, mirror_fills=1, flat_verified=True, orders_placed=2,
        )

    # -- vanilla behaviour unchanged -------------------------------------

    def test_vanilla_run_after_open_still_skips_at_the_deadline(self) -> None:
        """No flag, now after 13:30 → deadline SKIP, exit 0, zero orders.

        The real fits_completion_deadline runs here (not a mock): the default
        13:30 gate is untouched by this feature.
        """
        execute = AsyncMock(return_value=self._pass_outcome())
        with all_patches(self._patches(self._db(), execute, self._trader())):
            code, outcome = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP)
        self.assertIn("would finish after", outcome.reason)
        self.assertEqual(outcome.orders_placed, 0)
        execute.assert_not_awaited()

    # -- recovery bypass --------------------------------------------------

    def test_recovery_with_clear_guards_bypasses_the_deadline(self) -> None:
        """Guards clear + flag → the run reaches order placement past 13:30."""
        execute = AsyncMock(return_value=self._pass_outcome())
        with all_patches(self._patches(self._db(), execute, self._trader())):
            code, outcome = self._run(recovery_after_open=True)
        self.assertEqual(code, 0)
        self.assertNotEqual(outcome.verdict, canary.VERDICT_SKIP)
        self.assertEqual(outcome.verdict, canary.VERDICT_PASS)
        execute.assert_awaited_once()

    # -- guard refusals ---------------------------------------------------

    def _refusal_cases(self) -> dict[str, dict[str, object]]:
        follower = _PAIRS[1].follower
        return {
            "canary position gate": dict(
                has_open_side_effect=[False, True],
                db=self._db(), trader=self._trader(),
            ),
            "effective_account row": dict(
                db=self._db(open_position=True), trader=self._trader(),
            ),
            "in-flight live_orders row": dict(
                db=self._db(working_orders=True), trader=self._trader(),
            ),
            "mid-signal live strategy": dict(
                db=self._db(mid_signal="2026-09-11 13:44:00"), trader=self._trader(),
            ),
            "broker position present": dict(
                db=self._db(),
                trader=self._trader(positions=[FakePosition("MES SEP26", 1)]),
            ),
            "broker working orders present": dict(
                db=self._db(),
                trader=self._trader(orders=[{"orderId": "order-1", "instrument": "MES SEP26"}]),
            ),
            "broker position unverifiable": dict(
                db=self._db(),
                trader=self._trader(raise_on_positions=RuntimeError("CT down")),
            ),
            "broker orders unverifiable": dict(
                db=self._db(),
                trader=self._trader(raise_on_orders=RuntimeError("CT orders down")),
            ),
            "follower broker position present": dict(
                db=self._db(),
                trader=self._trader(by_account={follower: _leg(
                    positions=[FakePosition("MES SEP26", 2)],
                )}),
            ),
            "follower broker working orders present": dict(
                db=self._db(),
                trader=self._trader(by_account={follower: _leg(
                    orders=[{"orderId": "f-1", "instrument": "MES SEP26"}],
                )}),
            ),
            "follower broker read unverifiable": dict(
                db=self._db(),
                trader=self._trader(by_account={follower: _leg(
                    raise_positions=RuntimeError("follower CT down"),
                )}),
            ),
        }

    def test_every_guard_trip_refuses_with_zero_orders(self) -> None:
        """Each trip: exit 1, ERROR verdict, refusal prefix, ZERO orders."""
        for name, case in self._refusal_cases().items():
            with self.subTest(case=name):
                db = case["db"]
                trader = case["trader"]
                execute = AsyncMock(return_value=self._pass_outcome())
                patches = self._patches(db, execute, trader)
                if "has_open_side_effect" in case:
                    patches[6] = patch.object(
                        canary, "has_open_canary_position",
                        side_effect=case["has_open_side_effect"],
                    )
                with all_patches(patches):
                    code, outcome = self._run(recovery_after_open=True)
                self.assertEqual(code, 1)
                self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
                self.assertTrue(
                    outcome.reason.startswith("recovery-after-open refused:"),
                    outcome.reason,
                )
                self.assertEqual(outcome.orders_placed, 0)
                execute.assert_not_awaited()
                self.assertTrue(outcome.recovery_after_open)

    def test_follower_refusals_name_the_follower(self) -> None:
        """The follower leg is guarded as hard as the leader (#1875): a
        leader-flat / follower-open state must refuse, never flatten —
        closeposition would clear ALL follower size on the instrument."""
        follower = _PAIRS[1].follower
        cases = [
            ("follower broker position present",
             f"open broker position on {follower} MES.v.0"),
            ("follower broker working orders present",
             f"working broker orders on {follower} MES.v.0"),
            ("follower broker read unverifiable",
             f"broker position unverifiable for follower {follower}: follower CT down"),
        ]
        refusal_cases = self._refusal_cases()
        for name, expected in cases:
            with self.subTest(case=name):
                case = refusal_cases[name]
                with all_patches(self._patches(case["db"], AsyncMock(), case["trader"])):
                    _, outcome = self._run(recovery_after_open=True)
                self.assertEqual(
                    outcome.reason, f"recovery-after-open refused: {expected}",
                )

    def test_position_refusal_names_the_leader_and_symbol(self) -> None:
        db = self._db(open_position=True)
        with all_patches(self._patches(db, AsyncMock(), self._trader())):
            _, outcome = self._run(recovery_after_open=True)
        self.assertIn(f"on {_PAIRS[1].leader} MES", outcome.reason)
        self.assertIn("(effective_account)", outcome.reason)

    def test_open_canary_position_refuses_a_recovery_but_skips_a_vanilla_run(self) -> None:
        """The pre-deadline gate must not turn a supervised recovery into a
        silent SKIP exit 0 — AC: refuse (#1875). Vanilla stays SKIP exit 0."""
        execute = AsyncMock(return_value=self._pass_outcome())
        with all_patches(self._patches(self._db(), execute, self._trader())), \
             patch.object(canary, "has_open_canary_position", return_value=True):
            code, outcome = self._run(recovery_after_open=True)
        self.assertEqual(code, 1)
        self.assertEqual(outcome.verdict, canary.VERDICT_ERROR)
        self.assertIn("(canary position gate)", outcome.reason)
        self.assertEqual(outcome.orders_placed, 0)
        execute.assert_not_awaited()

        vanilla = AsyncMock(return_value=self._pass_outcome())
        with all_patches(self._patches(self._db(), vanilla, self._trader())), \
             patch.object(canary, "has_open_canary_position", return_value=True):
            code, outcome = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP)
        self.assertEqual(outcome.orders_placed, 0)
        vanilla.assert_not_awaited()

    # -- disabled / dry-run fall-through ---------------------------------

    def test_recovery_with_kill_switch_off_skips_without_guard_io(self) -> None:
        """enabled=False + flag → the existing kill-switch SKIP, no broker I/O."""
        execute = AsyncMock(return_value=self._pass_outcome())

        def no_io(*_a: object, **_k: object) -> object:
            raise AssertionError("no broker guard I/O may run while disabled")

        with all_patches(self._patches(self._db(), execute, self._trader())), \
             patch.object(canary, "_build_trader", side_effect=no_io):
            code, outcome = self._run(recovery_after_open=True, enabled=False)
        self.assertEqual(code, 0)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP)
        self.assertIn("kill switch off", outcome.reason)
        self.assertEqual(outcome.orders_placed, 0)
        execute.assert_not_awaited()

    def test_recovery_dry_run_skips_without_guard_io(self) -> None:
        """dry_run + flag → the existing dry-run SKIP, no broker I/O."""
        execute = AsyncMock(return_value=self._pass_outcome())

        def no_io(*_a: object, **_k: object) -> object:
            raise AssertionError("no broker guard I/O may run on a dry run")

        with all_patches(self._patches(self._db(), execute, self._trader())), \
             patch.object(canary, "_build_trader", side_effect=no_io):
            code, outcome = self._run(recovery_after_open=True, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(outcome.verdict, canary.VERDICT_SKIP)
        self.assertIn("--dry-run", outcome.reason)
        self.assertEqual(outcome.orders_placed, 0)
        execute.assert_not_awaited()

    def test_recovery_flag_cannot_be_abbreviated(self) -> None:
        """allow_abbrev=True would let `--recovery` (or `--r`) arm the deadline
        bypass THROUGH the timer wrapper, which refuses only the literal token
        (#1875 review). The full flag must still parse."""
        with self.assertRaises(SystemExit):
            canary._build_parser().parse_args(["--recovery"])
        with self.assertRaises(SystemExit):
            canary._build_parser().parse_args(["--recovery-after"])
        args = canary._build_parser().parse_args(["--recovery-after-open"])
        self.assertTrue(args.recovery_after_open)

    # -- SUMMARY visibility ------------------------------------------------

    def test_summary_carries_the_recovery_flag(self) -> None:
        execute = AsyncMock(return_value=self._pass_outcome())
        with all_patches(self._patches(self._db(), execute, self._trader())):
            code, outcome = self._run(recovery_after_open=True)
        self.assertEqual(code, 0)
        summary = next(
            line for line in canary._output_lines(outcome, include_json=False)
            if line.startswith("SUMMARY: ")
        )
        self.assertIn("recovery_after_open=True", summary)
        self.assertIn(
            "orders_placed=2 recovery_after_open=True mirror_fills_tagged", summary,
        )

    def test_vanilla_summary_reports_recovery_after_open_false(self) -> None:
        outcome = canary.CanaryOutcome(canary.VERDICT_SKIP, "gated", _PAIRS[1], "MES")
        summary = next(
            line for line in canary._output_lines(outcome, include_json=False)
            if line.startswith("SUMMARY: ")
        )
        self.assertIn("recovery_after_open=False", summary)


class RecoveryGuardTests(unittest.TestCase):
    """The #1875 guard queries themselves — SQL shape and fail-closed reads."""

    _PAIR = _PAIRS[1]

    def _refusal(
        self, db: object, trader: object,
    ) -> object:
        with patch.object(canary, "has_open_canary_position", return_value=False), \
             patch.object(canary, "_build_trader", return_value=trader):
            return canary.recovery_refusal_reason(db, self._PAIR, "MES", "MES.v.0")

    def test_clear_guards_return_none_and_close_the_trader(self) -> None:
        db = GuardDb()
        trader = GuardTrader()
        self.assertIsNone(self._refusal(db, trader))
        self.assertEqual(trader.client.closed, 1)
        self.assertEqual(len(db.queries), 3)  # open-position, working-order, mid-signal probes

    def test_mid_signal_strategy_refuses_with_its_last_signal_time(self) -> None:
        db = GuardDb(mid_signal="2026-09-11 13:44:00")
        refusal = self._refusal(db, GuardTrader())
        self.assertEqual(
            refusal,
            f"live strategy mid-signal on {self._PAIR.leader} (last_signal_time 2026-09-11 13:44:00)",
        )
        sql = db.queries[2]
        self.assertIn("FROM live_strategies", sql)
        self.assertIn("sim_account_id = :sim_account_id", sql)
        self.assertIn("is_enabled", sql)
        self.assertIn("NOW() - INTERVAL '15 minutes'", sql)
        self.assertEqual(db.params[2]["sim_account_id"], self._PAIR.sim_account_id)

    def test_old_or_absent_last_signal_time_does_not_refuse(self) -> None:
        # No row inside the 15-minute window (old or NULL last_signal_time) → None.
        self.assertIsNone(self._refusal(GuardDb(), GuardTrader()))

    def test_effective_account_probe_is_bound_and_root_matched(self) -> None:
        db = GuardDb(open_position=True)
        refusal = self._refusal(db, GuardTrader())
        self.assertEqual(refusal, f"open live position on {self._PAIR.leader} MES (effective_account)")
        sql = db.queries[0]
        self.assertIn("FROM live_positions", sql)
        self.assertIn("lp.closed_at IS NULL", sql)
        self.assertIn("lp.effective_account = :leader", sql)
        # Glued Tradovate names ("NQH6") and the ".v.0" fallback reduce to the root.
        self.assertIn("REGEXP_REPLACE", sql)
        self.assertIn("SPLIT_PART(lp.contract_symbol, ' ', 1)", sql)
        self.assertEqual(db.params[0]["leader"], self._PAIR.leader)
        self.assertEqual(db.params[0]["symbol"], "MES")
        self.assertNotIn(self._PAIR.leader, sql)  # bound, never interpolated

    def test_working_orders_probe_excludes_filled_rows(self) -> None:
        db = GuardDb(working_orders=True)
        refusal = self._refusal(db, GuardTrader())
        self.assertEqual(refusal, f"working live_orders on {self._PAIR.leader} MES")
        sql = db.queries[1]
        self.assertIn("FROM live_orders", sql)
        self.assertIn("JOIN live_strategies ls ON ls.id = lo.live_strategy_id", sql)
        self.assertIn("ls.sim_account_id = :sim_account_id", sql)
        for status in ("Sent", "Pending", "PartiallyFilled", "Unknown", "Uncertain"):
            self.assertIn(f"'{status}'", sql)
        # A filled row is a position (covered by the position probes), not a
        # working order — the in-flight set must not carry it.
        self.assertNotIn("'Filled'", sql)
        self.assertEqual(db.params[1]["sim_account_id"], self._PAIR.sim_account_id)

    def test_db_guard_failure_is_a_refusal_not_an_assumption_of_flat(self) -> None:
        class ExplodingDb(GuardDb):
            def execute(self, *_a: object, **_k: object) -> object:
                raise RuntimeError("connection reset")

        refusal = self._refusal(ExplodingDb(), GuardTrader())
        self.assertIsNotNone(refusal)
        self.assertIn("unverifiable", refusal)
        self.assertIn("connection reset", refusal)

    def test_glued_broker_position_matches_the_root(self) -> None:
        refusal = self._refusal(
            GuardDb(), GuardTrader(positions=[FakePosition("MESM6", 1)]),
        )
        self.assertEqual(refusal, f"open broker position on {self._PAIR.leader} MES.v.0")

    def test_broker_position_on_a_different_root_does_not_refuse(self) -> None:
        self.assertIsNone(
            self._refusal(GuardDb(), GuardTrader(positions=[FakePosition("NQM6", 1)])),
        )

    def test_working_broker_orders_refuse(self) -> None:
        refusal = self._refusal(
            GuardDb(), GuardTrader(orders=[{"orderId": "x", "instrument": "MES SEP26"}]),
        )
        self.assertEqual(refusal, f"working broker orders on {self._PAIR.leader} MES.v.0")

    def test_zero_quantity_broker_orders_do_not_refuse(self) -> None:
        # working_orders_with_remaining_qty drops rows with nothing left to fill;
        # the row keeps its instrument key so the qty==0 branch is what runs.
        self.assertIsNone(self._refusal(
            GuardDb(),
            GuardTrader(orders=[{
                "orderId": "x", "instrument": "MES SEP26", "remainingQuantity": 0,
            }]),
        ))

    def test_working_order_without_an_instrument_key_refuses(self) -> None:
        """An unattributable working order must never read as clear (#1875
        review): the shared matcher skips such rows by design, but this guard
        cannot attribute them, so it refuses."""
        for row in ({"orderId": "x"}, "not-even-a-dict"):
            with self.subTest(row=row):
                refusal = self._refusal(GuardDb(), GuardTrader(orders=[row]))
                self.assertEqual(
                    refusal,
                    "broker orders unverifiable: working order on "
                    f"{self._PAIR.leader} has no instrument key",
                )

    def test_open_position_without_an_instrument_key_refuses(self) -> None:
        """A qty>0 position row we cannot attribute must never read as flat
        (#1875 security review) — same fail-closed shape as the orders guard,
        on BOTH legs."""
        rows = (
            ("blank instrument", FakePosition("", 1)),
            ("whitespace instrument", FakePosition("  ", 1)),
            ("no instrument attribute", object()),
        )
        legs = (
            ("leader", self._PAIR.leader),
            ("follower", self._PAIR.follower),
        )
        for row_label, row in rows:
            for leg_label, account in legs:
                with self.subTest(row=row_label, leg=leg_label):
                    if leg_label == "follower":
                        trader = GuardTrader(by_account={account: _leg(positions=[row])})
                    else:
                        trader = GuardTrader(positions=[row])
                    refusal = self._refusal(GuardDb(), trader)
                    self.assertEqual(
                        refusal,
                        "broker position unverifiable: open position on "
                        f"{account} has no instrument key",
                    )

    def test_refusal_exception_text_is_bounded(self) -> None:
        """CT errors carry response bodies and httpx/SQLAlchemy errors carry
        hostnames; refusal text lands in SUMMARY and Telegram bodies, so it is
        whitespace-collapsed and capped at 200 chars (#1875 security review)."""
        long_message = "x" * 500
        refusal = self._refusal(
            GuardDb(), GuardTrader(raise_on_positions=RuntimeError(long_message)),
        )
        self.assertEqual(refusal, f"broker position unverifiable: {'x' * 200}")
        self.assertNotIn(long_message, refusal)

        class ExplodingDb(GuardDb):
            def execute(self, *_a: object, **_k: object) -> object:
                raise RuntimeError(
                    "line1\nline2\tconnect to http://internal.host:5432/db " + "y" * 300,
                )

        refusal = self._refusal(ExplodingDb(), GuardTrader())
        self.assertTrue(refusal.startswith("live position state unverifiable: "))
        self.assertIn("line1 line2 connect to http://internal.host:5432/db", refusal)
        self.assertNotIn("line1\nline2", refusal)
        self.assertLessEqual(
            len(refusal), len("live position state unverifiable: ") + 200,
        )

    def test_follower_broker_position_refuses_by_name(self) -> None:
        refusal = self._refusal(GuardDb(), GuardTrader(by_account={
            self._PAIR.follower: _leg(positions=[FakePosition("MES SEP26", 2)]),
        }))
        self.assertEqual(refusal, f"open broker position on {self._PAIR.follower} MES.v.0")

    def test_follower_working_orders_refuse_by_name(self) -> None:
        refusal = self._refusal(GuardDb(), GuardTrader(by_account={
            self._PAIR.follower: _leg(orders=[{"orderId": "f", "instrument": "MES SEP26"}]),
        }))
        self.assertEqual(refusal, f"working broker orders on {self._PAIR.follower} MES.v.0")

    def test_follower_broker_read_failure_refuses_fail_closed(self) -> None:
        refusal = self._refusal(GuardDb(), GuardTrader(by_account={
            self._PAIR.follower: _leg(raise_positions=RuntimeError("CT follower down")),
        }))
        self.assertEqual(
            refusal,
            f"broker position unverifiable for follower {self._PAIR.follower}: CT follower down",
        )
        orders_refusal = self._refusal(GuardDb(), GuardTrader(by_account={
            self._PAIR.follower: _leg(raise_orders=RuntimeError("CT follower orders down")),
        }))
        self.assertEqual(
            orders_refusal,
            f"broker orders unverifiable for follower {self._PAIR.follower}: CT follower orders down",
        )

    def test_follower_reads_run_after_a_clear_leader_leg(self) -> None:
        """Ordering proof: a clear leader leg does not short-circuit the
        follower leg — both legs are read on every recovery attempt (#1875)."""
        trader = GuardTrader(by_account={
            self._PAIR.follower: _leg(positions=[FakePosition("MES SEP26", 1)]),
        })
        refusal = self._refusal(GuardDb(), trader)
        self.assertEqual(refusal, f"open broker position on {self._PAIR.follower} MES.v.0")
        self.assertEqual(
            trader.reads,
            [
                ("positions", self._PAIR.leader), ("orders", self._PAIR.leader),
                ("positions", self._PAIR.follower),
            ],
            "leader leg must clear BEFORE the follower leg is read",
        )


class BrokerExposureTests(unittest.TestCase):
    """#1538 — telemetry must report broker exposure, not the requested sleep."""

    _STARTED = datetime(2026, 8, 10, 12, 45, 7, tzinfo=timezone.utc)
    _ENTRY = datetime(2026, 8, 10, 12, 45, 10, 952000, tzinfo=timezone.utc)
    _EXIT = datetime(2026, 8, 10, 12, 46, 3, 501000, tzinfo=timezone.utc)

    def _measure(self, window: object, outcome: object | None = None) -> object:
        outcome = outcome or canary.CanaryOutcome(
            canary.VERDICT_PASS, "ok", _PAIRS[0], "GC",
            leader_fills=1, mirror_fills=1, held_seconds=150,
            flat_verified=True, orders_placed=2,
        )
        with patch.object(canary, "leader_fill_window", window):
            return asyncio.run(canary._measure_broker_exposure(
                object(), outcome, _PAIRS[0].leader, "GC", self._STARTED, settle_seconds=0,
            ))

    def test_reports_the_real_2026_08_10_exposure_not_the_150s_sleep(self) -> None:
        """The incident run printed held_seconds=150 for 52.5s of real exposure."""
        measured = self._measure(lambda *_a, **_k: (self._ENTRY, self._EXIT, 2))
        self.assertEqual(measured.broker_entry_at, self._ENTRY.isoformat())
        self.assertEqual(measured.broker_exit_at, self._EXIT.isoformat())
        self.assertAlmostEqual(measured.broker_exposure_seconds, 52.549, places=3)
        self.assertNotEqual(measured.broker_exposure_seconds, measured.held_seconds)

    def test_a_single_leg_is_open_ended_never_a_duration(self) -> None:
        measured = self._measure(lambda *_a, **_k: (self._ENTRY, self._ENTRY, 1))
        self.assertIsNone(measured.broker_exposure_seconds)
        self.assertEqual(measured.broker_entry_at, self._ENTRY.isoformat())
        self.assertTrue(measured.exposure_note.startswith("exposure open-ended"))

    def test_open_ended_exposure_raises_an_alarm_line(self) -> None:
        measured = self._measure(lambda *_a, **_k: (self._ENTRY, self._ENTRY, 1))
        text = "\n".join(canary._output_lines(measured, include_json=False))
        self.assertIn("ENTRY WITH NO OBSERVED EXIT", text)

    def test_no_observed_fills_is_unmeasured_never_zero(self) -> None:
        measured = self._measure(lambda *_a, **_k: (None, None, 0))
        self.assertIsNone(measured.broker_exposure_seconds)
        self.assertIn("unmeasured", measured.exposure_note)

    def test_a_query_failure_is_unmeasured_and_never_fatal(self) -> None:
        def boom(*_a: object, **_k: object) -> tuple:
            raise RuntimeError("db down")

        measured = self._measure(boom)
        self.assertIsNone(measured.broker_exposure_seconds)
        self.assertIn("db down", measured.exposure_note)

    def test_summary_carries_broker_exposure(self) -> None:
        outcome = canary.CanaryOutcome(
            canary.VERDICT_PASS, "ok", _PAIRS[0], "GC", held_seconds=150,
            broker_entry_at=self._ENTRY.isoformat(),
            broker_exit_at=self._EXIT.isoformat(),
            broker_exposure_seconds=52.549,
        )
        summary = next(
            line for line in canary._output_lines(outcome, include_json=False)
            if line.startswith("SUMMARY: ")
        )
        self.assertIn("broker_exposure_seconds=52.549", summary)
        self.assertIn(f"broker_entry_at={self._ENTRY.isoformat()}", summary)
        self.assertIn("script_wall_clock_seconds=150", summary)

    def test_no_leader_fill_skips_the_settle_poll_entirely(self) -> None:
        calls: list[int] = []

        def window(*_a: object, **_k: object) -> tuple:
            calls.append(1)
            return None, None, 0

        outcome = canary.CanaryOutcome(
            canary.VERDICT_LAYER1, "never filled", _PAIRS[0], "GC", leader_fills=0,
        )
        with patch.object(canary, "leader_fill_window", window), \
             patch.object(canary, "_tag_outcome", lambda *_a, **kw: kw["outcome"]):
            result = asyncio.run(canary._finalize_outcome(
                object(), _PAIRS[0], "GC", self._STARTED, outcome,
            ))
        self.assertEqual(calls, [])
        self.assertIn("no leader fill observed", result.exposure_note)




class RejectFillDb(FillDb):
    """FillDb plus the #2200 nt_order_events reject feed for the follower leg."""

    def __init__(self, *args: object, reject: str | None, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.reject = reject

    def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        if "FROM nt_order_events" in sql:
            self.queries.append(sql)
            assert params["account"] == self.follower
            if self.reject is None:
                return FakeResult([])
            return FakeResult([FakeRow(native_reason=self.reject, order_state="Rejected")])
        return super().execute(statement, params)


class FollowerRejectedTests(unittest.TestCase):
    """#2200: an RMS reject on the follower leg is not a copier failure."""

    _execute = ExecutionTests._execute
    _execute_async = ExecutionTests._execute_async

    RMS = "Rejected at RMS - Product code not permissioned (ZB)"

    def test_classify_verdict_prefers_follower_reject(self) -> None:
        self.assertEqual(canary.classify_verdict(1, 0, self.RMS), canary.VERDICT_FAIL_FOLLOWER_REJECTED)
        self.assertEqual(canary.classify_verdict(1, 0, None), canary.VERDICT_FAIL_NO_MIRROR)
        self.assertEqual(canary.classify_verdict(1, 1, self.RMS), canary.VERDICT_PASS)
        self.assertEqual(canary.classify_verdict(0, 0, self.RMS), canary.VERDICT_LAYER1)

    def test_rms_reject_reports_follower_rejected_with_native_reason(self) -> None:
        pair = canary.Pair("SimCT-Bulenox-2", "BX-M103090050562", "bulenox", 34, "ZB", 1000.0, 31.25, 1.0)
        db = RejectFillDb(1, 0, reject=self.RMS, leader_account=pair.leader, follower_account=pair.follower)
        outcome = self._execute(db, FakeTrader(), pair=pair, instrument_id="ZB.v.0", symbol="ZB")
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_FOLLOWER_REJECTED)
        self.assertIn("reason=" + self.RMS, outcome.reason)
        self.assertIn("known broker reject", outcome.reason)
        self.assertTrue(outcome.flat_verified)
        lines = canary._output_lines(outcome, include_json=False)
        self.assertTrue(any(line.startswith("🚨 ALARM: copy-path-canary FAIL_FOLLOWER_REJECTED") for line in lines))
        self.assertFalse(any("FAIL_NO_MIRROR" in line for line in lines))

    def test_no_reject_row_stays_fail_no_mirror(self) -> None:
        outcome = self._execute(RejectFillDb(1, 0, reject=None), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_NO_MIRROR)

    def test_unreadable_reject_feed_keeps_fail_no_mirror_and_says_so(self) -> None:
        outcome = self._execute(FillDb(leader_fills=1, mirror_fills=0), FakeTrader())
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_NO_MIRROR)
        self.assertIn("follower reject lookup unavailable", outcome.reason)

    def test_blank_native_reason_still_counts_as_reject(self) -> None:
        class Db:
            def execute(self, statement, params):
                return FakeResult([FakeRow(native_reason=None, order_state="Rejected")])
        reason = canary.follower_reject_reason(Db(), "BX-1", "zb", datetime.now(timezone.utc))
        self.assertEqual(reason, "order Rejected (no native reason recorded)")


class AbortingRejectDb(FillDb):
    """Models PostgreSQL: a failed statement aborts the transaction until a
    SAVEPOINT rollback; any later statement then raises InFailedSqlTransaction."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.aborted = False
        self.savepoint_rollbacks = 0

    @contextlib.contextmanager
    def begin_nested(self):
        try:
            yield
        except Exception:
            self.aborted = False
            self.savepoint_rollbacks += 1
            raise

    def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        if "FROM nt_order_events" in str(statement):
            self.aborted = True
            raise RuntimeError("relation nt_order_events does not exist")
        return super().execute(statement, params)


class RejectLookupSavepointTests(unittest.TestCase):
    _execute = ExecutionTests._execute
    _execute_async = ExecutionTests._execute_async

    def test_failed_reject_lookup_rolls_back_to_savepoint(self) -> None:
        db = AbortingRejectDb(leader_fills=1, mirror_fills=0)
        outcome = self._execute(db, FakeTrader())
        self.assertEqual(db.savepoint_rollbacks, 1)
        self.assertFalse(db.aborted, "session left in an aborted transaction")
        self.assertEqual(outcome.verdict, canary.VERDICT_FAIL_NO_MIRROR)
        self.assertIn("follower reject lookup unavailable", outcome.reason)
        self.assertNotIn("current transaction is aborted", outcome.reason + outcome.tagging_note + outcome.exposure_note)

if __name__ == "__main__":
    unittest.main()
