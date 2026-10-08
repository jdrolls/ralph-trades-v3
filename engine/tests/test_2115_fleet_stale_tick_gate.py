"""Focused contracts for #2115's stale-feed gate and fleet-wide long-freeze entry gate."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("ib_async")

from src.config import Settings
from src.live.executor import StrategyExecutor


def _gate_settings(**overrides):
    values = {
        "ralph_stale_tick_entry_gate_enabled": True,
        "ralph_stale_tick_entry_gate_roots": "GC,MGC",
        "ralph_stale_tick_persistence_probes": 2,
        "ralph_stale_tick_entry_gate_fleet_min_probes": 20,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _gate_executor(contract: str, probes: int):
    executor = object.__new__(StrategyExecutor)
    executor._stale_tick_suspect_roots = {contract.split()[0]}
    executor._stale_tick_suspect_contracts = {contract}
    executor._stale_tick_suspect_contract_counts = {contract: probes}
    executor._stale_tick_last_eval_utc = datetime.now(timezone.utc)
    executor._nt_contract_key_for_strategy = lambda _strategy: contract
    return executor


def _strategy(strategy_id=2115, instrument="YM.v.0"):
    return SimpleNamespace(
        id=strategy_id,
        instrument_id=instrument,
        live_instrument_id=None,
        orphan_quarantined_at=datetime(2026, 10, 8, 9, 0),
    )


def test_out_of_scope_root_is_observe_only_below_the_fleet_threshold(caplog):
    executor = _gate_executor("YM 12-26", probes=19)
    with caplog.at_level("WARNING"), mock.patch(
        "src.config.get_settings", return_value=_gate_settings(),
    ):
        assert executor._stale_tick_entry_block(_strategy()) is None
    assert "stale_tick_entry_gate_would_block" in caplog.text
    assert "stale_tick_entry_gate_block_fleet" not in caplog.text


def test_out_of_scope_root_blocks_at_the_fleet_threshold(caplog):
    executor = _gate_executor("YM 12-26", probes=20)
    with caplog.at_level("WARNING"), mock.patch(
        "src.config.get_settings", return_value=_gate_settings(),
    ):
        assert executor._stale_tick_entry_block(_strategy()) == "stale_tick_suspect"
    assert "stale_tick_entry_gate_block_fleet" in caplog.text
    assert "min_probes=20" in caplog.text


def test_zero_fleet_threshold_never_blocks_an_out_of_scope_root():
    executor = _gate_executor("UB 12-26", probes=89)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_fleet_min_probes=0),
    ):
        assert executor._stale_tick_entry_block(_strategy(instrument="UB.v.0")) is None


def test_in_scope_metal_behavior_is_unchanged_by_fleet_threshold():
    executor = _gate_executor("GC 12-26", probes=2)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_fleet_min_probes=999),
    ):
        assert executor._stale_tick_entry_block(_strategy(instrument="GC.v.0")) == "stale_tick_suspect"


def test_bad_fleet_threshold_disables_only_the_additive_fleet_arm():
    executor = _gate_executor("YM 12-26", probes=89)
    with mock.patch(
        "src.config.get_settings",
        return_value=_gate_settings(ralph_stale_tick_entry_gate_fleet_min_probes="bad"),
    ):
        assert executor._stale_tick_entry_block(_strategy()) is None


def test_bad_fleet_threshold_logs_that_the_fleet_arm_is_disabled(caplog):
    with caplog.at_level("WARNING"):
        settings = Settings(ralph_stale_tick_entry_gate_fleet_min_probes="bad")

    assert settings.ralph_stale_tick_entry_gate_fleet_min_probes == 0
    assert any(
        record.getMessage()
        == "ralph_stale_tick_entry_gate_fleet_min_probes_invalid: value='bad' — fleet arm disabled"
        for record in caplog.records
    )
