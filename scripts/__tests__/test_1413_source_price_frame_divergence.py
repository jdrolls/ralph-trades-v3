"""#1413 — source/mirror price-frame divergence is pure-function audited without DB access."""
from datetime import date, datetime
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "pma", os.path.join(_SCRIPTS, "post_market_audit.py")
)
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)

_SOURCE_ACCOUNT = "SimCT-Tradeify-2"
_MIRROR_ACCOUNT = "TDFYSL50762429131"


def _fill(account, side, price, nt_time, *, classification, position_id=None):
    fill = {
        "account": account,
        "instrument": "GC SEP26",
        "side": side,
        "quantity": 1,
        "price": price,
        "nt_time": nt_time,
        "classification": classification,
    }
    if position_id is not None:
        fill["matched_position_id"] = position_id
    return fill


def _real_0731_fixture(status="blown"):
    times = [
        datetime(2026, 7, 31, 18, 2, 24),
        datetime(2026, 7, 31, 18, 13, 33),
        datetime(2026, 7, 31, 18, 15, 37),
        datetime(2026, 7, 31, 19, 45, 38),
        datetime(2026, 7, 31, 19, 45, 46),
        datetime(2026, 7, 31, 19, 45, 46),
    ]
    source_prices = [4050.7, 4050.6, 4050.6, 4046.8, 4046.8, 4049.5]
    mirror_prices = [4051.9, 4046.0, 4046.7, 4053.9, 4054.2, 4053.2]
    sides = ["Long", "Short", "Short", "Long", "Long", "Short"]
    position_ids = [101, 101, 102, 102, 103, 103]
    source_fills = [
        _fill(
            _SOURCE_ACCOUNT, side, price, nt_time,
            classification="matched_position", position_id=position_id,
        )
        for side, price, nt_time, position_id in zip(
            sides, source_prices, times, position_ids
        )
    ]
    mirror_fills = [
        _fill(_MIRROR_ACCOUNT, side, price, nt_time, classification="mirror")
        for side, price, nt_time in zip(sides, mirror_prices, times)
    ]
    positions = [
        {
            "live_strategy_id": 757,
            "source_account": _SOURCE_ACCOUNT,
            "mirror_account": _MIRROR_ACCOUNT,
            "instrument_id": "GC.v.0",
            "position_id": position_id,
            "contract_symbol": "GC SEP26",
            "quantity": quantity,
            "opened_at": opened_at,
            "closed_at": closed_at,
            "realized_pnl": pnl,
            "entry_suspect": False,
            "mirror_account_status": status,
            "mirror_account_blown_date": date(2026, 7, 31) if status == "blown" else None,
        }
        for position_id, quantity, opened_at, closed_at, pnl in [
            (101, 1, times[0], times[1], -10.0),
            (102, -1, times[2], times[3], 380.0),
            (103, 1, times[4], times[5], 270.0),
        ]
    ]
    return positions, source_fills, mirror_fills


def test_terminal_mirror_that_filled_every_leg_stays_category_f():
    positions, source_fills, mirror_fills = _real_0731_fixture()

    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["terminal_amnesty_refused"] is True
    assert records[0]["terminal_amnesty_refused_reason"]


def test_terminal_mirror_with_real_fill_gap_still_degraded():
    positions, source_fills, mirror_fills = _real_0731_fixture()
    mirror_fills = [fill for idx, fill in enumerate(mirror_fills) if idx not in {2, 3}]

    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["degraded_cause"] == "mirror_account_terminal"


def test_price_frame_divergence_detected_on_real_0731_fills():
    _, source_fills, mirror_fills = _real_0731_fixture()

    result = pma.detect_price_frame_divergence(source_fills, mirror_fills, "GC")

    assert result["diverged"] is True
    assert result["diverged_pair_count"] >= 4
    assert result["max_delta_usd"] == pytest.approx(740.0, abs=1.0)


def test_normal_copy_slippage_is_not_price_frame_divergence():
    source = [_fill("source", "Long", 4050.0, datetime(2026, 7, 31, 18, 0), classification="matched_position")]
    mirror = [_fill("mirror", "Buy", 4050.1, datetime(2026, 7, 31, 18, 0, 1), classification="mirror")]

    result = pma.detect_price_frame_divergence(source, mirror, "GC")

    assert result["diverged"] is False
    assert result["max_delta_usd"] == pytest.approx(10.0)


def test_price_frame_divergence_forces_actionable_on_healthy_mirror_account():
    positions, source_fills, mirror_fills = _real_0731_fixture(status="pa_active")

    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["price_frame_divergence_position_count"] >= 1


