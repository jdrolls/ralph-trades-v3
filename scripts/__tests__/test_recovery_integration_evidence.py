"""Driver and wire-format regressions found during attended integration review."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "engine"))
from crosstrade_global_evidence import CrossTradeGlobalEvidenceReader
from ninjatrader_recovery_preflight import _heartbeat_evidence, run_preflight

NOW = datetime(2026, 9, 8, 20, tzinfo=timezone.utc)


def test_sqlalchemy_row_is_consumed_with_exact_contract_and_source():
    # Produce a real SQLAlchemy Row; SQLite avoids an external DB dependency.
    from sqlalchemy import DateTime, String, bindparam
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        statement = text("SELECT :contract, :tick, :received, :provider, :source").bindparams(
            bindparam("tick", type_=DateTime(timezone=True)),
            bindparam("received", type_=DateTime(timezone=True)),
        ).columns(contract=String, tick=DateTime(timezone=True), received=DateTime(timezone=True), provider=String, source=String)
        row = connection.execute(statement, dict(contract="ES 09-26", tick=NOW, received=NOW, provider="IBKR", source="nt_marketdata")).one()
        # SQLite drops timezone; use SQLAlchemy's row constructor to retain
        # the real production driver shape with aware PostgreSQL timestamps.
        from sqlalchemy.engine import Row
        row = Row(row._parent, None, row._key_to_index, ("ES 09-26", NOW, NOW, "IBKR", "nt_marketdata"))
        class Result:
            def fetchall(self): return [row]
        class Connection:
            def execute(self, _): return Result()
        evidence = _heartbeat_evidence(Connection(), now=NOW, expected_contracts=("ES 09-26",), max_age_seconds=60)
        assert evidence[0]["state"] == "fresh"


class Broker:
    async def get_positions(self, **kwargs): return []
    async def get_orders(self, **kwargs):
        return [{"account": "SimRalph-Test", "instrument": "ES 09-26", "orderState": "CancelPending"}]


def test_cancel_pending_remains_a_global_lifecycle_blocker():
    reader = CrossTradeGlobalEvidenceReader(Broker())
    try:
        evidence = reader.read()
        assert evidence.all_accounts_flat is True
        assert evidence.working_orders_clear is False
        result = run_preflight(addon={"assertions": {"source_current": "pass", "assembly_compiled": "pass", "process_loaded": "pass"}}, broker_reader=reader, heartbeat_rows=())
        assert result["assertions"]["broker_state"] == "open_or_working"
    finally:
        reader.close()


def test_global_evidence_retains_start_of_read_timestamp():
    times = iter((NOW, NOW + timedelta(seconds=4)))
    reader = CrossTradeGlobalEvidenceReader(Broker(), clock=lambda: next(times))
    try:
        assert reader.read().observed_at == NOW
    finally:
        reader.close()


def test_compiled_assembly_cannot_claim_loaded_when_process_probe_fails():
    class Reader:
        def read(self): raise RuntimeError()
    result = run_preflight(addon={"assertions": {"source_current": "pass", "assembly_compiled": "pass", "process_loaded": "fail"}}, broker_reader=Reader(), heartbeat_rows=())
    assert result["assertions"]["addon_loaded"] == "unknown"


@pytest.mark.parametrize("age", [float("nan"), float("inf"), -1, True])
def test_invalid_freshness_bound_is_rejected(age):
    with pytest.raises(ValueError):
        _heartbeat_evidence(None, now=NOW, expected_contracts=("ES 09-26",), max_age_seconds=age)
