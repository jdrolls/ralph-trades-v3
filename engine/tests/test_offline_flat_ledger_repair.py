import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import repair_flat_native_positions as repair


class _RawGlobalClient:
    def __init__(self, payloads=None, error=None):
        self.payloads = payloads or {
            "/positions": {"success": True, "count": 0, "positions": []},
            "/orders": {"success": True, "count": 0, "orders": []},
        }
        self.error = error
        self.calls = []

    async def get(self, path):
        self.calls.append(path)
        if self.error:
            raise self.error
        return self.payloads[path]


def test_two_strict_flat_snapshots_validate_raw_global_envelopes_serially():
    client = _RawGlobalClient()
    ok, reason, snapshot_at = asyncio.run(repair._two_strict_flat_snapshots(
        client, interval_s=0,
    ))
    assert ok
    assert snapshot_at is not None
    assert "count-validated" in reason
    assert client.calls == ["/positions", "/orders", "/positions", "/orders"]


@pytest.mark.parametrize(
    "positions,orders",
    [
        ([{"instrument": "YM DEC26", "account": "SimRalph-100"}], []),
        ([], [{"instrument": "YM DEC26", "account": "SimRalph-100"}]),
    ],
    ids=["broker-position-open", "working-root-order"],
)
def test_two_strict_snapshots_refuse_any_global_exposure_or_working_order(positions, orders):
    client = _RawGlobalClient(payloads={
        "/positions": {"success": True, "count": len(positions), "positions": positions},
        "/orders": {"success": True, "count": len(orders), "orders": orders},
    })
    ok, reason, snapshot_at = asyncio.run(repair._two_strict_flat_snapshots(
        client, interval_s=0,
    ))
    assert not ok
    assert snapshot_at is None
    assert "global snapshot" in reason
    assert len(client.calls) == 2


def test_two_strict_snapshots_fail_closed_on_degraded_read():
    client = _RawGlobalClient(error=RuntimeError("redacted"))
    ok, reason, snapshot_at = asyncio.run(repair._two_strict_flat_snapshots(
        client, interval_s=0,
    ))
    assert not ok
    assert snapshot_at is None
    assert "RuntimeError" in reason
    assert "redacted" not in reason


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/positions", {"success": True, "positions": []}),
        ("/positions", {"success": False, "positions": [], "count": 0}),
        ("/positions", {"success": True, "positions": [], "count": 1}),
        ("/orders", {"success": True, "orders": []}),
        ("/orders", {"success": True, "orders": [], "count": 1}),
    ],
    ids=["missing-position-count", "position-not-success", "position-count-mismatch",
         "missing-order-count", "order-count-mismatch"],
)
def test_two_strict_snapshots_fail_closed_on_incomplete_envelope(path, payload):
    payloads = {
        "/positions": {"success": True, "count": 0, "positions": []},
        "/orders": {"success": True, "count": 0, "orders": []},
    }
    payloads[path] = payload
    client = _RawGlobalClient(payloads=payloads)
    ok, reason, snapshot_at = asyncio.run(repair._two_strict_flat_snapshots(
        client, interval_s=0,
    ))
    assert not ok
    assert snapshot_at is None
    assert "snapshot 1 failed" in reason


def test_cli_requires_explicit_ids_and_typed_apply_confirmation():
    with pytest.raises(SystemExit):
        repair._parse_args([])
    with pytest.raises(SystemExit):
        repair._parse_args(["--strategy-id", "491", "--apply", "--operator", "ops"])
    args = repair._parse_args([
        "--strategy-id", "491", "--apply", "--operator", "ops",
        "--confirm", repair.CONFIRMATION,
    ])
    assert args.apply
    assert args.strategy_id == [491]
    with pytest.raises(SystemExit):
        repair._parse_args(["--strategy-id", "491", "--service-unit", "other.service"])


class _DbRow:
    def __init__(self, **values):
        self._mapping = values
        self.__dict__.update(values)


