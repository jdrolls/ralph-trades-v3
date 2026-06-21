"""Tests for engine/scripts/analyze_nt_bracket_placement.py (issue #661, AC-5).

Stdlib-only module (no pandas/numpy import), loaded by file path — immune to the sibling
sys.modules-pollution class that bites the heavy engine test files.
"""
from __future__ import annotations

import importlib.util
import json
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
    # account-level rollup omits the instrument field (account token has '|', not _INSTR_RE)
    s2 = A._parse_pnl_body("1781700378.113678,Bulenox|Bulenox|BX-M103090050562,1|U")
    assert s2 is not None and s2.instrument is None and s2.net_pos == 1
    # negative (short) position parses
    s3 = A._parse_pnl_body("1781700378.0,Bulenox,MNQU6.CME,-2|U")
    assert s3.net_pos == -2


def test_parse_pnl_body_only_reads_field_before_netpos():
    """Forge L1: instrument comes ONLY from the field immediately before net-position, so a
    comma-bearing earlier token shaped like SYMBOL.EXCH is not misread."""
    s = A._parse_pnl_body("100.0,DECOY.XX,MNQU6.CME,1|U")
    assert s.instrument == "MNQU6.CME"  # DECOY.XX (earlier field) is NOT picked up


# ── order lifecycle + submit association ────────────────────────────────────────────────────
def test_order_events_capture_submit_status_fill():
    orders, _pnl_s, _stats = A.parse_trace(_order_lifecycle(1000.000, 1000.050, 1000.250, "100"))
    o = orders["100"]
    assert o.submit_ts == pytest.approx(1000.000)
    assert o.status_ts == pytest.approx(1000.050)
    assert o.fill_ts == pytest.approx(1000.250)


def test_submit_not_associated_when_too_far_before_status():
    # a stale sendOrderList >30s before the status must NOT be claimed; it counts as unmatched
    lines = [_line(900.0, "REngine::sendOrderList() : in")] + [
        _line(1000.050, "RCallbacks::StatusReport() : in (100)"),
        _line(1000.250, "RCallbacks::FillReport() : in (100)"),
    ]
    orders, _pnl_s, stats = A.parse_trace(lines)
    assert orders["100"].submit_ts is None
    assert stats["unmatched_submits"] == 1


def test_interleaved_submits_associate_fifo():
    """Forge H1: send A, send B, status A, status B → A keeps A's submit, B keeps B's
    (a scalar 'last submit' would give A=B's ts and drop B)."""
    lines = [
        _line(1000.000, "REngine::sendOrderList() : in"),  # submit 900
        _line(1000.100, "REngine::sendOrderList() : in"),  # submit 901
        _line(1000.200, "RCallbacks::StatusReport() : in (900)"),
        _line(1000.300, "RCallbacks::StatusReport() : in (901)"),
        _line(1000.400, "RCallbacks::FillReport() : in (900)"),
        _line(1000.450, "RCallbacks::FillReport() : in (901)"),
    ]
    orders, _pnl_s, stats = A.parse_trace(lines)
    assert orders["900"].submit_ts == pytest.approx(1000.000)
    assert orders["901"].submit_ts == pytest.approx(1000.100)
    assert stats["unmatched_submits"] == 0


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
    orders, pnl, _stats = A.parse_trace(_simple_round_trip_lines())
    entries, rts, stats = A.classify_and_pair(orders, pnl)
    assert [e.order_id for e in entries] == ["100"]
    assert len(rts) == 1
    assert rts[0].entry.order_id == "100" and rts[0].exit.order_id == "101"
    assert rts[0].entry.instrument == "MESU6.CME"
    assert rts[0].entry_fill_to_exit_submit_s == pytest.approx(14.75, abs=1e-3)
    assert rts[0].entry_fill_to_exit_fill_s == pytest.approx(14.95, abs=1e-3)
    assert stats["unclassified_fills"] == 0 and stats["ambiguous_instrument_fills"] == 0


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
    orders, pnl, _stats = A.parse_trace(lines)
    entries, rts, _s = A.classify_and_pair(orders, pnl)
    assert [e.order_id for e in entries] == ["200"]      # only the opening order is an entry
    assert len(rts) == 1
    assert rts[0].entry.order_id == "200" and rts[0].exit.order_id == "202"
    assert rts[0].entry_fill_to_exit_submit_s == pytest.approx(9.8, abs=1e-3)


