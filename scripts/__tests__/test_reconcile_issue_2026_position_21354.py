"""Focused guards for the one-position #2026 incident reconciliation."""
from datetime import date, datetime, timezone
from decimal import Decimal
import sys
from pathlib import Path
import asyncio

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import reconcile_issue_2026_position_21354 as fix  # noqa: E402


def valid_snapshot():
    return {
        "position": {
            "id": 21354, "live_strategy_id": 841, "contract_symbol": "NQ",
            "quantity": 1, "effective_account": "SimRalph-4",
            "opened_at": datetime(2026, 9, 25, 20, 30, 25, 794546),
            "closed_at": datetime(2026, 9, 27, 9, 1, 45, 935574),
            "avg_entry_price": Decimal("30901.5"),
            "current_price": Decimal("30924.75"),
            "realized_pnl": Decimal("465.00"), "close_reason": "bracket",
            "competing_fill_count": 2, "open_positions_for_strategy": 0,
        },
        "strategy": {
            "id": 841, "sim_account_id": 5, "role": "bench",
            "current_position": 0, "total_pnl": Decimal("-7115.0"),
            "daily_pnl": Decimal("-370.0"), "last_trade_date": date(2026, 9, 28),
            "monday_position_count": 4, "monday_pnl": Decimal("-370.0"),
            "current_et_date": date(2026, 9, 28),
            "account_name": "SimRalph-4",
            "broker_account_name": "SimRalph-4", "account_role": "bench",
            "funded_mapping_count": 0,
        },
        "entry_fill": {
            "id": 47982, "execution_id": "nt:10:SimRalph-4:57b4b0ca30854ee195bfa5a6973b7e41",
            "native_execution_id": None, "order_id": fix.ENTRY_ORDER_ID,
            "account": "SimRalph-4", "instrument": "NQ DEC26", "side": "Long",
            "price": Decimal("30901.5"), "quantity": 1,
            "nt_time": fix.ENTRY_FILL_TIME,
            "classification": "matched_order", "matched_position_id": None,
            "matched_order_id": 24127,
        },
        "exit_fill": {
            "id": 47983, "execution_id": "nt:10:SimRalph-4:cc3f867aa6a94607829e716cbd12836e",
            "native_execution_id": None, "order_id": fix.EXIT_ORDER_ID,
            "account": "SimRalph-4", "instrument": "NQ DEC26", "side": "Short",
            "price": Decimal("30733.75"), "quantity": 1,
            "nt_time": fix.EXIT_FILL_TIME,
            "classification": "pre_session_test", "matched_position_id": None,
            "matched_order_id": None,
        },
        "exit_event": {
            "id": 73017, "order_id": fix.EXIT_ORDER_ID, "account": "SimRalph-4",
            "instrument": "NQ DEC26", "order_name": "Close", "order_type": "Market",
            "order_action": "Sell", "order_state": "Filled", "quantity": 1,
            "nt_time": fix.EXIT_EVENT_TIME,
        },
        "point_value": Decimal("20"),
    }


def test_build_plan_calculates_actual_pnl_and_fill_time_without_relabeling():
    snapshot = valid_snapshot()
    plan = fix.build_plan(snapshot)
    assert plan.realized_pnl == Decimal("-3355.00")
    assert plan.pnl_delta == Decimal("-3820.00")
    assert plan.new_total_pnl == Decimal("-10935.00")
    assert plan.daily_delta == Decimal("-3355.00")
    assert plan.new_daily_pnl == Decimal("-3725.00")
    assert plan.closed_at_utc_naive == datetime(2026, 9, 28, 12, 20, 57, 292290)
    assert snapshot["exit_fill"]["classification"] == "pre_session_test"