def test_candidate_load_requires_account_contract_and_unique_seat(monkeypatch):
    candidate = _DbRow(
        strategy_id=491, strategy_winner_id="winner-1",
        sim_account_id=100,
        current_position=-1, daily_pnl=0.0, total_pnl=0.0,
        last_trade_date=None, last_signal_time=None, orphan_quarantined_at=None,
        recovery_suppressed=True, broker_account="SimRalph-100",
        instrument_id="YM.v.0", point_value=5.0, position_id=21720,
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        quantity=-1, opened_at=object(), avg_entry_price=51795.0, close_reason=None,
    )
    peer = SimpleNamespace(live_strategy_id=491, contract_symbol="YM DEC26")
    db = MagicMock()
    db.execute.side_effect = [
        SimpleNamespace(fetchall=lambda: [candidate]),
        SimpleNamespace(fetchall=lambda: [peer]),
    ]
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(repair, "get_db", lambda: context)

    loaded, reason = repair._load_candidate(491)
    assert loaded.position_id == 21720
    assert reason == "candidate loaded"
    peer_sql = " ".join(str(db.execute.call_args_list[1].args[0]).split())
    assert "LOWER(BTRIM(COALESCE(NULLIF(BTRIM(lp.effective_account), '')" in peer_sql


@pytest.mark.parametrize(
    "account,contract",
    [("   ", "YM DEC26"), ("SimRalph-else", "YM DEC26"),
     ("SimRalph-100", "MYM DEC26"), ("SimRalph-100", "")],
)
def test_candidate_load_fails_closed_on_blank_or_mismatched_identity(
    monkeypatch, account, contract,
):
    candidate = _DbRow(
        strategy_id=491, current_position=-1, daily_pnl=0.0, total_pnl=0.0,
        last_trade_date=None, last_signal_time=None, orphan_quarantined_at=None,
        recovery_suppressed=True, broker_account="SimRalph-100",
        instrument_id="YM.v.0", point_value=5.0, position_id=21720,
        contract_symbol=contract, effective_account=account,
        quantity=-1, opened_at=object(), avg_entry_price=51795.0, close_reason=None,
    )
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = [candidate]
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(repair, "get_db", lambda: context)

    loaded, reason = repair._load_candidate(491)
    assert loaded is None
    assert "account" in reason or "contract" in reason
    assert db.execute.call_count == 1