def test_rapid_scale_in_does_not_steal_opening_fill():
    """Forge H3: 0→1 and 1→2 both fall inside the opening fill's window. Monotonic 1:1
    consumption (earliest unconsumed) must still classify the opening order as an ENTRY —
    the old max()/latest-in-window logic would bind it to the 1→2 scale and drop the entry."""
    lines: list[str] = []
    lines += _order_lifecycle(99.900, 99.950, 100.300, "910")
    lines.append(_pnl(100.000, "MNQU6.CME", 0))
    lines.append(_pnl(100.050, "MNQU6.CME", 1))                      # 0 → 1 (opening)
    lines += _order_lifecycle(100.100, 100.150, 100.500, "911")
    lines.append(_pnl(100.400, "MNQU6.CME", 2))                      # 1 → 2 (scale, ~0.1s later)
    orders, pnl, _stats = A.parse_trace(lines)
    entries, _rts, stats = A.classify_and_pair(orders, pnl)
    assert [e.order_id for e in entries] == ["910"]      # entry recognized despite nearby scale
    assert stats["unclassified_fills"] == 0


def test_long_short_flip_yields_two_entries_two_round_trips():
    """Forge H2: 0→1→-1→0. The 1→-1 flip closes the long AND opens the short with the same
    order; reported as 2 entries and 2 round-trips, not a single long↔short-flatten span."""
    lines: list[str] = []
    lines += _order_lifecycle(200.000, 200.050, 200.200, "920")     # LONG
    lines.append(_pnl(200.090, "MNQU6.CME", 0))
    lines.append(_pnl(200.100, "MNQU6.CME", 1))                      # 0 → 1
    lines += _order_lifecycle(205.000, 205.050, 205.200, "921")     # FLIP
    lines.append(_pnl(205.100, "MNQU6.CME", -1))                     # 1 → -1 (direct flip)
    lines += _order_lifecycle(210.000, 210.050, 210.200, "922")     # COVER
    lines.append(_pnl(210.100, "MNQU6.CME", 0))                     # -1 → 0
    orders, pnl, _stats = A.parse_trace(lines)
    entries, rts, _s = A.classify_and_pair(orders, pnl)
    assert sorted(e.order_id for e in entries) == ["920", "921"]
    pairs = {(rt.entry.order_id, rt.exit.order_id) for rt in rts}
    assert pairs == {("920", "921"), ("921", "922")}


def test_multi_instrument_attribution_when_unambiguous():
    """Forge H4: two instruments traded far enough apart that each fill has only ITS
    instrument's transition in-window → each order attributed to the right instrument."""
    lines: list[str] = []
    lines += _order_lifecycle(300.000, 300.050, 300.200, "930")     # MES_IN
    lines.append(_pnl(300.090, "MESU6.CME", 0))
    lines.append(_pnl(300.100, "MESU6.CME", 1))                      # MES 0→1
    lines += _order_lifecycle(320.000, 320.050, 320.400, "931")     # MNQ_IN
    lines.append(_pnl(320.290, "MNQU6.CME", 0))
    lines.append(_pnl(320.300, "MNQU6.CME", 1))                      # MNQ 0→1
    lines += _order_lifecycle(310.000, 310.050, 310.200, "932")     # MES_OUT
    lines.append(_pnl(310.100, "MESU6.CME", 0))                      # MES 1→0
    lines += _order_lifecycle(330.000, 330.050, 330.400, "933")     # MNQ_OUT
    lines.append(_pnl(330.300, "MNQU6.CME", 0))                      # MNQ 1→0
    orders, pnl, _stats = A.parse_trace(lines)
    entries, rts, stats = A.classify_and_pair(orders, pnl)
    by_id = {o.order_id: o.instrument for o in entries}
    assert by_id["930"] == "MESU6.CME" and by_id["931"] == "MNQU6.CME"
    assert {(rt.entry.order_id, rt.entry.instrument) for rt in rts} == {
        ("930", "MESU6.CME"), ("931", "MNQU6.CME")}
    assert stats["ambiguous_instrument_fills"] == 0


def test_ambiguous_instrument_is_counted_not_guessed():
    """Forge H4: when ≥2 instruments have an in-window transition for one fill, the order is
    flagged ambiguous and NOT attributed by proximity."""
    lines: list[str] = []
    lines += _order_lifecycle(400.000, 400.050, 400.200, "940")     # AMB
    lines.append(_pnl(400.090, "MESU6.CME", 0))
    lines.append(_pnl(400.100, "MESU6.CME", 1))                      # MES 0→1 @ ~fill-0.1
    lines.append(_pnl(400.290, "MNQU6.CME", 0))
    lines.append(_pnl(400.300, "MNQU6.CME", 1))                      # MNQ 0→1 @ ~fill+0.1 (slack)
    orders, pnl, _stats = A.parse_trace(lines)
    entries, rts, stats = A.classify_and_pair(orders, pnl)
    assert entries == [] and rts == []
    assert stats["ambiguous_instrument_fills"] == 1


