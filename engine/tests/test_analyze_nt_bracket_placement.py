"""Tests for engine/scripts/analyze_nt_bracket_placement.py (issue #661, AC-5).

Stdlib-only module (no pandas/numpy import), loaded by file path — immune to the sibling
sys.modules-pollution class that bites the heavy engine test files.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_MOD_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "analyze_nt_bracket_placement.py"
_spec = importlib.util.spec_from_file_location("analyze_nt_bracket_placement", _MOD_PATH)
A = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = A  # register so dataclass introspection resolves the module
_spec.loader.exec_module(A)


def _line(epoch: float, payload: str) -> str:
    """Render a Rithmic API+.NET trace line with the real wire format."""
    return f"{epoch:.6f} [8948] [57] :  R | API+.NET 13.4.0.0 : {payload}"


def _order_lifecycle(submit: float, status: float, fill: float, oid: str) -> list[str]:
    return [
        _line(submit, "REngine::sendOrderList() : in"),
        _line(status, f"RCallbacks::StatusReport() : in ({oid})"),
        _line(fill, f"RCallbacks::FillReport() : in ({oid})"),
    ]


def _pnl(emit_ts: float, instr: str | None, net_pos: int) -> str:
    acct = "Bulenox|Bulenox|BX-M103090050562"
    mid = f"{acct},{instr}," if instr else f"{acct},"
    return _line(emit_ts + 0.5, f"RCallbacks::PnlUpdate({emit_ts:.6f},{mid}{net_pos}|U)")


# ── line / payload parsing ──────────────────────────────────────────────────────────────────
def test_line_regex_parses_real_format():
    raw = "1781700378.411657 [8948] [57] :  R | API+.NET 13.4.0.0 : RCallbacks::FillReport() : in (2562631811)"
    m = A._LINE_RE.match(raw)
    assert m is not None
    assert m.group("epoch") == "1781700378.411657"
    assert m.group("payload").strip() == "RCallbacks::FillReport() : in (2562631811)"


def test_callback_regex_extracts_order_id():
    m = A._CALLBACK_RE.match("RCallbacks::FillReport() : in (2562631811)")
    assert m.group("method") == "FillReport"
    assert m.group("oid") == "2562631811"


def test_parse_pnl_body_with_and_without_instrument():
    s1 = A._parse_pnl_body("1781700378.113671,Bulenox|Bulenox|BX-M103090050562,MNQU6.CME,1|U")
    assert s1 is not None and s1.instrument == "MNQU6.CME" and s1.net_pos == 1
    # account-level rollup omits the instrument field
    s2 = A._parse_pnl_body("1781700378.113678,Bulenox|Bulenox|BX-M103090050562,1|U")
    assert s2 is not None and s2.instrument is None and s2.net_pos == 1
    # negative (short) position parses
    s3 = A._parse_pnl_body("1781700378.0,Bulenox,MNQU6.CME,-2|U")
    assert s3.net_pos == -2


# ── order lifecycle + submit association ────────────────────────────────────────────────────
def test_order_events_capture_submit_status_fill():
    lines = _order_lifecycle(1000.000, 1000.050, 1000.250, "100")
    orders, _ = A.parse_trace(lines)
    o = orders["100"]
    assert o.submit_ts == pytest.approx(1000.000)
    assert o.status_ts == pytest.approx(1000.050)
    assert o.fill_ts == pytest.approx(1000.250)


def test_submit_not_associated_when_too_far_before_status():
    # a stale sendOrderList >30s before the status must NOT be claimed as this order's submit
    lines = [_line(900.0, "REngine::sendOrderList() : in")] + [
        _line(1000.050, "RCallbacks::StatusReport() : in (100)"),
        _line(1000.250, "RCallbacks::FillReport() : in (100)"),
    ]
    orders, _ = A.parse_trace(lines)
    assert orders["100"].submit_ts is None


# ── classification + pairing ────────────────────────────────────────────────────────────────
def _simple_round_trip_lines() -> list[str]:
    lines: list[str] = []
    lines += _order_lifecycle(1000.000, 1000.050, 1000.250, "100")   # entry
    lines.append(_pnl(1000.100, "MESU6.CME", 0))                     # flat just before fill
    lines.append(_pnl(1000.120, "MESU6.CME", 1))                     # 0 → 1 (opened)
    lines += _order_lifecycle(1015.000, 1015.050, 1015.200, "101")   # exit (slow: 15s later)
    lines.append(_pnl(1015.100, "MESU6.CME", 0))                     # 1 → 0 (flattened)
    return lines


def test_simple_round_trip_classification():
    orders, pnl = A.parse_trace(_simple_round_trip_lines())
    entries, rts = A.classify_and_pair(orders, pnl)
    assert [e.order_id for e in entries] == ["100"]
    assert len(rts) == 1
    assert rts[0].entry.order_id == "100" and rts[0].exit.order_id == "101"
    # entry fill 1000.250 → exit submit 1015.000 = 14.75s managed window
    assert rts[0].entry_fill_to_exit_submit_s == pytest.approx(14.75, abs=1e-3)
    assert rts[0].entry_fill_to_exit_fill_s == pytest.approx(14.95, abs=1e-3)


def test_scaled_position_yields_one_round_trip():
    """Entry + add + close (0→1→2→0) must be ONE round-trip spanning open→flatten, not three."""
    lines: list[str] = []
    lines += _order_lifecycle(2000.000, 2000.050, 2000.200, "200")   # entry
    lines.append(_pnl(2000.090, "MNQU6.CME", 0))
    lines.append(_pnl(2000.100, "MNQU6.CME", 1))                     # 0 → 1
    lines += _order_lifecycle(2005.000, 2005.050, 2005.200, "201")   # add
    lines.append(_pnl(2005.100, "MNQU6.CME", 2))                     # 1 → 2 (scale, not boundary)
    lines += _order_lifecycle(2010.000, 2010.050, 2010.200, "202")   # close all
    lines.append(_pnl(2010.100, "MNQU6.CME", 0))                     # 2 → 0
    orders, pnl = A.parse_trace(lines)
    entries, rts = A.classify_and_pair(orders, pnl)
    assert [e.order_id for e in entries] == ["200"]      # only the opening order is an entry
    assert len(rts) == 1
    assert rts[0].entry.order_id == "200" and rts[0].exit.order_id == "202"
    assert rts[0].entry_fill_to_exit_submit_s == pytest.approx(9.8, abs=1e-3)


def test_no_cancel_or_oco_in_atomic_bracket_case():
    """Ralph's atomic bracket => the trace has no wire stop/TP and no cancel/OCO; a held
    position that simply closes still yields a clean single round-trip with no phantom orders."""
    lines = _simple_round_trip_lines()
    # inject only PnL heartbeats while held — no second order, no cancel
    lines += [_pnl(1000.0 + 2 * i, "MESU6.CME", 1) for i in range(1, 6)]
    orders, pnl = A.parse_trace(lines)
    assert len(orders) == 2                       # exactly the entry + exit, nothing fabricated
    _, rts = A.classify_and_pair(orders, pnl)
    assert len(rts) == 1


# ── report shaping ──────────────────────────────────────────────────────────────────────────
def test_report_metrics_and_slow_classification():
    orders, pnl = A.parse_trace(_simple_round_trip_lines())
    entries, rts = A.classify_and_pair(orders, pnl)
    report = A.build_report(entries, rts, slow_threshold_s=10.0)
    assert report["entries_filled"] == 1
    assert report["round_trips"] == 1
    assert report["slow_trades"] == 1 and report["fast_trades"] == 0
    assert report["entry_submit_to_fill_ms"][0] == pytest.approx(250.0, abs=1.0)
    assert report["managed_window_s"][0] == pytest.approx(14.75, abs=1e-2)
    # text render must carry the limitation banner (ISC-3)
    txt = A.render_text(report, rts)
    assert "LIMITATION" in txt and "transmitted to the broker only when TRIGGERED" in txt


def test_fast_trade_below_threshold():
    lines: list[str] = []
    lines += _order_lifecycle(3000.000, 3000.050, 3000.250, "300")
    lines.append(_pnl(3000.090, "MESU6.CME", 0))
    lines.append(_pnl(3000.100, "MESU6.CME", 1))
    lines += _order_lifecycle(3002.000, 3002.050, 3002.200, "301")   # 2s round-trip = fast
    lines.append(_pnl(3002.100, "MESU6.CME", 0))
    orders, pnl = A.parse_trace(lines)
    entries, rts = A.classify_and_pair(orders, pnl)
    report = A.build_report(entries, rts, slow_threshold_s=10.0)
    assert report["fast_trades"] == 1 and report["slow_trades"] == 0


def test_pctile_helpers():
    assert A._pctile([], 0.5) is None
    assert A._pctile([5.0], 0.9) == 5.0
    assert A._pctile([0.0, 10.0], 0.5) == pytest.approx(5.0)