def test_commit_is_atomic_cas_audited_strategy_update(monkeypatch):
    from datetime import date, datetime, timezone

    candidate = SimpleNamespace(
        strategy_id=491, strategy_winner_id="winner-1",
        sim_account_id=100,
        position_id=21720, quantity=-1,
        avg_entry_price=51795.0, point_value=5.0, daily_pnl=-20.0,
        total_pnl=120.0, last_trade_date=date(2026, 9, 29), last_signal_time=None,
        opened_at=datetime(2026, 9, 29, 13, 30, 12),
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        broker_account="SimRalph-100", instrument_id="YM.v.0",
        orphan_quarantined_at=None, recovery_suppressed=False,
        close_reason="sl_overlap_flatten",
    )
    locked = SimpleNamespace(
        id=21720, quantity=-1, opened_at=candidate.opened_at,
        avg_entry_price=51795.0, contract_symbol="YM DEC26",
        effective_account="SimRalph-100", current_position=-1,
        daily_pnl=-20.0, total_pnl=120.0, last_trade_date=candidate.last_trade_date,
        orphan_quarantined_at=None, recovery_suppressed=False,
        broker_account="SimRalph-100",
        strategy_winner_id="winner-1", sim_account_id=100,
        instrument_id="YM.v.0", point_value=5.0,
        close_reason="sl_overlap_flatten",
    )
    db = MagicMock()
    calls = []
    execution_order = []

    def execute(statement, params=None):
        params = params or {}
        sql = " ".join(str(statement).split())
        calls.append((sql, params))
        execution_order.append(sql)
        result = MagicMock()
        if "FOR UPDATE OF lp, ls" in sql:
            result.fetchone.return_value = locked
        elif sql.startswith("UPDATE live_positions"):
            result.rowcount = 1
        elif sql.startswith("UPDATE live_strategies"):
            result.rowcount = 1
        elif "FROM live_strategies_audit" in sql:
            result.fetchone.return_value = (1,)
        return result

    db.execute.side_effect = execute
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(repair, "get_db", lambda: context)
    monkeypatch.setattr(
        repair, "_service_is_inactive",
        lambda: execution_order.append("service-check") or True,
    )
    monkeypatch.setattr(repair.time, "monotonic", lambda: 100.0)

    receipt = SimpleNamespace(
        price=51795.0, exit_day=date(2026, 9, 29),
        exit_at=datetime(2026, 9, 29, 13, 34, 4, tzinfo=timezone.utc),
        order_id="native-exit", fill_ids=[48738], event_id=5,
        entry_fill_id=48720, entry_order_id=321, entry_event_id=4,
    )
    repair._commit_one(candidate, receipt, "operator-test", snapshot_at=100.0)

    statements = [sql for sql, _params in calls]
    assert any("FOR UPDATE OF lp, ls" in sql for sql in statements)
    assert "SET LOCAL lock_timeout = '5s'" in statements
    assert "SET LOCAL statement_timeout = '15s'" in statements
    assert execution_order.index("service-check") > next(
        i for i, sql in enumerate(execution_order) if "FOR UPDATE OF lp, ls" in sql
    )
    assert execution_order.index("service-check") < next(
        i for i, sql in enumerate(execution_order) if sql.startswith("UPDATE live_positions")
    )
    assert any("closed_at IS NULL AND quantity = :qty" in sql for sql in statements)
    pos_update = next((sql, params) for sql, params in calls if sql.startswith("UPDATE live_positions"))
    assert "close_reason = COALESCE(close_reason, :close_reason)" in pos_update[0]
    assert pos_update[1]["closed_at"] == datetime(2026, 9, 29, 13, 34, 4)
    assert pos_update[1]["close_reason"] == repair.CLOSE_REASON
    assert pos_update[1]["old_close_reason"] == "sl_overlap_flatten"
    assert any("current_position = :qty" in sql for sql in statements)
    assert any("manual_flat_native_ledger_repair" in sql for sql in statements)
    audit_call = next((sql, params) for sql, params in calls if "FROM live_strategies_audit" in sql)
    assert "txid = txid_current()" in audit_call[0]
    assert "changed_columns @> ARRAY['current_position']::text[]" in audit_call[0]
    assert "before_daily" in audit_call[1] and "after_daily" in audit_call[1]
    assert audit_call[1]["before_daily"] == audit_call[1]["after_daily"] == -20.0
    assert audit_call[1]["before_total"] == audit_call[1]["after_total"] == 120.0
    assert "application_name = :application_name" in audit_call[0]
    assert audit_call[1]["application_name"] == repair.APPLICATION_NAME
    assert any("set_config('application_name'" in sql for sql in statements)


def test_snapshot_freshness_anchors_to_first_serial_request_start(monkeypatch):
    now = [0.0]

    class SlowClient(_RawGlobalClient):
        async def get(self, path):
            # Each request takes six seconds; the last response must not become
            # the freshness timestamp for the full four-response proof.
            started = now[0]
            now[0] += 6.0
            self.calls.append(path)
            return self.payloads[path]

    monkeypatch.setattr(repair.time, "monotonic", lambda: now[0])
    client = SlowClient()
    ok, _reason, snapshot_at = asyncio.run(
        repair._two_strict_flat_snapshots(client, interval_s=0),
    )
    assert ok
    assert snapshot_at == 0.0
    assert now[0] - snapshot_at > repair.BROKER_SNAPSHOT_MAX_AGE_S