def test_build_plan_preserves_intervening_tuesday_trade_and_current_daily_bucket():
    snapshot = valid_snapshot()
    strategy = snapshot["strategy"]
    strategy.update(
        total_pnl=Decimal("-6115.00"), daily_pnl=Decimal("825.00"),
        last_trade_date=date(2026, 9, 29), current_et_date=date(2026, 9, 29),
        # Monday aggregates remain as historical evidence, while Tuesday's
        # current daily bucket reflects an intervening close.
    )
    plan = fix.build_plan(snapshot)
    assert plan.old_total_pnl == Decimal("-6115.00")
    assert plan.new_total_pnl == Decimal("-9935.00")
    assert plan.daily_delta == 0
    assert plan.old_daily_pnl == plan.new_daily_pnl == Decimal("825.00")
    assert plan.old_last_trade_date == date(2026, 9, 29)


def test_same_monday_reconciles_daily_only_after_current_bucket_matches_ledger():
    snapshot = valid_snapshot()
    strategy = snapshot["strategy"]
    strategy.update(
        total_pnl=Decimal("-6000.00"), daily_pnl=Decimal("-1000.00"),
        last_trade_date=date(2026, 9, 28), current_et_date=date(2026, 9, 28),
        monday_position_count=6, monday_pnl=Decimal("-1000.00"),
    )
    plan = fix.build_plan(snapshot)
    assert plan.new_total_pnl == Decimal("-9820.00")
    assert plan.daily_delta == Decimal("-3355.00")
    assert plan.new_daily_pnl == Decimal("-4355.00")


def test_same_monday_blocks_if_daily_bucket_does_not_match_ledger():
    snapshot = valid_snapshot()
    snapshot["strategy"].update(
        daily_pnl=Decimal("-900.00"), current_et_date=date(2026, 9, 28),
    )
    with pytest.raises(fix.ReconciliationBlocked, match="same-day daily P&L"):
        fix.build_plan(snapshot)


def test_reapplying_after_position_correction_fails_closed_without_double_count():
    snapshot = valid_snapshot()
    snapshot["position"].update(
        closed_at=fix.EXIT_FILL_TIME.replace(tzinfo=None),
        avg_entry_price=Decimal("30901.5"), current_price=Decimal("30733.75"),
        realized_pnl=Decimal("-3355.00"), close_reason="flatten",
    )
    snapshot["entry_fill"]["matched_position_id"] = fix.POSITION_ID
    snapshot["exit_fill"]["matched_position_id"] = fix.POSITION_ID
    with pytest.raises(fix.ReconciliationBlocked, match="precondition mismatch"):
        fix.build_plan(snapshot)


@pytest.mark.parametrize(("path", "key", "value"), [
    ("position", "effective_account", "SimRalph-5"),
    ("position", "closed_at", datetime(2026, 9, 27, 9, 2)),
    ("position", "competing_fill_count", 3),
    ("strategy", "role", "live"),
    ("strategy", "funded_mapping_count", 1),
    ("strategy", "monday_pnl", Decimal("-400")),
    ("strategy", "last_trade_date", date(2026, 9, 27)),
    ("exit_fill", "classification", "matched_order"),
    ("exit_fill", "native_execution_id", ""),
    ("exit_fill", "quantity", 2),
    ("exit_event", "order_state", "Working"),
    ("exit_event", "order_action", "Buy"),
])
def test_build_plan_fails_closed_on_stale_or_ambiguous_evidence(path, key, value):
    snapshot = valid_snapshot()
    snapshot[path][key] = value
    with pytest.raises(fix.ReconciliationBlocked):
        fix.build_plan(snapshot)


@pytest.mark.parametrize(("positions", "orders"), [
    ([{"account": "SimRalph-4", "instrument": "NQ DEC26", "quantity": 1}], []),
    ([], [{"account": "SimRalph-4", "instrument": "NQ DEC26", "orderId": "working"}]),
    ([{"instrument": "NQ DEC26", "quantity": 0}], []),
    ([], [{"instrument": "NQ DEC26"}]),
])
def test_broker_preflight_requires_provable_flat_and_empty_orders(positions, orders):
    with pytest.raises(fix.ReconciliationBlocked):
        fix.validate_broker_flat(positions, orders)


