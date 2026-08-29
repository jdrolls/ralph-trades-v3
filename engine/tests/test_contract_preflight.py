"""Unit coverage for the #1455 contract preflight's non-live decision surface."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "contract_preflight.py"
sys.path.insert(0, str(ROOT / "engine"))
_spec = importlib.util.spec_from_file_location("contract_preflight", SCRIPT)
assert _spec is not None and _spec.loader is not None
preflight = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = preflight
_spec.loader.exec_module(preflight)
NOW = datetime(2026, 8, 5, tzinfo=timezone.utc)


def test_delivery_month_assertion_only_rejects_physical_current_month() -> None:
    assert not preflight.delivery_month_is_safe("GC", "GC 08-26", NOW)
    assert preflight.delivery_month_is_safe("GC", "GC 12-26", NOW)
    assert not preflight.delivery_month_is_safe("ZS", "ZS 08-26", NOW)
    assert preflight.delivery_month_is_safe("ZS", "ZS 11-26", NOW)
    assert preflight.delivery_month_is_safe("ES", "ES 08-26", NOW)


def test_probe_change_detection_and_seven_day_staleness() -> None:
    record = preflight.ValidationRecord("GC", "GC 12-26", NOW - timedelta(days=6, hours=23))
    assert not preflight.should_probe(record, "GC 12-26", NOW)
    assert preflight.should_probe(record, "GC 02-27", NOW)
    assert preflight.should_probe(preflight.ValidationRecord("GC", "GC 12-26", NOW - timedelta(days=7)), "GC 12-26", NOW)
    assert preflight.should_probe(record, "GC 12-26", NOW, force=True)
    assert preflight.should_probe(None, "GC 12-26", NOW)


def test_exit_code_mapping_prioritizes_unverified_flat_account() -> None:
    delivery_failure = preflight.PreflightResult("GC", "GC 08-26", "failed", "delivery_month")
    operational_failure = preflight.PreflightResult("GC", "GC 12-26", "failed", "operational")
    flat_failure = preflight.PreflightResult("GC", "GC 12-26", "failed", "flat_verification")
    assert preflight.exit_code_for([]) == preflight.EXIT_OK
    assert preflight.exit_code_for([delivery_failure]) == preflight.EXIT_ASSERTION_FAILED
    assert preflight.exit_code_for([operational_failure]) == preflight.EXIT_OPERATIONAL_ERROR
    assert preflight.exit_code_for([delivery_failure, flat_failure]) == preflight.EXIT_FLAT_UNVERIFIED


class FakeTrader:
    def __init__(self, *, reject: bool = False) -> None:
        self.reject, self.open, self.flatten_calls, self.flatten_instruments = reject, False, 0, []
    async def get_positions(self, *, account_name: str, raise_on_degraded: bool):
        assert account_name == preflight.TEST_ACCOUNT and raise_on_degraded
        return [] if not self.open else [SimpleNamespace(instrument="GC DEC26", net_pos=1)]
    async def place_order(self, **kwargs):
        assert kwargs["account_name"] == preflight.TEST_ACCOUNT and kwargs["instrument_id"] == "GC.v.0" and kwargs["quantity"] == 1
        if self.reject: return SimpleNamespace(status="Rejected", error="Instrument not found")
        self.open = True
        return SimpleNamespace(status="Sent", error=None)
    async def flatten_position(self, account_name: str, instrument_id: str):
        assert account_name == preflight.TEST_ACCOUNT
        self.flatten_calls += 1; self.flatten_instruments.append(instrument_id); self.open = False
        return True


def test_fake_broker_probe_confirms_and_flattens() -> None:
    trader = FakeTrader()
    result = asyncio.run(preflight.probe_contract(trader, "GC", "GC 12-26"))
    assert result.status == "passed" and result.probed and result.flat_verified is True
    assert trader.flatten_calls == 1 and trader.flatten_instruments == ["GC.v.0"] and not trader.open


def test_fake_broker_rejection_is_acceptance_failure_and_still_flattens() -> None:
    trader = FakeTrader(reject=True)
    result = asyncio.run(preflight.probe_contract(trader, "GC", "GC 12-26"))
    assert result.status == "failed" and result.assertion == "broker_acceptance"
    assert "Instrument not found" in result.detail and result.flat_verified is True and trader.flatten_instruments == ["GC.v.0"]


def test_ownership_loss_before_placement_cleans_up_and_stops_pending_probes() -> None:
    class OwnershipLostBeforePlacement:
        def __init__(self) -> None:
            self.checks = 0
        def assert_held(self) -> None:
            self.checks += 1
            if self.checks == 2:
                raise preflight.OwnershipError("ownership session lost")

    class OwnershipTrader:
        def __init__(self) -> None:
            self.place_calls = 0
            self.flatten_calls = 0
            self.client = SimpleNamespace(close=self.close)
        async def close(self) -> None:
            return None
        async def get_positions(self, *, account_name: str, raise_on_degraded: bool):
            assert account_name == preflight.TEST_ACCOUNT and raise_on_degraded
            return []
        async def place_order(self, **kwargs):
            self.place_calls += 1
            raise AssertionError("entry must not be placed after ownership loss")
        async def flatten_position(self, account_name: str, instrument_id: str):
            raise AssertionError("cleanup must not run after ownership loss before dispatch")

    trader = OwnershipTrader()
    client_module = ModuleType("src.crosstrade.client")
    client_module.CrossTradeClient = lambda: object()
    trading_module = ModuleType("src.crosstrade.trading")
    trading_module.CrossTradeTrader = lambda client: trader
    pending = [
        preflight.PreflightResult("GC", "GC 12-26", "pending"),
        preflight.PreflightResult("ES", "ES 09-26", "pending"),
    ]
    with patch.dict(sys.modules, {
        "src.crosstrade.client": client_module,
        "src.crosstrade.trading": trading_module,
    }):
        results = asyncio.run(preflight._probe_all(object(), pending, OwnershipLostBeforePlacement(), delay_seconds=0))
    assert trader.place_calls == 0 and trader.flatten_calls == 0
    assert [(result.instrument, result.assertion, result.probed, result.flat_verified) for result in results] == [
        ("GC", "ownership", True, True),
        ("ES", "ownership", False, None),
    ]


def test_ownership_loss_with_residual_position_is_critical_flat_verification() -> None:
    class Lease:
        def __init__(self) -> None: self.checks = 0
        def assert_held(self) -> None:
            self.checks += 1
            if self.checks >= 3:
                raise preflight.OwnershipError("ownership session lost")

    class ResidualTrader:
        def __init__(self) -> None: self.open = False; self.flatten_calls = 0
        async def get_positions(self, *, account_name: str, raise_on_degraded: bool):
            return [] if not self.open else [SimpleNamespace(instrument="GC DEC26", net_pos=1)]
        async def place_order(self, **kwargs):
            self.open = True
            return SimpleNamespace(status="Sent", error=None)
        async def flatten_position(self, account_name: str, instrument_id: str):
            self.flatten_calls += 1
            raise AssertionError("cleanup must not mutate after ownership loss")

    trader = ResidualTrader()
    result = asyncio.run(preflight.probe_contract(
        trader, "GC", "GC 12-26", ownership_checker=Lease().assert_held,
    ))
    assert result.assertion == "flat_verification" and result.flat_verified is False
    assert trader.open and trader.flatten_calls == 0
    assert preflight.exit_code_for([result]) == preflight.EXIT_FLAT_UNVERIFIED
    captured = []
    notify_module = ModuleType("notify")
    notify_module.notify = lambda *args, **kwargs: captured.append((args, kwargs))
    with patch.dict(sys.modules, {"notify": notify_module}):
        preflight._alert(result)
    assert captured[0][0][2] == "CRITICAL"


def test_ownership_conflict_skips_preflight_without_constructing_broker() -> None:
    class DbContext:
        def __enter__(self): return object()
        def __exit__(self, *_): return None
    with patch.object(preflight, "_get_db", return_value=DbContext()), \
         patch.object(preflight, "load_enabled_instruments", return_value=["ES"]), \
         patch.object(preflight, "_resolve_contract", return_value="ES 09-26"), \
         patch.object(preflight, "load_validation", return_value=None), \
         patch.object(preflight, "acquire_simralph_test_ownership", side_effect=preflight.OwnershipError("contention")), \
         patch.object(preflight, "_probe_all", side_effect=AssertionError("broker must not be constructed")):
        results = preflight.run_preflight(instrument=None, dry_run=False, force_probe=False, now=NOW)
    assert len(results) == 1 and results[0].status == "failed"
    assert results[0].assertion == "ownership" and results[0].probed is False
