"""Unit tests for scripts/displacement_extractor.py.

Pure in-memory fixtures only: no live DB, no ssh, no psql.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import datetime, timedelta

import pytest


_REPO = pathlib.Path(__file__).resolve().parents[2]
_MOD_PATH = _REPO / "scripts" / "displacement_extractor.py"
_spec = importlib.util.spec_from_file_location("displacement_extractor", _MOD_PATH)
D = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = D
assert _spec.loader is not None
_spec.loader.exec_module(D)


def _row(
    position_id: str,
    position_quantity: str,
    side: str | None,
    price: str | None,
    fill_quantity: str | None = "1",
    opened_at: datetime | None = None,
    seconds: int = 0,
) -> D.LiveFillRow:
    opened = opened_at or datetime(2026, 4, 1, 10, 0, 0)
    return D.LiveFillRow(
        position_id=position_id,
        position_quantity=position_quantity,
        opened_at=opened,
        closed_at=opened + timedelta(minutes=5),
        nt_time=opened + timedelta(seconds=seconds),
        side=side,
        price=price,
        fill_quantity=fill_quantity,
    )


def _seat(tick_size: float | None = 0.25) -> D.SeatInfo:
    return D.SeatInfo(
        id=101,
        winner_id="w1",
        run_id="r1",
        strategy_type_id="trend",
        instrument_id="MNQ.v.0",
        tick_size=tick_size,
        contract_size=1.0,
        recorded_matched_trades=7,
        recorded_t0_count=1,
        recorded_t1_count=2,
        recorded_t2_count=4,
        recorded_pnl_gap=-123.45,
        recorded_execution_status="exec_failed",
    )


def test_reconstructs_genuine_two_leg_roundtrip_with_weighted_prices() -> None:
    rows = [
        _row("p1", "4", "Buy", "100.0", "1", seconds=1),
        _row("p1", "4", "Buy", "102.0", "3", seconds=2),
        _row("p1", "4", "Sell", "103.0", "2", seconds=3),
        _row("p1", "4", "Sell", "105.0", "2", seconds=4),
    ]

    roundtrips = D.reconstruct_live_roundtrips(rows, tick_size=0.25)

    assert len(roundtrips) == 1
    rt = roundtrips[0]
    assert rt.classification == "genuine_two_leg"
    assert rt.action == "long"
    assert rt.entry_price == pytest.approx(101.5)
    assert rt.exit_price == pytest.approx(104.0)
    assert rt.entry_quantity == pytest.approx(4.0)
    assert rt.exit_quantity == pytest.approx(4.0)
    assert rt.ticks_moved == pytest.approx(10.0)


def test_single_leg_and_zero_fill_count_without_crashing() -> None:
    rows = [
        _row("single", "1", "Buy", "100.0", "1"),
        _row("zero", "1", None, None, None),
        _row("zero", "1", "Sell", "not-a-price", "1"),
    ]

    roundtrips = D.reconstruct_live_roundtrips(rows, tick_size=0.25)
    report = D.build_seat_report(_seat(), roundtrips)

    by_id = {rt.position_id: rt for rt in roundtrips}
    assert by_id["single"].classification == "single_leg"
    assert by_id["zero"].classification == "zero_fill"
    assert report.live_roundtrips == 2
    assert report.single_leg_count == 1
    assert report.zero_fill_count == 1
    assert report.single_leg_fraction == pytest.approx(0.5)


def test_live_pnl_magnitude_handles_long_and_short_signs() -> None:
    rows = [
        _row("long_loss", "2", "Buy", "100.0", "2"),
        _row("long_loss", "2", "Sell", "90.0", "2", seconds=1),
        _row("short_win", "-1", "Sell", "110.0", "1", seconds=2),
        _row("short_win", "-1", "Buy", "100.0", "1", seconds=3),
        _row("short_bad", "-1", "Sell", "100.0", "1", seconds=4),
        _row("short_bad", "-1", "Buy", "160.0", "1", seconds=5),
    ]

    roundtrips = D.reconstruct_live_roundtrips(rows, tick_size=0.25)
    by_id = {rt.position_id: rt for rt in roundtrips}

    assert by_id["long_loss"].pnl == pytest.approx(-20.0)
    assert by_id["long_loss"].pnl_per_contract == pytest.approx(-10.0)
    assert by_id["short_win"].pnl == pytest.approx(10.0)
    assert by_id["short_win"].pnl_per_contract == pytest.approx(10.0)
    assert by_id["short_bad"].pnl == pytest.approx(-60.0)
    assert by_id["short_bad"].pnl_per_contract == pytest.approx(-60.0)

    report = D.build_seat_report(_seat(), roundtrips, adverse_threshold=-50.0, worst_n=2)
    assert report.large_adverse_count == 1
    assert report.pnl_per_contract_stats["p50"] == pytest.approx(-10.0)
    assert report.pnl_per_contract_stats["min"] == pytest.approx(-60.0)
    assert [rt.position_id for rt in report.worst_roundtrips] == ["short_bad", "long_loss"]


def test_label_coverage_gap_when_single_leg_fraction_is_high() -> None:
    rows = [
        _row("single1", "1", "Buy", "100.0", "1"),
        _row("single2", "1", "Buy", "101.0", "1", seconds=1),
        _row("good", "1", "Buy", "100.0", "1", seconds=2),
        _row("good", "1", "Sell", "101.0", "1", seconds=3),
    ]

    report = D.build_seat_report(_seat(), D.reconstruct_live_roundtrips(rows, tick_size=0.25))

    assert report.single_leg_fraction == pytest.approx(2 / 3)
    assert report.label == "coverage-gap"


def test_label_adverse_real_when_low_coverage_gap_but_large_adverse() -> None:
    rows = [
        _row("bad", "1", "Buy", "100.0", "1"),
        _row("bad", "1", "Sell", "40.0", "1", seconds=1),
        _row("ok", "1", "Buy", "100.0", "1", seconds=2),
        _row("ok", "1", "Sell", "105.0", "1", seconds=3),
    ]

    report = D.build_seat_report(
        _seat(),
        D.reconstruct_live_roundtrips(rows, tick_size=0.25),
        adverse_threshold=-50.0,
    )

    assert report.single_leg_fraction == 0.0
    assert report.large_adverse_count == 1
    assert report.label == "adverse-real"


def test_label_clean_when_coverage_and_adverse_magnitude_are_low() -> None:
    rows = [
        _row("ok1", "1", "Buy", "100.0", "1"),
        _row("ok1", "1", "Sell", "101.0", "1", seconds=1),
        _row("ok2", "-1", "Sell", "110.0", "1", seconds=2),
        _row("ok2", "-1", "Buy", "108.0", "1", seconds=3),
    ]

    report = D.build_seat_report(
        _seat(),
        D.reconstruct_live_roundtrips(rows, tick_size=0.25),
        adverse_threshold=-50.0,
    )

    assert report.single_leg_fraction == 0.0
    assert report.large_adverse_count == 0
    assert report.label == "clean"
