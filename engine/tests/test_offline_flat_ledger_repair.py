import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import repair_flat_native_positions as repair


class _StrictFlatTrader:
    def __init__(self, *, positions=None, orders=None, error=None):
        self.positions = positions or []
        self.orders = orders or []
        self.error = error
        self.calls = []

    async def get_positions(self, account, *, raise_on_degraded):
        self.calls.append(("positions", account, raise_on_degraded))
        if self.error:
            raise self.error
        return self.positions

    async def get_orders(self, account, *, raise_on_degraded):
        self.calls.append(("orders", account, raise_on_degraded))
        if self.error:
            raise self.error
        return self.orders


def test_two_strict_flat_snapshots_are_serial_and_account_scoped():
    trader = _StrictFlatTrader()
    ok, reason = asyncio.run(repair._two_strict_flat_snapshots(
        trader, "SimRalph-100", "YM.v.0", interval_s=0,
    ))
    assert ok
    assert "two strict" in reason
    assert trader.calls == [
        ("positions", "SimRalph-100", True),
        ("orders", "SimRalph-100", True),
        ("positions", "SimRalph-100", True),
        ("orders", "SimRalph-100", True),
    ]


@pytest.mark.parametrize(
    "positions,orders",
    [
        ([SimpleNamespace(instrument="YM DEC26", net_pos=-1)], []),
        ([], [{"instrument": "YM DEC26", "account": "SimRalph-100"}]),
    ],
    ids=["broker-position-open", "working-root-order"],
)
def test_two_strict_snapshots_refuse_exposure_or_working_order(positions, orders):
    trader = _StrictFlatTrader(positions=positions, orders=orders)
    ok, reason = asyncio.run(repair._two_strict_flat_snapshots(
        trader, "SimRalph-100", "YM.v.0", interval_s=0,
    ))
    assert not ok
    assert "matching" in reason
    assert len(trader.calls) == 2


def test_two_strict_snapshots_fail_closed_on_degraded_read():
    trader = _StrictFlatTrader(error=RuntimeError("redacted"))
    ok, reason = asyncio.run(repair._two_strict_flat_snapshots(
        trader, "SimRalph-100", "YM.v.0", interval_s=0,
    ))
    assert not ok
    assert "RuntimeError" in reason
    assert "redacted" not in reason


@pytest.mark.parametrize(
    "positions,orders",
    [
        ([SimpleNamespace(instrument="", net_pos=1)], []),
        ([], [{"account": "SimRalph-100", "orderId": 123}]),
    ],
    ids=["unknown-position-root", "unknown-order-root"],
)
def test_two_strict_snapshots_fail_closed_on_unclassifiable_rows(positions, orders):
    trader = _StrictFlatTrader(positions=positions, orders=orders)
    ok, reason = asyncio.run(repair._two_strict_flat_snapshots(
        trader, "SimRalph-100", "YM.v.0", interval_s=0,
    ))
    assert not ok
    assert "unknown instrument" in reason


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


class _DbRow:
    def __init__(self, **values):
        self._mapping = values
        self.__dict__.update(values)


def test_candidate_load_requires_account_contract_and_unique_seat(monkeypatch):
    candidate = _DbRow(
        strategy_id=491, strategy_winner_id="winner-1",
        current_position=-1, daily_pnl=0.0, total_pnl=0.0,
        last_trade_date=None, last_signal_time=None, orphan_quarantined_at=None,
        recovery_suppressed=True, broker_account="SimRalph-100",
        instrument_id="YM.v.0", point_value=5.0, position_id=21720,
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        quantity=-1, opened_at=object(), avg_entry_price=51795.0,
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
        quantity=-1, opened_at=object(), avg_entry_price=51795.0,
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
    candidate = SimpleNamespace(
        strategy_id=491, strategy_winner_id="winner-1",
        position_id=21720, quantity=-1,
        avg_entry_price=51795.0, point_value=5.0, daily_pnl=-20.0,
        total_pnl=120.0, last_trade_date=None, last_signal_time=None,
        opened_at=SimpleNamespace(isoformat=lambda: "2026-09-29T13:30:12"),
        contract_symbol="YM DEC26", effective_account="SimRalph-100",
        broker_account="SimRalph-100", instrument_id="YM.v.0",
        orphan_quarantined_at=None, recovery_suppressed=False,
    )
    locked = SimpleNamespace(
        id=21720, quantity=-1, opened_at=candidate.opened_at,
        avg_entry_price=51795.0, contract_symbol="YM DEC26",
        effective_account="SimRalph-100", current_position=-1,
        daily_pnl=-20.0, total_pnl=120.0, last_trade_date=None,
        orphan_quarantined_at=None, recovery_suppressed=False,
        broker_account="SimRalph-100",
        strategy_winner_id="winner-1", instrument_id="YM.v.0", point_value=5.0,
    )
    db = MagicMock()
    calls = []

    def execute(statement, params):
        sql = " ".join(str(statement).split())
        calls.append((sql, params))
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

    repair._commit_one(candidate, 51686.0, "operator-test")

    statements = [sql for sql, _params in calls]
    assert any("FOR UPDATE OF lp, ls" in sql for sql in statements)
    assert any("closed_at IS NULL AND quantity = :qty" in sql for sql in statements)
    assert any("current_position = :qty" in sql for sql in statements)
    assert any("manual_flat_native_ledger_repair" in sql for sql in statements)
    assert any("txid = txid_current()" in sql for sql in statements)