def test_no_cancel_or_oco_in_atomic_bracket_case():
    """Ralph's atomic bracket => the trace has no wire stop/TP and no cancel/OCO; a held
    position that simply closes still yields a clean single round-trip with no phantom orders."""
    lines = _simple_round_trip_lines()
    lines += [_pnl(1000.0 + 2 * i, "MESU6.CME", 1) for i in range(1, 6)]  # held heartbeats
    orders, pnl, _stats = A.parse_trace(lines)
    assert len(orders) == 2                       # exactly the entry + exit, nothing fabricated
    _, rts, _s = A.classify_and_pair(orders, pnl)
    assert len(rts) == 1


# ── fallback gating (Forge M1) ──────────────────────────────────────────────────────────────
def _no_position_lines() -> list[str]:
    return _order_lifecycle(500.0, 500.05, 500.2, "500") + _order_lifecycle(510.0, 510.05, 510.2, "501")


def test_no_position_fallback_off_marks_unclassified():
    orders, pnl, _stats = A.parse_trace(_no_position_lines())
    entries, rts, stats = A.classify_and_pair(orders, pnl, allow_fallback=False)
    assert entries == [] and rts == []
    assert stats["unclassified_fills"] == 2 and stats["fallback_fills"] == 0


def test_no_position_fallback_on_alternates():
    orders, pnl, _stats = A.parse_trace(_no_position_lines())
    entries, rts, stats = A.classify_and_pair(orders, pnl, allow_fallback=True)
    assert [e.order_id for e in entries] == ["500"]
    assert len(rts) == 1 and (rts[0].entry.order_id, rts[0].exit.order_id) == ("500", "501")
    assert stats["fallback_fills"] == 2


# ── report shaping ──────────────────────────────────────────────────────────────────────────
def test_report_metrics_and_slow_classification():
    orders, pnl, parse_stats = A.parse_trace(_simple_round_trip_lines())
    entries, rts, cstats = A.classify_and_pair(orders, pnl)
    report = A.build_report(entries, rts, slow_threshold_s=10.0, coverage={**parse_stats, **cstats})
    assert report["entries_filled"] == 1
    assert report["round_trips"] == 1
    assert report["slow_trades"] == 1 and report["fast_trades"] == 0
    assert report["entry_submit_to_fill_ms"][0] == pytest.approx(250.0, abs=1.0)
    assert report["managed_window_s"][0] == pytest.approx(14.75, abs=1e-2)
    assert report["unclassified_fills"] == 0 and report["unmatched_submits"] == 0
    # text render must carry the limitation banner (ISC-3)
    txt = A.render_text(report, rts)
    assert "LIMITATION" in txt and "transmitted to the broker only when TRIGGERED" in txt


def test_coverage_banner_appears_when_gap_present():
    report = A.build_report([], [], slow_threshold_s=10.0, coverage={"unclassified_fills": 3})
    txt = A.render_text(report, [])
    assert "COVERAGE GAP" in txt and "unclassified_fills        : 3" in txt


def test_fast_trade_below_threshold():
    lines: list[str] = []
    lines += _order_lifecycle(3000.000, 3000.050, 3000.250, "300")
    lines.append(_pnl(3000.090, "MESU6.CME", 0))
    lines.append(_pnl(3000.100, "MESU6.CME", 1))
    lines += _order_lifecycle(3002.000, 3002.050, 3002.200, "301")   # 2s round-trip = fast
    lines.append(_pnl(3002.100, "MESU6.CME", 0))
    orders, pnl, _stats = A.parse_trace(lines)
    entries, rts, _s = A.classify_and_pair(orders, pnl)
    report = A.build_report(entries, rts, slow_threshold_s=10.0)
    assert report["fast_trades"] == 1 and report["slow_trades"] == 0


def test_pctile_helpers():
    assert A._pctile([], 0.5) is None
    assert A._pctile([5.0], 0.9) == 5.0
    assert A._pctile([0.0, 10.0], 0.5) == pytest.approx(5.0)


# ── main() CLI paths ────────────────────────────────────────────────────────────────────────
def test_main_file_not_found_returns_2(capsys):
    rc = A.main(["/no/such/trace/file.xyz"])
    assert rc == 2
    assert "cannot read" in capsys.readouterr().err


def test_main_empty_input_is_clean_zero(tmp_path, capsys):
    f = tmp_path / "empty.txt"
    f.write_text("")
    rc = A.main([str(f)])
    assert rc == 0
    assert "Entries filled : 0" in capsys.readouterr().out


def test_main_json_output_round_trips(tmp_path, capsys):
    f = tmp_path / "trace.txt"
    f.write_text("\n".join(_simple_round_trip_lines()) + "\n")
    rc = A.main([str(f), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["round_trips"] == 1 and payload["entries_filled"] == 1
