"""Unit tests for `engine/src/jobs/eval_threshold_monitor.py` — issue #340.

Covers all four sub-fixes:

  H1 — trigger raise → REFUSE Telegram + rollback + outcome="refused_open"
       (the actual BEFORE UPDATE trigger lives in
       `engine/migrations/v5.2.4_live_strategies_disable_open_position_guard.sql`
       and only runs against real Postgres; this unit test simulates the
       trigger by having the stubbed session raise SQLAlchemyError on
       DISABLE_STRATEGY_QUERY, then asserts the catch path fires).

  M1 — NULL-target Telegram warning is dedup'd via `should_send_null_target_warning`
       (alert_dedup window=1440 minutes). First call returns True
       (Telegram fires), second call within window returns False (suppressed).
       Fail-OPEN: `_alert_should_fire_sync` raising returns True (Telegram fires).
       The dedup call is the SYNC helper (`should_fire_sync`) — wrapping the
       async `should_fire` in `asyncio.run()` per account reused asyncpg pool
       connections across closed event loops and failed the dedup OPEN.

  M3 — `send_telegram` does NOT include `parse_mode` in the POST payload.
       A literal '<' character in the message body survives the path
       end-to-end (no Telegram 400). Verified by capturing the requests.post
       kwargs.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

# We rely on the real `sqlalchemy.exc` for `SQLAlchemyError` so the catch
# path matches production. Skip the whole module cleanly if sqlalchemy isn't
# installed in the runner's venv.
try:
    from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
except ImportError:  # pragma: no cover — only fires in stripped envs
    pytest.skip("sqlalchemy not installed", allow_module_level=True)

# Stub `src.database.connection` and `src.crosstrade.*` BEFORE importing the
# module under test — these pull psycopg / httpx etc. that aren't needed for
# the logic we're testing.
_stub_db = type(sys)("src.database.connection")
_stub_db.get_db = lambda: MagicMock()
sys.modules.setdefault("src.database.connection", _stub_db)

for sub in ("auth", "client", "trading"):
    name = f"src.crosstrade.{sub}"
    if name not in sys.modules:
        mod = type(sys)(name)
        if sub == "auth":
            mod.CrossTradeAuth = MagicMock
        elif sub == "client":
            mod.CrossTradeAPIError = type("CrossTradeAPIError", (Exception,), {})
            mod.CrossTradeClient = MagicMock
        elif sub == "trading":
            mod.CrossTradeTrader = MagicMock
        sys.modules[name] = mod

# `_alert_dedup` is the real module — we patch its `should_fire_sync` (exposed
# on the monitor as `_alert_should_fire_sync`) inline per-test.

from src.jobs import eval_threshold_monitor as etm  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _args(**kwargs) -> argparse.Namespace:
    """Build an args namespace with the defaults the monitor expects."""
    defaults = dict(dry_run=False, no_telegram=False, no_crosstrade=True)
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class _FakeSession:
    """Records execute(...) calls; returns canned rows or raises."""

    def __init__(
        self,
        strategies: list[dict] | None = None,
        update_rowcount: int = 1,
        transition_update_rowcount: int = 1,
        raise_on_disable: bool = False,
        pending_transition_id: int | None = None,
        sibling_accounts: list[SimpleNamespace] | None = None,
        locked_strategies: list[SimpleNamespace] | None = None,
        audit_rows: dict[int, SimpleNamespace] | None = None,
        latest_snapshot: SimpleNamespace | None = None,
    ):
        self.strategies = strategies or []
        self.update_rowcount = update_rowcount
        self.transition_update_rowcount = transition_update_rowcount
        self.raise_on_disable = raise_on_disable
        self.pending_transition_id = pending_transition_id
        self.sibling_accounts = sibling_accounts or []
        self.locked_strategies = locked_strategies or []
        self.audit_rows = audit_rows or {}
        now = etm.dt.datetime.now(etm.dt.timezone.utc)
        self.latest_snapshot = latest_snapshot or SimpleNamespace(
            id=701,
            cash_value=60000,
            observed_at=now,
            received_at=now,
        )
        self.calls: list[str] = []  # SQL-text fragments for assertions
        self.committed = False
        self.rolled_back = False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append(sql)
        # Match by SQL substring rather than the bound `text()` object.
        if "FROM live_strategies ls" in sql:
            class _Result:
                def __init__(self, rows):
                    self._rows = rows

                def fetchall(self_):
                    return [
                        SimpleNamespace(_mapping=dict(r)) for r in self_._rows
                    ]

            return _Result(self.strategies)
        if "pg_advisory_xact_lock" in sql:
            return SimpleNamespace(rowcount=1)
        if "SELECT id, cash_value, observed_at, received_at" in sql:
            return SimpleNamespace(fetchone=lambda: self.latest_snapshot)
        if "SELECT id FROM prop_farm_accounts" in sql and "FOR UPDATE" in sql:
            return SimpleNamespace(fetchall=lambda: self.sibling_accounts)
        if "SELECT id, status" in sql and "FROM prop_farm_accounts" in sql:
            return SimpleNamespace(fetchall=lambda: self.sibling_accounts)
        if "SELECT id, sim_account_id, is_enabled" in sql:
            return SimpleNamespace(fetchall=lambda: self.locked_strategies)
        if "FROM live_strategies_audit" in sql:
            strategy_id = int((params or {})["strategy_id"])
            return SimpleNamespace(fetchone=lambda: self.audit_rows.get(strategy_id))
        if "SELECT id FROM eval_auto_transitions" in sql and "FOR UPDATE" in sql:
            pending = (
                SimpleNamespace(id=self.pending_transition_id)
                if self.pending_transition_id is not None
                else None
            )
            return SimpleNamespace(fetchone=lambda: pending)
        if "SELECT 1" in sql and "FROM eval_auto_transitions" in sql:
            return SimpleNamespace(fetchone=lambda: None)
        if "UPDATE prop_farm_accounts" in sql:
            return SimpleNamespace(rowcount=self.update_rowcount)
        if "UPDATE live_strategies" in sql:
            if self.raise_on_disable:
                raise SQLAlchemyError(
                    "gotcha_83_violation: cannot disable live_strategies.id=42 "
                    "— 1 open live_positions row(s) exist"
                )
            return SimpleNamespace(rowcount=1)
        if "txid_current()" in sql:
            return SimpleNamespace(fetchone=lambda: SimpleNamespace(txid=555))
        if "UPDATE eval_auto_transitions" in sql:
            return SimpleNamespace(rowcount=self.transition_update_rowcount)
        if "INSERT INTO eval_auto_transitions" in sql:
            return SimpleNamespace(fetchone=lambda: SimpleNamespace(id=91))
        return SimpleNamespace(rowcount=0)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


# ---------------------------------------------------------------------------
# H1 — trigger raise on DISABLE → catch path
# ---------------------------------------------------------------------------

def test_h1_trigger_raise_returns_refused_open_and_rolls_back():
    """Simulates the gotcha-#83 BEFORE UPDATE trigger raising during the
    per-strategy DISABLE loop. handle_eval_pass MUST:
      - rollback the transaction (MARK_EVAL_PASSED is also undone)
      - emit a REFUSE-TRIGGER Telegram naming the failure
      - return "refused_open" so the counter increments visibly
    """
    # Strategies snapshot shows zero open positions at Gate A (the TOCTOU
    # window opens a NEW position between Gate A and the disable UPDATE).
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(strategies=strategies, raise_on_disable=True)
    row = {
        "id": 1,
        "account_name": "BX103090-04",
        "firm": "Bulenox",
        "sim_account_id": 7,
    }
    sent = []

    with patch.object(etm, "send_telegram", lambda msg, no_tg: sent.append(msg)):
        outcome = etm.handle_eval_pass(
            session, row, etm.Decimal("60000"), etm.Decimal("60000"),
            trader=None, args=_args(),
        )

    assert outcome == "refused_open"
    assert session.rolled_back is True
    assert session.committed is False
    assert len(sent) == 1, "exactly one REFUSE-TRIGGER Telegram"
    assert "REFUSED" in sent[0]
    assert "gotcha-#83" in sent[0] or "gotcha_83" in sent[0]
    assert "BX103090-04" in sent[0]


def test_h1_no_trigger_raise_completes_normally():
    """Same setup but no trigger raise — normal pass workflow runs."""
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(strategies=strategies, raise_on_disable=False)
    row = {
        "id": 1,
        "account_name": "BX103090-04",
        "firm": "Bulenox",
        "sim_account_id": 7,
    }
    sent = []
    with patch.object(etm, "send_telegram", lambda msg, no_tg: sent.append(msg)):
        outcome = etm.handle_eval_pass(
            session, row, etm.Decimal("60000"), etm.Decimal("60000"),
            trader=None, args=_args(),
        )

    assert outcome == "passed"
    assert session.committed is True
    assert session.rolled_back is False


def test_post_pass_residual_position_pages_without_account_flatten():
    session = _FakeSession(strategies=[])
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
    }
    trader = SimpleNamespace(flatten_account=AsyncMock())
    broker_reads = AsyncMock(side_effect=[
        (True, None),
        (False, "open broker positions: NQ JUN26 net=1"),
    ])
    sent = []

    with (
        patch.object(etm, "confirm_broker_flat", broker_reads),
        patch.object(
            etm, "confirm_broker_orders_clear", AsyncMock(return_value=(True, None)),
        ) as order_read,
        patch.object(etm, "send_postpass_exposure_page", lambda _aid, msg, _quiet: sent.append(msg) or True),
        patch.object(etm, "send_telegram", lambda msg, _: sent.append(msg)),
    ):
        outcome = etm.handle_eval_pass(
            session,
            row,
            etm.Decimal("53000"),
            etm.Decimal("53000"),
            trader=trader,
            args=_args(no_crosstrade=False),
        )

    assert outcome == "passed"
    assert session.committed is True
    assert broker_reads.await_count == 2
    assert order_read.await_args_list == [
        call(trader, "APEX2573690000058"),
        call(trader, "APEX2573690000058"),
    ]
    trader.flatten_account.assert_not_awaited()
    assert any("POST-PASS BROKER EXPOSURE" in message for message in sent)
    assert any("no automatic close was sent" in message for message in sent)


def test_post_pass_working_order_check_is_strict_and_account_scoped():
    trader = SimpleNamespace(
        get_orders=AsyncMock(return_value=[{"account": "APEX2573690000058", "instrument": "NQ JUN26"}])
    )

    clear, error = asyncio.run(
        etm.confirm_broker_orders_clear(trader, "APEX2573690000058")
    )

    assert clear is False
    assert error == "working broker orders: 1"
    trader.get_orders.assert_awaited_once_with(
        account_name="APEX2573690000058", raise_on_degraded=True,
    )


def test_eval_pass_gate_defers_when_flat_account_has_working_entry_order():
    trader = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        get_orders=AsyncMock(return_value=[{
            "account": "APEX2573690000058", "instrument": "NQ JUN26",
        }]),
    )
    session = _FakeSession(strategies=[])
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
    }
    sent = []

    with patch.object(etm, "send_telegram", lambda msg, _: sent.append(msg)):
        outcome = etm.handle_eval_pass(
            session,
            row,
            etm.Decimal("53000"),
            etm.Decimal("53000"),
            trader=trader,
            args=_args(no_crosstrade=False),
        )

    assert outcome == "deferred_broker_open"
    assert session.committed is False
    assert session.rolled_back is False
    trader.get_positions.assert_awaited_once_with(
        account_name="APEX2573690000058", raise_on_degraded=True,
    )
    trader.get_orders.assert_awaited_once_with(
        account_name="APEX2573690000058", raise_on_degraded=True,
    )
    assert sent and "working broker orders: 1" in sent[0]


# ---------------------------------------------------------------------------
# #1580 — settled-cash graduation and automatic false-pass reconciliation
# ---------------------------------------------------------------------------

def test_1580_snapshot_after_transition_requires_post_flatten_source_and_receive_times():
    triggered_at = etm.dt.datetime(
        2026, 8, 12, 14, 0, tzinfo=etm.dt.timezone.utc
    )
    flatten_confirmed_at = triggered_at + etm.dt.timedelta(seconds=30)
    settled_at = flatten_confirmed_at + etm.dt.timedelta(seconds=30)
    base = {
        "transition_id": 8,
        "snap_id": 101,
        "pre_trigger_snapshot_id": 100,
        "snap_observed_at": settled_at,
        "snap_received_at": settled_at,
        "transition_triggered_at": triggered_at,
        "transition_flatten_confirmed_at": flatten_confirmed_at,
    }
    assert etm.snapshot_is_after_transition(base) is True
    assert etm.snapshot_is_after_transition({**base, "snap_id": 100}) is False
    assert etm.snapshot_is_after_transition(
        {**base, "snap_received_at": flatten_confirmed_at}
    ) is False
    assert etm.snapshot_is_after_transition(
        {**base, "snap_observed_at": triggered_at}
    ) is False
    assert etm.snapshot_is_after_transition(
        {**base, "transition_flatten_confirmed_at": None}
    ) is False
    assert etm.snapshot_is_after_transition({"transition_id": None}) is True


def test_1580_pass_records_exact_settled_snapshot_and_disabled_ids():
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 0},
        {"id": 43, "is_enabled": False, "open_positions": 0},
    ]
    session = _FakeSession(strategies=strategies)
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
        "transition_id": 91,
        "snap_id": 701,
        "pre_trigger_snapshot_id": 700,
        "transition_triggered_at": etm.dt.datetime(
            2026, 8, 12, 14, 0, tzinfo=etm.dt.timezone.utc
        ),
        "transition_flatten_confirmed_at": etm.dt.datetime(
            2026, 8, 12, 14, 1, tzinfo=etm.dt.timezone.utc
        ),
    }
    with patch.object(etm, "send_telegram", lambda *_: None):
        outcome = etm.handle_eval_pass(
            session, row, etm.Decimal("53000.00"), etm.Decimal("53000.00"),
            trader=None, args=_args(),
        )
    assert outcome == "passed"
    sql = "\n".join(session.calls)
    assert "SET status = 'eval_passed'" in sql
    assert "UPDATE eval_auto_transitions" in sql
    assert session.committed is True


def test_1580_pass_refuses_transition_created_after_initial_query():
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(strategies=strategies, pending_transition_id=92)
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
        "transition_id": None,
        "snap_id": 701,
    }

    outcome = etm.handle_eval_pass(
        session,
        row,
        etm.Decimal("53000.00"),
        etm.Decimal("53000.00"),
        trader=None,
        args=_args(),
    )

    assert outcome == "deferred_broker_error"
    assert session.rolled_back is True
    assert session.committed is False


def test_1580_pass_defers_when_locked_snapshot_falls_below_target():
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(
        strategies=strategies,
        latest_snapshot=SimpleNamespace(
            id=702,
            cash_value=etm.Decimal("52808.50"),
            observed_at=etm.dt.datetime.now(etm.dt.timezone.utc),
            received_at=etm.dt.datetime.now(etm.dt.timezone.utc),
        ),
    )
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
        "transition_id": None,
        "snap_id": 701,
    }

    outcome = etm.handle_eval_pass(
        session,
        row,
        etm.Decimal("53050.00"),
        etm.Decimal("53000.00"),
        trader=None,
        args=_args(),
    )

    assert outcome == "deferred_broker_error"
    assert session.rolled_back is True
    assert session.committed is False
    assert any("pg_advisory_xact_lock" in sql for sql in session.calls)


def test_1580_pass_rolls_back_when_transition_ownership_is_lost():
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(
        strategies=strategies, transition_update_rowcount=0
    )
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "sim_account_id": 7,
        "transition_id": 91,
        "snap_id": 701,
        "pre_trigger_snapshot_id": 700,
        "transition_triggered_at": etm.dt.datetime(
            2026, 8, 12, 14, 0, tzinfo=etm.dt.timezone.utc
        ),
        "transition_flatten_confirmed_at": etm.dt.datetime(
            2026, 8, 12, 14, 1, tzinfo=etm.dt.timezone.utc
        ),
    }
    sent = []
    with patch.object(etm, "send_telegram", lambda msg, _: sent.append(msg)):
        outcome = etm.handle_eval_pass(
            session,
            row,
            etm.Decimal("53000.00"),
            etm.Decimal("53000.00"),
            trader=None,
            args=_args(),
        )

    assert outcome == "deferred_broker_error"
    assert session.rolled_back is True
    assert session.committed is False
    assert any("TRANSITION RACE" in message for message in sent)


@pytest.mark.asyncio
async def test_1580_broker_flat_check_rejects_degraded_position_reads():
    trader = SimpleNamespace(get_positions=AsyncMock(return_value=[]))

    flat, error = await etm.confirm_broker_flat(trader, "APEX2573690000058")

    assert flat is True
    assert error is None
    trader.get_positions.assert_awaited_once_with(
        account_name="APEX2573690000058", raise_on_degraded=True
    )


@pytest.mark.asyncio
async def test_broker_gate_errors_do_not_return_exception_text():
    secret_url = "https://hooks.example/private?key=must-not-escape"
    position_trader = SimpleNamespace(
        get_positions=AsyncMock(side_effect=etm.CrossTradeAPIError(secret_url)),
    )
    flat, position_error = await etm.confirm_broker_flat(
        position_trader, "APEX2573690000058",
    )
    assert flat is False
    assert position_error == "crosstrade_get_positions_failed: CrossTradeAPIError"
    assert "must-not-escape" not in position_error

    order_trader = SimpleNamespace(
        get_orders=AsyncMock(side_effect=RuntimeError(secret_url)),
    )
    clear, order_error = await etm.confirm_broker_orders_clear(
        order_trader, "APEX2573690000058",
    )
    assert clear is False
    assert order_error == "crosstrade_get_orders_failed: RuntimeError"
    assert "must-not-escape" not in order_error


def test_1580_reconcile_refuses_manual_or_ambiguous_transition_shape():
    session = _FakeSession(strategies=[])
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "account_size": 50000,
        "profit_target_amount": 3000,
        "sim_account_id": 7,
        "transition_id": 91,
        "pass_txid": None,
        "disabled_strategy_ids": [],
        "snap_cash_value": etm.Decimal("52808.50"),
        "snap_id": 702,
    }
    sent = []
    with patch.object(etm, "send_telegram", lambda msg, _: sent.append(msg)):
        outcome = etm.reconcile_false_auto_pass(
            session, row, trader=None, args=_args()
        )
    assert outcome == "reconcile_ambiguous"
    assert session.committed is False
    assert len(sent) == 1
    assert "NEEDS OPERATOR" in sent[0]


def _fresh_below_target_snapshot(snapshot_id: int = 702) -> SimpleNamespace:
    return SimpleNamespace(
        id=snapshot_id,
        cash_value=etm.Decimal("52808.50"),
        observed_at=etm.dt.datetime.now(etm.dt.timezone.utc),
        received_at=etm.dt.datetime.now(etm.dt.timezone.utc),
    )


def test_1580_reconcile_refuses_other_passed_account_on_same_sim_master():
    session = _FakeSession(
        strategies=[],
        latest_snapshot=_fresh_below_target_snapshot(),
        sibling_accounts=[
            SimpleNamespace(id=1, status="eval_passed"),
            SimpleNamespace(id=2, status="eval_passed"),
        ],
        locked_strategies=[
            SimpleNamespace(id=42, sim_account_id=7, is_enabled=False)
        ],
        audit_rows={
            42: SimpleNamespace(
                txid=555, before_enabled=True, after_enabled=False
            )
        },
    )
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "account_size": 50000,
        "profit_target_amount": 3000,
        "sim_account_id": 7,
        "transition_id": 91,
        "pass_txid": 555,
        "disabled_strategy_ids": [42],
        "snap_cash_value": etm.Decimal("52808.50"),
        "snap_id": 702,
    }

    outcome = etm.reconcile_false_auto_pass(
        session, row, trader=None, args=_args()
    )

    assert outcome == "reconcile_ambiguous"
    assert session.rolled_back is True
    assert session.committed is False


def test_1580_reconcile_refuses_strategy_reassigned_to_another_sim_master():
    session = _FakeSession(
        strategies=[],
        latest_snapshot=_fresh_below_target_snapshot(),
        sibling_accounts=[SimpleNamespace(id=1, status="eval_passed")],
        locked_strategies=[
            SimpleNamespace(id=42, sim_account_id=99, is_enabled=False)
        ],
        audit_rows={
            42: SimpleNamespace(
                txid=555, before_enabled=True, after_enabled=False
            )
        },
    )
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "account_size": 50000,
        "profit_target_amount": 3000,
        "sim_account_id": 7,
        "transition_id": 91,
        "pass_txid": 555,
        "disabled_strategy_ids": [42],
        "snap_cash_value": etm.Decimal("52808.50"),
        "snap_id": 702,
    }

    outcome = etm.reconcile_false_auto_pass(
        session, row, trader=None, args=_args()
    )

    assert outcome == "reconcile_ambiguous"
    assert session.rolled_back is True
    assert session.committed is False


def test_1580_reconcile_defers_when_locked_snapshot_has_recovered_to_target():
    recovered = _fresh_below_target_snapshot(snapshot_id=703)
    recovered.cash_value = etm.Decimal("53000.00")
    session = _FakeSession(
        strategies=[],
        latest_snapshot=recovered,
        audit_rows={
            42: SimpleNamespace(
                txid=555, before_enabled=True, after_enabled=False
            )
        },
    )
    row = {
        "id": 1,
        "account_name": "APEX2573690000058",
        "firm": "Apex",
        "account_size": 50000,
        "profit_target_amount": 3000,
        "sim_account_id": 7,
        "transition_id": 91,
        "pass_txid": 555,
        "disabled_strategy_ids": [42],
        "snap_cash_value": etm.Decimal("52808.50"),
        "snap_id": 702,
    }

    outcome = etm.reconcile_false_auto_pass(
        session, row, trader=None, args=_args()
    )

    assert outcome == "reconcile_deferred_open"
    assert session.rolled_back is True
    assert session.committed is False
    assert any("pg_advisory_xact_lock" in sql for sql in session.calls)


def test_1580_queries_exclude_manual_and_legacy_rows_from_auto_reconcile():
    reconcile_sql = str(etm.RECONCILE_CANDIDATES_QUERY)
    legacy_sql = str(etm.LEGACY_FALSE_PASS_QUERY)
    assert "eval_auto_transitions" in reconcile_sql
    assert "state = 'passed'" in reconcile_sql
    assert "eval_manual_overrides" in reconcile_sql
    assert "NOT EXISTS" in reconcile_sql
    assert "eval_auto_transitions" in legacy_sql
    assert "eval_manual_overrides" in legacy_sql


# ---------------------------------------------------------------------------
# M1 — NULL-target Telegram dedup
# ---------------------------------------------------------------------------

def test_m1_dedup_first_call_returns_true():
    """First fire — alert_dedup says should_fire=True → helper returns True."""
    def _fire(alert_type, subject_id, window_minutes):
        return True

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        assert etm.should_send_null_target_warning(account_id=99, no_telegram=False) is True


def test_m1_dedup_second_call_within_window_returns_false():
    """Suppressed — alert_dedup says should_fire=False → helper returns False."""
    def _fire(alert_type, subject_id, window_minutes):
        return False

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        assert etm.should_send_null_target_warning(account_id=99, no_telegram=False) is False


def test_m1_dedup_window_is_24h():
    """Validate the helper passes window_minutes=1440 (24h) not the default 60."""
    captured = {}

    def _fire(alert_type, subject_id, window_minutes):
        captured["alert_type"] = alert_type
        captured["subject_id"] = subject_id
        captured["window_minutes"] = window_minutes
        return True

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        etm.should_send_null_target_warning(account_id=99, no_telegram=False)
    assert captured["window_minutes"] == 24 * 60
    assert captured["alert_type"] == "eval_monitor_null_target"
    assert captured["subject_id"] == "pfa:99"


def test_m1_dedup_no_telegram_short_circuits():
    """--no-telegram → never even consult alert_dedup."""
    called = {"hit": False}

    def _fire(alert_type, subject_id, window_minutes):
        called["hit"] = True
        return True

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        assert etm.should_send_null_target_warning(account_id=99, no_telegram=True) is False
    assert called["hit"] is False, "no_telegram must short-circuit before alert_dedup"


def test_m1_dedup_fail_open_on_alert_dedup_exception():
    """If alert_dedup raises, fail OPEN (return True) — better duplicate than miss."""
    def _fire(alert_type, subject_id, window_minutes):
        raise RuntimeError("simulated alert_dedup outage")

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        assert etm.should_send_null_target_warning(account_id=99, no_telegram=False) is True


def test_m1_dedup_uses_sync_helper_not_asyncio_run():
    """Regression (2026-05-28 NULL-target spam): the dedup helper MUST be the
    SYNC `should_fire_sync`, never the async `should_fire` wrapped in
    `asyncio.run()`. Wrapping async-per-account reused asyncpg pool
    connections across closed event loops ("got Future attached to a
    different loop"), failing the dedup OPEN for every account after the
    first → re-alert every 5 min, never persisting a dedup row.
    """
    import inspect
    from src.live import _alert_dedup

    # The monitor's dedup alias is the sync helper, by identity.
    assert etm._alert_should_fire_sync is _alert_dedup.should_fire_sync
    # And it is genuinely synchronous — not a coroutine function.
    assert not inspect.iscoroutinefunction(etm._alert_should_fire_sync), (
        "dedup helper must be sync; an async helper wrapped in asyncio.run() "
        "per account is the bug this test guards against"
    )
    # The handler must call it directly (no asyncio.run in the warning path):
    # two sequential calls for two different accounts both return cleanly.
    calls = []

    def _fire(alert_type, subject_id, window_minutes):
        calls.append(subject_id)
        return True

    with patch.object(etm, "_alert_should_fire_sync", _fire):
        assert etm.should_send_null_target_warning(account_id=26, no_telegram=False) is True
        assert etm.should_send_null_target_warning(account_id=27, no_telegram=False) is True
    assert calls == ["pfa:26", "pfa:27"]


# ---------------------------------------------------------------------------
# M3 — parse_mode HTML dropped from Telegram payload
# ---------------------------------------------------------------------------

def test_m3_send_telegram_drops_parse_mode():
    """send_telegram MUST NOT include parse_mode in the POST kwargs.

    A raw `<` from a CrossTrade error body / instrument name would
    otherwise cause Telegram to return 400 (Bad Request) and the alert
    would silently go missing.
    """
    captured = {}

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["data"] = request.data
        captured["timeout"] = timeout
        return _FakeResp()

    with patch.object(etm, "TELEGRAM_BOT_TOKEN", "xxx"), \
         patch.object(etm, "TELEGRAM_CHAT_ID", "111"):
        # `send_telegram` routes through scripts.notify, whose durable audit
        # and secondary sink are unrelated to this payload-shape regression.
        # Keep this test hermetic: never reach the local or production DB or
        # spawn the Buzz notifier.
        scripts_dir = etm.os.path.abspath(
            etm.os.path.join(etm.os.path.dirname(__file__), "../../scripts")
        )
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import notify as notification

        with patch.object(notification, "_load_telegram_environment", lambda: None), \
             patch.dict(notification.os.environ, {
                 "TELEGRAM_BOT_TOKEN": "xxx", "TELEGRAM_CHAT_ID": "111",
             }), \
             patch.object(notification.urlrequest, "urlopen", _fake_urlopen), \
             patch.object(notification, "_append_alert_fire", lambda **_row: True), \
             patch.object(notification, "_send_buzz_alert", lambda *_args, **_kwargs: None):
            etm.send_telegram(
                "instrument <NQ.v.0> failed: <oops>",
                no_telegram=False,
            )

    assert captured, "requests.post must have been called"
    from urllib.parse import parse_qs

    payload = parse_qs(captured["data"].decode())
    assert "parse_mode" not in payload, (
        "M3 regression: parse_mode reappeared in Telegram payload — "
        "an unescaped '<' in user-controlled strings will 400 the request"
    )
    # The raw '<' must survive end-to-end (no escaping done client-side
    # since the issue spec said 'drop is simpler').
    assert "<NQ.v.0>" in payload["text"][0]
    assert "<oops>" in payload["text"][0]


def test_passed_account_scan_retries_missing_audit_and_rate_limits_delivered_pages():
    row_data = {"id": 17, "account_name": "A<1>", "firm": "F", "recently_delivered": False}
    row = SimpleNamespace(_mapping=row_data)

    class _PendingSession:
        def __init__(self):
            self.sql = ""

        def execute(self, stmt):
            self.sql = str(stmt)
            return SimpleNamespace(fetchall=lambda: [row])

    session = _PendingSession()
    sent = []

    async def _unclear(_trader, _account):
        return False, "working broker orders: 1"

    with patch.object(etm, "confirm_eval_pass_broker_clear", _unclear), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, no_tg: sent.append((aid, msg)) or False):
        attempts = etm.retry_pending_postpass_pages(session, object(), False)

    assert attempts == 1
    assert "alert_fires" in session.sql and "pfa.status = 'eval_passed'" in session.sql
    assert "pfa.status = 'pa_pending'" in session.sql
    assert "pfa.eval_pass_date >= ((NOW() AT TIME ZONE 'UTC')::date - 1)" in session.sql
    assert "pfa.status = 'pa_active'" not in session.sql
    assert "ORDER BY af.fired_at DESC, af.id DESC" in session.sql
    assert "latest.delivered AND latest.fired_at >= NOW() - INTERVAL '1 hour'" in session.sql
    assert sent[0][0] == 17 and "NEEDS OPERATOR" in sent[0][1]

    async def _clear(_trader, _account):
        return True, None

    with patch.object(etm, "confirm_eval_pass_broker_clear", _clear), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, no_tg: sent.append((aid, msg)) or True):
        assert etm.retry_pending_postpass_pages(session, object(), False) == 1
    assert len(sent) == 1  # flat strict reads resolve without requiring another page

    async def _unclear(_trader, _account):
        return False, "working broker orders: 1"

    row_data["recently_delivered"] = True
    with patch.object(etm, "confirm_eval_pass_broker_clear", _unclear), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, no_tg: sent.append((aid, msg)) or True):
        assert etm.retry_pending_postpass_pages(session, object(), False) == 1
    assert len(sent) == 1  # confirmed delivery rate-limits another page for one hour


def test_explicit_no_telegram_still_records_retryable_critical_fire(monkeypatch):
    captured = {}
    fake_notify = lambda *args, **kwargs: captured.update(kwargs) or False
    fake_module = SimpleNamespace(notify=fake_notify)
    with patch.dict(sys.modules, {"notify": fake_module}):
        delivered = etm.send_postpass_exposure_page(17, "critical", no_telegram=True)

    assert delivered is False
    assert captured["suppress_telegram"] is True


def test_undelivered_historical_page_is_replayed_when_current_reads_are_flat():
    page_time = etm.dt.datetime(2026, 9, 28, 12, tzinfo=etm.dt.timezone.utc)
    row = SimpleNamespace(_mapping={
        "id": 17, "account_name": "A1", "firm": "Apex", "status": "eval_passed",
        "latest_page_delivered": False, "latest_page_at": page_time,
        "recently_delivered": False,
    })
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [row]))
    sent = []

    async def _flat(_trader, _account):
        return True, None

    with patch.object(etm, "confirm_eval_pass_broker_clear", _flat), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: sent.append((aid, msg)) or True):
        etm.retry_pending_postpass_pages(session, object(), False)

    assert len(sent) == 1 and sent[0][0] == 17
    assert "PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED" in sent[0][1]
    assert "Current strict account reads are flat" in sent[0][1]
    assert "NEEDS OPERATOR" not in sent[0][1]
    assert page_time.isoformat() in sent[0][1]


def test_ct_unavailable_does_not_false_page_passed_rows_but_replays_historical_failure():
    def _row(latest_delivered):
        return SimpleNamespace(_mapping={
            "id": 21, "account_name": "A2", "firm": "Apex", "status": "eval_passed",
            "latest_page_delivered": latest_delivered, "latest_page_at": None,
            "recently_delivered": False,
        })

    pages = []
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [_row(None)]))
    with patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, None, False)
    assert len(pages) == 1
    assert "BROKER STATE COULD NOT BE VERIFIED" in pages[0]
    assert "CrossTrade client unavailable" in pages[0]
    assert "BROKER EXPOSURE NEEDS OPERATOR" not in pages[0]
    pages.clear()

    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [_row(False)]))
    with patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, None, False)
    assert len(pages) == 1
    assert "PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED" in pages[0]
    assert "CrossTrade client unavailable" in pages[0]
    assert "BROKER EXPOSURE NEEDS OPERATOR" not in pages[0]


def test_later_active_trade_with_old_undelivered_page_is_historical_not_postpass_exposure():
    row = SimpleNamespace(_mapping={
        "id": 29, "account_name": "PA-ACTIVE", "firm": "Apex", "status": "pa_active",
        "latest_page_delivered": False,
        "latest_page_at": etm.dt.datetime(2026, 9, 27, tzinfo=etm.dt.timezone.utc),
        "recently_delivered": False,
    })
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [row]))
    pages = []

    async def _later_trade(_trader, _account):
        return False, "open broker positions: ES net=1"

    with patch.object(etm, "confirm_eval_pass_broker_clear", _later_trade), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, object(), False)

    assert len(pages) == 1
    assert "PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED" in pages[0]
    assert "Current account status: pa_active" in pages[0]
    assert "may reflect later trading" in pages[0]
    assert "POST-PASS BROKER EXPOSURE NEEDS OPERATOR" not in pages[0]


def test_current_degraded_ct_read_is_not_reported_as_proven_exposure():
    row = SimpleNamespace(_mapping={
        "id": 30, "account_name": "A3", "firm": "Apex", "status": "eval_passed",
        "latest_page_delivered": None, "latest_page_at": None,
        "recently_delivered": False,
    })
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [row]))
    pages = []

    async def _degraded(_trader, _account):
        return False, "crosstrade_get_positions_failed: TimeoutError"

    with patch.object(etm, "confirm_eval_pass_broker_clear", _degraded), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, object(), False)

    assert len(pages) == 1
    assert "BROKER STATE COULD NOT BE VERIFIED" in pages[0]
    assert "No conclusion about flatness or exposure is implied" in pages[0]
    assert "BROKER EXPOSURE NEEDS OPERATOR" not in pages[0]


def test_mixed_ct_error_and_working_order_reason_still_proves_nonflat():
    mixed = "crosstrade_get_positions_failed: TimeoutError; working broker orders: 1"
    assert etm.postpass_broker_nonflat_proven(mixed)
    page = etm.postpass_broker_page("A1", "Apex", mixed)
    assert "BROKER EXPOSURE NEEDS OPERATOR" in page
    assert "No conclusion about flatness or exposure is implied" not in page


def test_broker_exception_is_critically_logged_before_recent_delivery_debounce(caplog):
    row = SimpleNamespace(_mapping={
        "id": 35, "account_name": "A35", "firm": "Apex", "status": "eval_passed",
        "latest_page_delivered": True, "latest_page_at": None,
        "recently_delivered": True,
    })
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [row]))
    pages = []

    async def _raises(_trader, _account):
        raise TimeoutError("must not log exception contents")

    with patch.object(etm, "confirm_eval_pass_broker_clear", _raises), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, object(), False)

    assert pages == []  # recent delivered page still suppresses a duplicate
    assert any(
        "postpass_broker_verification_exception: account_id=35 exception_type=TimeoutError" in record.message
        for record in caplog.records
    )
    assert all("must not log exception contents" not in record.message for record in caplog.records)


def test_retry_row_failure_does_not_block_later_accounts():
    rows = [
        SimpleNamespace(_mapping={"id": 1, "account_name": "BAD", "firm": "Apex", "status": "eval_passed", "latest_page_delivered": None, "latest_page_at": None, "recently_delivered": False}),
        SimpleNamespace(_mapping={"id": 2, "account_name": "GOOD", "firm": "Apex", "status": "eval_passed", "latest_page_delivered": None, "latest_page_at": None, "recently_delivered": False}),
    ]
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: rows))
    pages = []

    async def _verify(_trader, account_name):
        if account_name == "BAD":
            raise RuntimeError("test")
        return False, "working broker orders: 1"

    with patch.object(etm, "confirm_eval_pass_broker_clear", _verify), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append((aid, msg)) or True):
        assert etm.retry_pending_postpass_pages(session, object(), False) == 2
    assert [aid for aid, _msg in pages] == [1, 2]
    assert "BROKER STATE COULD NOT BE VERIFIED" in pages[0][1]


def test_notify_exception_for_one_retry_row_does_not_block_later_accounts():
    rows = [
        SimpleNamespace(_mapping={"id": 1, "account_name": "A1", "firm": "Apex", "status": "eval_passed", "latest_page_delivered": None, "latest_page_at": None, "recently_delivered": False}),
        SimpleNamespace(_mapping={"id": 2, "account_name": "A2", "firm": "Apex", "status": "eval_passed", "latest_page_delivered": None, "latest_page_at": None, "recently_delivered": False}),
    ]
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: rows))
    pages = []

    async def _nonflat(_trader, _account):
        return False, "open broker positions: ES net=1"

    def _notify(account_id, message, _quiet):
        if account_id == 1:
            raise RuntimeError("sink unavailable")
        pages.append(account_id)
        return True

    with patch.object(etm, "confirm_eval_pass_broker_clear", _nonflat), \
         patch.object(etm, "send_postpass_exposure_page", _notify):
        assert etm.retry_pending_postpass_pages(session, object(), False) == 2
    assert pages == [2]


def test_failed_current_page_for_eval_pass_keeps_urgent_exposure_wording():
    row = SimpleNamespace(_mapping={
        "id": 17, "account_name": "EVAL-17", "firm": "Apex", "status": "eval_passed",
        "latest_page_delivered": False,
        "latest_page_at": etm.dt.datetime(2026, 9, 28, tzinfo=etm.dt.timezone.utc),
        "recently_delivered": False,
    })
    session = SimpleNamespace(execute=lambda _stmt: SimpleNamespace(fetchall=lambda: [row]))
    pages = []

    async def _open(_trader, _account):
        return False, "open broker positions: MES short 1"

    with patch.object(etm, "confirm_eval_pass_broker_clear", _open), \
         patch.object(etm, "send_postpass_exposure_page", lambda aid, msg, quiet: pages.append(msg) or True):
        etm.retry_pending_postpass_pages(session, object(), False)

    assert len(pages) == 1
    assert "STILL REQUIRES ACTION" in pages[0]
    assert "Current strict broker reads confirm non-flat state" in pages[0]
    assert "may reflect later trading" not in pages[0]


def test_retry_query_failure_rolls_back_before_threshold_fetch():
    class _BrokenSession:
        def __init__(self):
            self.statements = []
            self.did_rollback = False

        def execute(self, stmt, _params=None):
            sql = str(stmt)
            self.statements.append(sql)
            if "LEFT JOIN LATERAL" in sql and "alert_fires" in sql:
                raise RuntimeError("query unavailable")
            return SimpleNamespace(fetchall=lambda: [])

        def rollback(self):
            self.did_rollback = True

    session = _BrokenSession()
    with patch.object(etm, "get_db", lambda: contextlib.nullcontext(session)):
        assert etm.run(_args(no_crosstrade=True)) == 1

    assert session.did_rollback
    assert any("FROM prop_farm_accounts pfa" in sql for sql in session.statements)
