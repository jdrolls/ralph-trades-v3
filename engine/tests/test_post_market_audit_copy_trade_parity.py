"""Regression tests for post_market_audit copy-trade P&L parity (#938)."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


SOURCE = "SimCT-Bulenox-1"
MIRROR = "BX103090-08"


def _position(
    position_id: int,
    opened_at: datetime,
    closed_at: datetime,
    realized_pnl: float,
    *,
    entry_suspect: bool = False,
):
    return {
        "live_strategy_id": 228,
        "source_account": SOURCE,
        "mirror_account": MIRROR,
        "instrument_id": "SI.v.0",
        "position_id": position_id,
        "contract_symbol": "SI JUL26",
        "quantity": 1,
        "avg_entry_price": 62.0,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "realized_pnl": realized_pnl,
        "entry_suspect": entry_suspect,
    }


def _fill(
    side: str,
    price: float,
    nt_time: datetime,
    *,
    account: str = MIRROR,
    classification: str = "mirror",
):
    return {
        "account": account,
        "instrument": "SI JUL26",
        "side": side,
        "quantity": 1,
        "price": price,
        "nt_time": nt_time,
        "classification": classification,
        "matched_position_id": None,
    }


def test_reconstruct_copy_trade_mirror_pnl_si_roundtrips():
    audit = load_post_market_audit_module()
    result = audit.reconstruct_copy_trade_mirror_pnl(
        [
            _fill("Long", 62.190, _utc(2026, 7, 6, 14, 0)),
            _fill("Short", 62.170, _utc(2026, 7, 6, 14, 1)),
            _fill("Short", 62.045, _utc(2026, 7, 6, 15, 0)),
            _fill("Long", 62.130, _utc(2026, 7, 6, 15, 1)),
        ],
        "SI",
    )
    assert result["warnings"] == []
    assert round(result["pnl"], 2) == -525.00
    assert [round(rt["pnl"], 2) for rt in result["roundtrips"]] == [-100.00, -425.00]


def test_alpha_wolf_copy_trade_parity_flags_source_positive_mirror_negative_and_suspect():
    """2026-07-06 issue shape: source +2475, mirror -525, suspect source entry."""
    audit = load_post_market_audit_module()
    positions = [
        _position(7426, _utc(2026, 7, 6, 14, 0), _utc(2026, 7, 6, 14, 1), 2575.0, entry_suspect=True),
        _position(7427, _utc(2026, 7, 6, 15, 0), _utc(2026, 7, 6, 15, 1), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 6, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 6, 14, 0, 55)),
        _fill("Short", 62.045, _utc(2026, 7, 6, 15, 0, 5)),
        _fill("Long", 62.130, _utc(2026, 7, 6, 15, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    f = findings[0]
    assert f["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert f["live_strategy_id"] == 228
    assert f["source_account"] == SOURCE
    assert f["mirror_account"] == MIRROR
    assert round(f["source_pnl"], 2) == 2475.00
    assert round(f["mirror_pnl"], 2) == -525.00
    assert round(f["diff"], 2) == 3000.00
    assert f["entry_suspect_count"] == 1
    assert f["positions"][0]["position_id"] == 7426
    assert f["positions"][0]["entry_suspect"] is True


def test_clean_copy_trade_day_has_no_findings_when_mirror_fills_match_source_pnl():
    audit = load_post_market_audit_module()
    positions = [
        _position(8001, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_partial_mirror_fills_replay_as_clean_fifo_roundtrip():
    audit = load_post_market_audit_module()
    result = audit.reconstruct_copy_trade_mirror_pnl(
        [
            _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
            _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 6)),
            _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
            _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 56)),
        ],
        "SI",
    )

    assert result["warnings"] == []
    assert round(result["pnl"], 2) == -200.00
    assert [rt["quantity"] for rt in result["roundtrips"]] == [1.0, 1.0]


def test_adjacent_clean_roundtrips_do_not_double_count_padded_windows():
    audit = load_post_market_audit_module()
    positions = [
        _position(8101, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), -100.0),
        _position(8102, _utc(2026, 7, 7, 14, 2), _utc(2026, 7, 7, 14, 3), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 2, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 2, 55)),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_copy_trade_parity_uses_mirror_nt_executions_not_source_live_positions_alone():
    """A positive source live_positions P&L is not enough; mirror fills can prove loss."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8002, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert round(findings[0]["source_pnl"], 2) == 100.00
    assert round(findings[0]["mirror_pnl"], 2) == -100.00


def test_copy_trade_parity_reports_source_fill_slippage_same_direction_mismatch():
    """Same-sign copy slippage: source and mirror both win, but not equally."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8003, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 7, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    assert len(findings) == 1
    f = findings[0]
    assert round(f["source_pnl"], 2) == 100.00
    assert round(f["source_fill_pnl"], 2) == 100.00
    assert round(f["mirror_pnl"], 2) == 75.00
    assert round(f["source_vs_mirror_slippage"], 2) == 25.00
    assert round(f["copy_slippage_pnl"], 2) == 25.00
    assert round(f["positions"][0]["source_fill_pnl"], 2) == 100.00
    assert round(f["positions"][0]["copy_slippage_pnl"], 2) == 25.00
    assert f["positions"][0]["source_fills"] == source_fills


def test_copy_trade_source_diagnostics_reusable_across_multiple_mirrors():
    """One source fill stream can diagnose each prop mirror independently."""
    audit = load_post_market_audit_module()
    mirror_2 = "BX-SECOND"
    positions = [
        _position(8004, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
        {**_position(8004, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0), "mirror_account": mirror_2},
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 7, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 7, 14, 0, 55)),
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 6), account=mirror_2),
        _fill("Short", 62.010, _utc(2026, 7, 7, 14, 0, 56), account=mirror_2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    by_mirror = {f["mirror_account"]: f for f in findings}
    assert set(by_mirror) == {MIRROR, mirror_2}
    assert round(by_mirror[MIRROR]["source_fill_pnl"], 2) == 100.00
    assert round(by_mirror[mirror_2]["source_fill_pnl"], 2) == 100.00
    assert round(by_mirror[mirror_2]["copy_slippage_pnl"], 2) == 50.00