def test_broker_preflight_allows_other_accounts_only_with_explicit_identity():
    fix.validate_broker_flat(
        [{"account": "OtherSim", "instrument": "NQ DEC26", "quantity": 1}],
        [{"account": "OtherSim", "instrument": "ES DEC26", "id": "x"}],
    )


def test_broker_preflight_normalizes_account_case_and_whitespace():
    with pytest.raises(fix.ReconciliationBlocked):
        fix.validate_broker_flat(
            [{"account": " simralph-4 ", "instrument": "NQ DEC26", "quantity": 1}], []
        )


def test_account_scoped_preflight_requires_matching_identity_and_flatness():
    fix.validate_account_scoped_flat([], [], "SimRalph-4")
    with pytest.raises(fix.ReconciliationBlocked, match="without account identity"):
        fix.validate_account_scoped_flat(
            [{"instrument": "NQ DEC26", "quantity": 0}], [], "SimRalph-4",
        )
    with pytest.raises(fix.ReconciliationBlocked, match="different account"):
        fix.validate_account_scoped_flat(
            [{"account": "SimRalph-3", "instrument": "NQ DEC26", "quantity": 0}],
            [], "SimRalph-4",
        )
    with pytest.raises(fix.ReconciliationBlocked, match="position"):
        fix.validate_account_scoped_flat(
            [{"account": "simralph-4", "instrument": "NQ DEC26", "quantity": 1}],
            [], "SimRalph-4",
        )
    with pytest.raises(fix.ReconciliationBlocked, match="working"):
        fix.validate_account_scoped_flat(
            [], [{"account": "SimRalph-4", "instrument": "NQ DEC26", "id": "o-1"}],
            "SimRalph-4",
        )


def test_broker_snapshot_uses_global_and_exact_account_strict_reads(monkeypatch):
    calls = []

    class Client:
        async def get_positions(self, account=None, *, raise_on_degraded=False):
            calls.append(("positions", account, raise_on_degraded))
            return []

        async def get_orders(self, account=None, *, raise_on_degraded=False):
            calls.append(("orders", account, raise_on_degraded))
            return []

        async def close(self):
            return None

    monkeypatch.setitem(
        sys.modules, "src.crosstrade.client",
        type("ClientModule", (), {"CrossTradeClient": Client}),
    )
    assert asyncio.run(fix._broker_snapshot()) == ([], [])
    assert calls == [
        ("positions", None, True), ("orders", None, True),
        ("positions", "SimRalph-4", True), ("orders", "SimRalph-4", True),
    ]


def test_broker_snapshot_blocks_account_scoped_row_without_identity(monkeypatch):
    class Client:
        async def get_positions(self, account=None, *, raise_on_degraded=False):
            if account is None:
                return []
            return [{"instrument": "NQ DEC26", "quantity": 0}]

        async def get_orders(self, account=None, *, raise_on_degraded=False):
            return []

        async def close(self):
            return None

    monkeypatch.setitem(
        sys.modules, "src.crosstrade.client",
        type("ClientModule", (), {"CrossTradeClient": Client}),
    )
    with pytest.raises(fix.ReconciliationBlocked, match="without account identity"):
        asyncio.run(fix._broker_snapshot())


class FakeResult:
    rowcount = 1

    def scalar_one(self):
        return 1


class RecordingSession:
    def __init__(self):
        self.calls = []

    def execute(self, statement, params):
        self.calls.append((str(statement), params))
        return FakeResult()


