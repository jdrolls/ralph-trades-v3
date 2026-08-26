"""Unit coverage for the #1455 contract preflight's non-live decision surface."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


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
    # Financially settled index futures are deliberately outside this assertion.
    assert preflight.delivery_month_is_safe("ES", "ES 08-26", NOW)


def test_probe_change_detection_and_seven_day_staleness() -> None:
    record = preflight.ValidationRecord("GC", "GC 12-26", NOW - timedelta(days=6, hours=23))
    assert not preflight.should_probe(record, "GC 12-26", NOW)
    assert preflight.should_probe(record, "GC 02-27", NOW)
    assert preflight.should_probe(
        preflight.ValidationRecord("GC", "GC 12-26", NOW - timedelta(days=7)),
        "GC 12-26", NOW,
    )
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
    """Minimal broker fake: position appears after entry and disappears on flatten."""

    def __init__(self, *, reject: bool = False) -> None:
        self.reject = reject
        self.open = False
        self.flatten_calls = 0

    async def get_positions(self, *, account_name: str, raise_on_degraded: bool):
        assert account_name == preflight.TEST_ACCOUNT
        assert raise_on_degraded
        if not self.open:
            return []
        return [SimpleNamespace(instrument="GC DEC26", net_pos=1)]

    async def place_order(self, **kwargs):
        assert kwargs["account_name"] == preflight.TEST_ACCOUNT
        assert kwargs["instrument_id"] == "GC.v.0"
        assert kwargs["quantity"] == 1
        if self.reject:
            return SimpleNamespace(status="Rejected", error="Instrument not found")
        self.open = True
        return SimpleNamespace(status="Sent", error=None)

    async def flatten_account(self, account_name: str):
        assert account_name == preflight.TEST_ACCOUNT
        self.flatten_calls += 1
        self.open = False
        return {"ok": True}


def test_fake_broker_probe_confirms_and_flattens() -> None:
    trader = FakeTrader()
    result = asyncio.run(preflight.probe_contract(trader, "GC", "GC 12-26"))
    assert result.status == "passed"
    assert result.probed and result.flat_verified is True
    assert trader.flatten_calls == 1
    assert not trader.open


def test_fake_broker_rejection_is_acceptance_failure_and_still_flattens() -> None:
    trader = FakeTrader(reject=True)
    result = asyncio.run(preflight.probe_contract(trader, "GC", "GC 12-26"))
    assert result.status == "failed"
    assert result.assertion == "broker_acceptance"
    assert "Instrument not found" in result.detail
    assert result.flat_verified is True
    assert trader.flatten_calls == 1