def test_frame_shift_with_identical_pnl_is_still_actionable():
    """The case no P&L comparison can see: both frames book the SAME P&L.

    Source books 4050.0 -> 4051.0 (+$100); the mirror books 4045.0 -> 4046.0 (+$100).
    Net diff is $0, signs agree, both legs filled, nothing is missing — every
    P&L-derived signal is silent. Only the per-leg 5.0-point ($500) frame gap betrays
    the stale source frame. Without the ``price_frame`` disjunct in ``actionable`` this
    seat emits NO record at all, which is exactly how a stale frame contaminates the
    leaderboard unobserved (#1413).
    """
    opened_at = datetime(2026, 7, 31, 18, 0)
    closed_at = datetime(2026, 7, 31, 18, 30)
    position = {
        "live_strategy_id": 757,
        "source_account": _SOURCE_ACCOUNT,
        "mirror_account": _MIRROR_ACCOUNT,
        "instrument_id": "GC.v.0",
        "position_id": 1,
        "contract_symbol": "GC SEP26",
        "quantity": 1,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "realized_pnl": 100.0,
        "entry_suspect": False,
        "mirror_account_status": "pa_active",
        "mirror_account_blown_date": None,
    }
    source_fills = [
        _fill(_SOURCE_ACCOUNT, "Long", 4050.0, opened_at,
              classification="matched_position", position_id=1),
        _fill(_SOURCE_ACCOUNT, "Short", 4051.0, closed_at,
              classification="matched_position", position_id=1),
    ]
    mirror_fills = [
        _fill(_MIRROR_ACCOUNT, "Long", 4045.0, opened_at, classification="mirror"),
        _fill(_MIRROR_ACCOUNT, "Short", 4046.0, closed_at, classification="mirror"),
    ]

    records = pma.build_copy_trade_parity_records([position], mirror_fills, source_fills)

    # Guard the premise: every P&L-derived signal really is silent here.
    assert records[0]["diff"] == pytest.approx(0.0)
    assert records[0]["source_pnl"] == pytest.approx(records[0]["mirror_pnl"])

    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["price_frame_divergence_position_count"] == 1
    assert records[0]["price_frame_max_delta_usd"] == pytest.approx(500.0)


def test_price_frame_detector_missing_point_value_warns_not_silent():
    source = [_fill("source", "Long", 1.0, datetime(2026, 7, 31, 18, 0), classification="matched_position")]
    mirror = [_fill("mirror", "Long", 2.0, datetime(2026, 7, 31, 18, 0), classification="mirror")]
    source[0]["instrument"] = "UNKNOWN SEP26"
    mirror[0]["instrument"] = "UNKNOWN SEP26"

    result = pma.detect_price_frame_divergence(source, mirror)

    assert result["diverged"] is False
    assert result["warnings"]


def test_unpaired_fills_outside_window_do_not_pair():
    source = [_fill("source", "Long", 4050.0, datetime(2026, 7, 31, 18, 0), classification="matched_position")]
    mirror = [_fill("mirror", "Long", 4057.4, datetime(2026, 7, 31, 18, 10), classification="mirror")]

    result = pma.detect_price_frame_divergence(source, mirror, "GC", pair_window_secs=60)

    assert result["pairs"] == []
    assert result["max_delta_usd"] is None


def test_records_always_carry_price_frame_keys():
    opened_at = datetime(2026, 7, 31, 18, 0)
    closed_at = datetime(2026, 7, 31, 18, 1)
    position = {
        "live_strategy_id": 757,
        "source_account": "source",
        "mirror_account": "mirror",
        "instrument_id": "GC.v.0",
        "position_id": 1,
        "contract_symbol": "GC SEP26",
        "quantity": 1,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "realized_pnl": 0.0,
        "entry_suspect": False,
        "mirror_account_status": "pa_active",
        "mirror_account_blown_date": None,
    }
    source_fills = [
        _fill("source", "Long", 4050.0, opened_at, classification="matched_position", position_id=1),
        _fill("source", "Short", 4050.1, closed_at, classification="matched_position", position_id=1),
    ]
    mirror_fills = [
        _fill("mirror", "Long", 4050.0, opened_at, classification="mirror"),
        _fill("mirror", "Short", 4050.1, closed_at, classification="mirror"),
    ]

    records = pma.build_copy_trade_parity_records([position], mirror_fills, source_fills)

    assert len(records) == 1
    assert "price_frame_divergence_position_count" in records[0]
    assert "price_frame_max_delta_usd" in records[0]
    assert "terminal_amnesty_refused" in records[0]