def test_apply_is_single_scope_keeps_fill_provenance_and_adjusts_total_by_delta_only():
    snapshot = valid_snapshot()
    plan = fix.build_plan(snapshot)
    session = RecordingSession()
    fix.apply_plan(session, snapshot, plan)

    sql = [statement.lower() for statement, _ in session.calls]
    assert len(sql) == 6  # tx tag, 2 fill links, position, strategy, trigger audit check
    fill_sql = [s for s in sql if "update nt_executions" in s]
    assert len(fill_sql) == 2
    assert all("set classification" not in s for s in fill_sql)
    assert all("set raw_json" not in s for s in fill_sql)
    assert all("execution_id=:execution_id" in s and "price=:price" in s for s in fill_sql)
    assert "update live_positions" in sql[3]
    assert "where id=:pid" in sql[3] and "closed_at=:old_closed_at" in sql[3]
    assert "close_reason='flatten'" in sql[3]
    assert "set total_pnl=total_pnl+:total_delta" in sql[4]
    assert "daily_pnl=daily_pnl+:daily_delta" in sql[4]
    assert "last_trade_date is not distinct from :old_last_trade_date" in sql[4]
    assert "set daily_pnl" not in sql[4] and "set current_position" not in sql[4]
    assert "set_config('application_name'" in sql[0]
    assert "from public.live_strategies_audit" in sql[5]
    assert "nt_rejection_events" not in " ".join(sql)
    assert session.calls[4][1]["total_delta"] == Decimal("-3820.00")
    assert session.calls[4][1]["daily_delta"] == Decimal("-3355.00")
    assert session.calls[4][1]["old_total"] == Decimal("-7115.0")
    assert session.calls[4][1]["old_last_trade_date"] == date(2026, 9, 28)
    assert session.calls[1][1]["classification"] == "matched_order"
    assert session.calls[2][1]["classification"] == "pre_session_test"


def test_tuesday_audit_does_not_require_daily_column_to_change():
    snapshot = valid_snapshot()
    snapshot["strategy"].update(
        total_pnl=Decimal("-6000"), daily_pnl=Decimal("100"),
        last_trade_date=date(2026, 9, 29), current_et_date=date(2026, 9, 29),
    )
    plan = fix.build_plan(snapshot)
    session = RecordingSession()
    fix.apply_plan(session, snapshot, plan)
    strategy_sql = session.calls[4][0].lower()
    audit_sql, audit_params = session.calls[5]
    assert "last_trade_date is not distinct from :old_last_trade_date" in strategy_sql
    assert audit_params["old_daily"] == audit_params["new_daily"] == Decimal("100")
    assert audit_params["daily_delta"] == 0
    assert "(:daily_delta = 0 or changed_columns @> array['daily_pnl']::text[])" in audit_sql.lower()


def test_executor_preflight_requires_inactive_unit_no_pid_and_no_process():
    answers = iter([
        type("R", (), {"returncode": 0, "stdout": "inactive\n"})(),
        type("R", (), {"returncode": 0, "stdout": "0\n"})(),
        type("R", (), {"returncode": 0, "stdout": "123 python housekeeping.py\n"})(),
    ])
    fix.assert_executor_stopped(run=lambda *_a, **_k: next(answers))


@pytest.mark.parametrize(("active", "pid", "process"), [
    ("active", "0", ""),
    ("inactive", "234", ""),
    ("inactive", "0", "42 python -m src.live.executor"),
])
def test_executor_preflight_fails_closed(active, pid, process):
    answers = iter([
        type("R", (), {"returncode": 0, "stdout": active})(),
        type("R", (), {"returncode": 0, "stdout": pid})(),
        type("R", (), {"returncode": 0, "stdout": process})(),
    ])
    with pytest.raises(fix.ReconciliationBlocked):
        fix.assert_executor_stopped(run=lambda *_a, **_k: next(answers))


def test_apply_aborts_transaction_path_on_any_rowcount_mismatch():
    class LostUpdateSession(RecordingSession):
        def execute(self, statement, params):
            result = super().execute(statement, params)
            result.rowcount = 0
            return result

    with pytest.raises(fix.ReconciliationBlocked):
        fix.apply_plan(LostUpdateSession(), valid_snapshot(), fix.build_plan(valid_snapshot()))