@pytest.mark.parametrize(
    "now,service_stopped,error",
    [(121.0, True, "proof expired"), (100.0, False, "no longer confirmed stopped")],
    ids=["stale-snapshot-after-lock", "executor-reactivated-after-lock"],
)
def test_commit_refuses_before_any_write_if_post_lock_gate_fails(
    monkeypatch, now, service_stopped, error,
):
    from datetime import date, datetime, timezone

    opened_at = datetime(2026, 9, 29, 13, 30)
    candidate = SimpleNamespace(
        strategy_id=491, strategy_winner_id="winner-1", sim_account_id=100,
        position_id=21720, quantity=-1, avg_entry_price=51795.0,
        point_value=5.0, daily_pnl=-20.0, total_pnl=120.0,
        last_trade_date=date(2026, 9, 29), opened_at=opened_at,
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        broker_account="SimRalph-100", instrument_id="YM.v.0",
        orphan_quarantined_at=None, recovery_suppressed=False,
        close_reason="sl_overlap_flatten",
    )
    locked = SimpleNamespace(
        id=21720, quantity=-1, opened_at=opened_at, avg_entry_price=51795.0,
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        current_position=-1, daily_pnl=-20.0, total_pnl=120.0,
        last_trade_date=date(2026, 9, 29), orphan_quarantined_at=None,
        recovery_suppressed=False, broker_account="SimRalph-100",
        strategy_winner_id="winner-1", sim_account_id=100,
        instrument_id="YM.v.0", point_value=5.0,
        close_reason="sl_overlap_flatten",
    )
    statements = []
    db = MagicMock()

    def execute(statement, params=None):
        sql = " ".join(str(statement).split())
        statements.append(sql)
        result = MagicMock()
        if "FOR UPDATE OF lp, ls" in sql:
            result.fetchone.return_value = locked
        return result

    db.execute.side_effect = execute
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    monkeypatch.setattr(repair, "get_db", lambda: context)
    monkeypatch.setattr(repair.time, "monotonic", lambda: now)
    monkeypatch.setattr(repair, "_service_is_inactive", lambda: service_stopped)
    receipt = SimpleNamespace(
        price=51795.0, exit_day=date(2026, 9, 29),
        exit_at=datetime(2026, 9, 29, 13, 34, 4, tzinfo=timezone.utc),
        order_id="native-exit", fill_ids=[48738], event_id=5,
        entry_fill_id=48720, entry_order_id=321, entry_event_id=4,
    )

    with pytest.raises(RuntimeError, match=error):
        repair._commit_one(candidate, receipt, "operator-test", snapshot_at=100.0)
    assert any("FOR UPDATE OF lp, ls" in sql for sql in statements)
    assert not any(sql.startswith("UPDATE ") or sql.startswith("INSERT ") for sql in statements)


def test_service_gate_requires_fixed_units_zero_mainpid_and_no_executor(monkeypatch):
    def all_stopped(command, **_kwargs):
        if command[:3] == ["systemctl", "is-active", repair.EXECUTOR_SERVICE]:
            return SimpleNamespace(stdout="inactive\n", returncode=3)
        if command[:3] == ["systemctl", "show", "--property=MainPID"]:
            return SimpleNamespace(stdout="0\n", returncode=0)
        if command[:3] == ["systemctl", "is-active", repair.EXECUTOR_WATCHDOG_TIMER]:
            return SimpleNamespace(stdout="inactive\n", returncode=3)
        raise AssertionError(command)

    monkeypatch.setattr(repair.subprocess, "run", all_stopped)
    monkeypatch.setattr(repair, "_live_executor_process_present", lambda: False)
    assert repair._service_is_inactive()
    monkeypatch.setattr(repair, "_live_executor_process_present", lambda: True)
    assert not repair._service_is_inactive()

    monkeypatch.setattr(repair, "_live_executor_process_present", lambda: False)
    monkeypatch.setattr(
        repair.subprocess, "run",
        lambda command, **_kwargs: SimpleNamespace(
            stdout=("active\n" if command[1] == "is-active" and command[-1] == repair.EXECUTOR_WATCHDOG_TIMER
                    else "inactive\n" if command[1] == "is-active" else "0\n"),
            returncode=0,
        ),
    )
    assert not repair._service_is_inactive()

    monkeypatch.setattr(
        repair.subprocess, "run",
        lambda command, **_kwargs: SimpleNamespace(
            stdout=("123\n" if command[1] == "show" else "inactive\n"),
            returncode=0,
        ),
    )
    assert not repair._service_is_inactive()


