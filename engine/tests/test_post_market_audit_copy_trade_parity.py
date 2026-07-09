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
    quantity: float = 1,
):
    return {
        "account": account,
        "instrument": "SI JUL26",
        "side": side,
        "quantity": quantity,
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


def test_mirror_exit_recorded_before_source_close_is_not_a_phantom_divergence():
    """#964 (2026-07-08, sid=363/pos=7735) shape: the source's recorded closed_at
    trails the mirror's real exit fill by 201s (source-side reconciliation lag),
    landing just outside the 120s strict window. Before the fix this dropped the
    real exit fill entirely -> "unclosed mirror quantity" warning -> a fabricated
    $100 divergence. The economics are clean (mirror closed at the same price as
    the source), so once the extended-window fallback recovers the real exit fill
    there should be no finding at all."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7735, opened, closed, 100.0), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        # 201s before `closed` -- outside the 120s strict window, inside the 300s fallback.
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=2),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_mirror_exit_extended_window_match_is_flagged_and_clears_the_unclosed_warning():
    """Same shape as above, but forced visible via entry_suspect so the recovered
    fill's diagnostics can be inspected directly: no unclosed-quantity warning,
    mirror_pnl matches source, and a fill_window_notes entry records the skew."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7735, opened, closed, 100.0, entry_suspect=True), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 100.00
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "exit leg matched" in pos["fill_window_notes"][0]
    assert "201s" in pos["fill_window_notes"][0]


def test_mirror_exit_beyond_extended_window_stays_unclosed_and_flagged():
    """A gap wider than the 300s extended fallback must NOT be silently matched --
    proves the fallback is bounded, not an unlimited nearest-fill search."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7736, opened, closed, 100.0), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        # 522s before `closed` -- beyond even the 300s extended window.
        _fill("Short", 62.010, _utc(2026, 7, 8, 14, 59, 0), quantity=2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert findings[0]["positions"][0]["warnings"] == ["unclosed mirror quantity 2 after replay"]
    assert findings[0]["positions"][0]["fill_window_notes"] == []


def test_partial_extended_match_does_not_overclaim_not_a_real_divergence():
    """The extended window can find MORE quantity than the strict pass without
    finding ENOUGH to close the leg. That must not emit the "not a real
    economic divergence" note (which would contradict the genuine unclosed
    warning sitting right next to it) -- it should be labeled as still short
    and genuinely divergent."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7737, opened, closed, 100.0), "quantity": 3},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=3),
        # In the strict 120s window (delta 42s).
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 7, 0), quantity=1),
        # Only reachable via the 300s extended window (delta 201s) -- still
        # leaves the leg 1 short of the needed quantity 3.
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=1),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert pos["warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert len(pos["fill_window_notes"]) == 1
    note = pos["fill_window_notes"][0]
    assert "partially recovered" in note
    assert "still short" in note
    assert "not a real" not in note


def test_entry_leg_beyond_strict_window_matches_via_extended_fallback():
    """The fallback is symmetric -- it must also recover an ENTRY fill that
    lands outside the strict window relative to opened_at, not just exit
    fills relative to closed_at."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7738, opened, closed, 100.0, entry_suspect=True), "quantity": 2},
    ]
    mirror_fills = [
        # 200s before `opened` -- outside the 120s strict window, inside the
        # 300s fallback. No other Long fill exists, so the strict pass finds 0.
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 44, 44), quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 7, 40), quantity=2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 100.00
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "entry leg matched" in pos["fill_window_notes"][0]
    assert "200s" in pos["fill_window_notes"][0]


def test_source_diagnostics_leg_also_uses_extended_window_fallback():
    """The fallback applies to BOTH call sites of _position_fills -- the mirror
    leg and the source-diagnostics leg used for source_fill_pnl/copy_slippage_pnl.
    Here the MIRROR fills close cleanly inside the strict window; only the
    SOURCE's own exit fill lands outside it (mirroring the real #964 shape,
    where source-side reconciliation lagged the true fill time)."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        _position(7739, opened, closed, 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 5), account=SOURCE, classification="matched_order"),
        # 201s before `closed` -- outside the strict window for the source leg too.
        _fill("Short", 62.020, _utc(2026, 7, 8, 15, 4, 21), account=SOURCE, classification="matched_position"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 8, 15, 7, 40)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 75.00
    assert round(pos["source_fill_pnl"], 2) == 100.00
    assert pos["source_warnings"] == []
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "exit leg matched" in pos["fill_window_notes"][0]
    assert "201s" in pos["fill_window_notes"][0]