def test_executor_process_scan_detects_module_and_fails_closed_on_unreadable_proc(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "123").mkdir(parents=True)
    (proc / "123" / "cmdline").write_bytes(b"/venv/python\0-m\0src.live\0")
    assert repair._live_executor_process_present(str(proc))

    (proc / "123" / "cmdline").write_bytes(b"/venv/python\0-m\0src.other\0")
    monkeypatch.setattr(repair.os, "scandir", lambda _root: (_ for _ in ()).throw(PermissionError()))
    assert repair._live_executor_process_present(str(proc))


def test_stopped_settle_waits_full_monotonic_interval_and_rechecks_after(monkeypatch):
    now = [100.0]
    checks = []
    monkeypatch.setattr(repair, "STOPPED_SETTLE_SECONDS", 60.0)
    monkeypatch.setattr(repair, "STOPPED_SETTLE_POLL_SECONDS", 15.0)
    monkeypatch.setattr(repair.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(repair.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(repair, "_service_is_inactive", lambda: checks.append(now[0]) is None)
    monkeypatch.setattr(repair, "_inactive_enter_monotonic_us", lambda _unit: 1_000_000)

    assert repair._wait_for_stopped_settle()
    assert now[0] == 160.0
    assert checks == [100.0, 115.0, 130.0, 145.0, 160.0, 160.0]


def test_stopped_settle_aborts_if_any_stop_check_changes(monkeypatch):
    now = [0.0]
    calls = [0]
    monkeypatch.setattr(repair, "STOPPED_SETTLE_SECONDS", 60.0)
    monkeypatch.setattr(repair, "STOPPED_SETTLE_POLL_SECONDS", 15.0)
    monkeypatch.setattr(repair.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(repair.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(repair, "_inactive_enter_monotonic_us", lambda _unit: 1_000_000)

    def service_check():
        calls[0] += 1
        return calls[0] < 3

    monkeypatch.setattr(repair, "_service_is_inactive", service_check)
    assert not repair._wait_for_stopped_settle()
    assert now[0] == 30.0


def test_stopped_settle_fails_closed_if_systemd_inactive_timestamp_changes(monkeypatch):
    now = [0.0]
    reads = [0]
    monkeypatch.setattr(repair, "STOPPED_SETTLE_SECONDS", 60.0)
    monkeypatch.setattr(repair, "STOPPED_SETTLE_POLL_SECONDS", 60.0)
    monkeypatch.setattr(repair.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(repair.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(repair, "_service_is_inactive", lambda: True)

    def timestamp(_unit):
        reads[0] += 1
        return 1_000_000 if reads[0] <= 2 else 2_000_000

    monkeypatch.setattr(repair, "_inactive_enter_monotonic_us", timestamp)
    assert not repair._wait_for_stopped_settle()


def test_dry_run_reports_historical_receipt_without_touching_commit(monkeypatch):
    from datetime import date, datetime, timezone

    candidate = SimpleNamespace(
        strategy_id=491, current_position=-1, quantity=-1, position_id=21720,
        avg_entry_price=51795.0, point_value=5.0, daily_pnl=-20.0,
    )
    receipt = SimpleNamespace(
        price=51686.0, exit_day=date(2026, 9, 29),
        exit_at=datetime(2026, 9, 29, 13, 34, 4, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(repair, "_load_candidate", lambda _sid: (candidate, "loaded"))
    monkeypatch.setattr(repair, "_native_exit_price", lambda _candidate: 51686.0)
    monkeypatch.setattr(repair, "_native_exit_receipt", lambda _candidate, _price: receipt)
    monkeypatch.setattr(repair, "_commit_one", lambda *_args: pytest.fail("dry run attempted a write"))

    ok, message = asyncio.run(repair._run_one(
        491, _RawGlobalClient(), apply=False, actor="",
        snapshot_at=repair.time.monotonic(),
    ))
    assert ok
    assert "exit_et_date=2026-09-29" in message
    assert "zero positions and orders" in message


def _db_context_with_rows(rows):
    db = MagicMock()
    db.execute.return_value.fetchall.return_value = rows
    db.execute.return_value.fetchone.return_value = rows[0] if rows else None
    context = MagicMock()
    context.__enter__.return_value = db
    context.__exit__.return_value = False
    return context


@pytest.mark.parametrize("matched_position_id", [21720, 999], ids=["exact-link", "wrong-link"])
def test_native_exit_receipt_requires_position_matched_fills_and_exact_filled_event(
    monkeypatch, matched_position_id,
):
    from datetime import datetime, timedelta, timezone

    opened_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    exit_at = datetime.now(timezone.utc) - timedelta(seconds=2)
    fill = SimpleNamespace(
        id=48738, order_id="native-close", account="SimRalph-100",
        instrument="YM DEC26", side="Long", quantity=1, price=51686.0,
        nt_time=exit_at, matched_position_id=matched_position_id,
    )
    event = SimpleNamespace(
        id=99, order_id="native-close", account="SimRalph-100",
        instrument="YM DEC26", order_action="BuyToCover", order_state="Filled",
        quantity=1, nt_time=exit_at,
    )
    contexts = [
        _db_context_with_rows([SimpleNamespace(
            id=21720, quantity=-1, opened_at=opened_at, contract_symbol="YM DEC26",
            effective_account="SimRalph-100",
        )]),
        _db_context_with_rows([fill]),
        _db_context_with_rows([event]),
    ]
    monkeypatch.setattr(repair, "get_db", lambda: contexts.pop(0))
    monkeypatch.setattr(
        repair, "_native_entry_receipt",
        lambda *_args: SimpleNamespace(fill_id=48720, linked_order_id=123, event_id=98),
    )
    candidate = SimpleNamespace(
        strategy_id=491, position_id=21720, quantity=-1,
        opened_at=opened_at, contract_symbol="YM DEC26",
        effective_account="SimRalph-100", broker_account="SimRalph-100",
        last_trade_date=None,
    )

    if matched_position_id == 21720:
        receipt = repair._native_exit_receipt(candidate, 51686.0)
        assert receipt.fill_ids == [48738]
        assert receipt.order_id == "native-close"
        assert receipt.exit_at == exit_at
        assert receipt.event_id == 99
    else:
        with pytest.raises(RuntimeError, match="position linkage"):
            repair._native_exit_receipt(candidate, 51686.0)


def test_native_exit_receipt_orders_distinct_time_split_fills_newest_first(monkeypatch):
    from datetime import datetime, timedelta, timezone

    opened_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    older = datetime.now(timezone.utc) - timedelta(seconds=8)
    newer = older + timedelta(seconds=3)
    # Deliberately provide chronological input as a mock would; receipt output
    # still must be newest-first and use the latest native exit timestamp.
    fills = [
        SimpleNamespace(id=50001, order_id="native-close-2", account="SimRalph-100",
                        instrument="YM DEC26", side="Long", quantity=1, price=51686.0,
                        nt_time=older, matched_position_id=21720),
        SimpleNamespace(id=50002, order_id="native-close-2", account="SimRalph-100",
                        instrument="YM DEC26", side="Long", quantity=1, price=51684.0,
                        nt_time=newer, matched_position_id=21720),
    ]
    event = SimpleNamespace(
        id=100, order_id="native-close-2", account="SimRalph-100",
        instrument="YM DEC26", order_action="BuyToCover", order_state="Filled",
        quantity=2, nt_time=newer,
    )
    contexts = [
        _db_context_with_rows([SimpleNamespace(
            id=21720, quantity=-2, opened_at=opened_at, contract_symbol="YM DEC26",
            effective_account="SimRalph-100",
        )]),
        _db_context_with_rows(fills), _db_context_with_rows([event]),
    ]
    monkeypatch.setattr(repair, "get_db", lambda: contexts.pop(0))
    monkeypatch.setattr(
        repair, "_native_entry_receipt",
        lambda *_args: SimpleNamespace(fill_id=50000, linked_order_id=122, event_id=97),
    )
    candidate = SimpleNamespace(
        strategy_id=491, position_id=21720, quantity=-2,
        opened_at=opened_at, contract_symbol="YM DEC26",
        effective_account="SimRalph-100", broker_account="SimRalph-100",
        last_trade_date=None,
    )

    receipt = repair._native_exit_receipt(candidate, 51685.0)
    assert receipt.fill_ids == [50002, 50001]
    assert receipt.exit_at == newer
    assert receipt.price == pytest.approx(51685.0)


@pytest.mark.parametrize(
    "ledger_basis,order_basis,events,should_pass",
    [(90.35, 90.35, "filled", True), (90.525, 90.525, "filled", False),
     (90.35, 90.35, "missing", False)],
    ids=["exact-entry-basis", "stale-ledger-and-order-basis", "missing-filled-event"],
)
def test_native_entry_receipt_requires_exact_fill_order_event_and_basis(
    monkeypatch, ledger_basis, order_basis, events, should_pass,
):
    from datetime import datetime, timedelta, timezone

    entry_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    exit_at = entry_at + timedelta(seconds=5)
    entry = SimpleNamespace(
        id=60001, order_id="native-entry", matched_order_id=321,
        matched_position_id=None, account="SimRalph-98", instrument="QM DEC26",
        side="Short", quantity=1, price=90.35, nt_time=entry_at,
    )
    exit_fill = SimpleNamespace(
        id=60002, order_id="native-exit", matched_order_id=None,
        matched_position_id=21831, account="SimRalph-98", instrument="QM DEC26",
        side="Long", quantity=1, price=90.1, nt_time=exit_at,
    )
    linked_order = SimpleNamespace(
        id=321, live_strategy_id=1059, effective_account="SimRalph-98",
        sim_broker_account="SimRalph-98", contract_symbol="QM DEC26",
        action="Sell", order_type="Bracket", status="Filled", quantity=1,
        filled_quantity=1, avg_fill_price=order_basis,
        created_at=entry_at.replace(tzinfo=None), filled_at=entry_at.replace(tzinfo=None),
    )
    filled_event = SimpleNamespace(
        id=88, order_id="native-entry", account="SimRalph-98",
        instrument="QM DEC26", order_action="Sell", order_state="Filled",
        quantity=1, nt_time=entry_at,
    )
    contexts = [
        _db_context_with_rows([entry, exit_fill]),
        _db_context_with_rows([linked_order]),
        _db_context_with_rows([filled_event] if events == "filled" else []),
    ]
    monkeypatch.setattr(repair, "get_db", lambda: contexts.pop(0))
    candidate = SimpleNamespace(
        strategy_id=1059, position_id=21831, quantity=-1,
        avg_entry_price=ledger_basis, opened_at=entry_at + timedelta(seconds=0.3),
        contract_symbol="QM DEC26", effective_account="SimRalph-98",
        broker_account="SimRalph-98",
    )

    if should_pass:
        proof = repair._native_entry_receipt(candidate, exit_at, [60002])
        assert proof.fill_id == 60001
        assert proof.linked_order_id == 321
        assert proof.event_id == 88
    else:
        expected_error = "Filled lifecycle event" if events == "missing" else "entry execution"
        with pytest.raises(RuntimeError, match=expected_error):
            repair._native_entry_receipt(candidate, exit_at, [60002])
