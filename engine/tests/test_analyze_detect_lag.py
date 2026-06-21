"""Tests for engine/scripts/analyze_detect_lag.py (issue #660, AC-4).

Stdlib-only module (no pandas/numpy import), loaded by file path — immune to the sibling
sys.modules-pollution class that bites the heavy engine test files.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

_MOD_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "analyze_detect_lag.py"
_spec = importlib.util.spec_from_file_location("analyze_detect_lag", _MOD_PATH)
A = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = A
_spec.loader.exec_module(A)


def _jline(lag, method=None, instrument="ES.v.0", sid="100", order_format=None) -> str:
    parts = [f"strategy_id={sid}", f"instrument={instrument}", "fill_price=7556.25",
             f"detect_lag_s={lag}", "poll_tick=1", f"lag_from_placed_s={lag}", "source=broker"]
    if method:
        parts.append(f"detect_method={method}")
        parts.append("db_poll_count=3")
    if order_format:
        parts.append(f"order_format={order_format}")
    return ("Jun 19 16:59:15 dora python[655978]: 2026-06-19 16:59:15,126 INFO "
            "src.live.executor: fast_poll_entry_fill_detected: " + " ".join(parts))


# ── parsing ─────────────────────────────────────────────────────────────────────────────────
def test_parse_real_format_with_method():
    recs, malformed = A.parse_lines([_jline(0.716, method="db", instrument="ES.v.0", sid="320")])
    assert malformed == 0 and len(recs) == 1
    r = recs[0]
    assert r.detect_lag_s == pytest.approx(0.716)
    assert r.detect_method == "db" and r.instrument == "ES.v.0"
    assert r.strategy_id == "320" and r.db_poll_count == 3 and r.order_format is None


def test_parse_older_line_without_method():
    """Pre-PR#659 lines omit detect_method/db_poll_count — detect_lag_s still required."""
    recs, malformed = A.parse_lines([_jline(25.14, method=None, instrument="PL.v.0")])
    assert malformed == 0 and len(recs) == 1
    assert recs[0].detect_method is None and recs[0].db_poll_count is None
    assert recs[0].detect_lag_s == pytest.approx(25.14)


def test_parse_malformed_line_counted_and_skipped():
    good = _jline(1.0, method="db")
    bad = ("Jun 19 16:59:15 dora python: src.live.executor: fast_poll_entry_fill_detected: "
           "strategy_id=1 instrument=ES.v.0 source=broker")  # no detect_lag_s
    noise = "Jun 19 16:59:15 dora python: some other unrelated log line"
    recs, malformed = A.parse_lines([good, bad, noise])
    assert len(recs) == 1 and malformed == 1   # noise (no marker) ignored, not malformed


def test_parse_order_format_when_present():
    recs, _ = A.parse_lines([_jline(1.0, method="db", order_format="atomic")])
    assert recs[0].order_format == "atomic"


def test_parse_rejects_non_finite_and_negative():
    """inf/nan/negative detect_lag_s would poison the distribution — count malformed, skip."""
    recs, malformed = A.parse_lines([
        _jline("inf", method="db"), _jline("nan", method="db"),
        _jline("-1.5", method="db"), _jline(1.0, method="db"),  # only this one is valid
    ])
    assert len(recs) == 1 and recs[0].detect_lag_s == pytest.approx(1.0)
    assert malformed == 3


# ── distribution math ───────────────────────────────────────────────────────────────────────
def test_pctile_and_distribution():
    assert A._pctile([], 0.5) is None
    assert A._pctile([5.0], 0.9) == 5.0
    assert A._pctile([0.0, 10.0], 0.5) == pytest.approx(5.0)
    d = A.distribution([1.0, 2.0, 3.0, 4.0])
    assert d["n"] == 4 and d["p50"] == pytest.approx(2.5) and d["max"] == 4.0


def test_distribution_empty():
    assert A.distribution([]) == {"n": 0}


# ── Mann-Whitney U ──────────────────────────────────────────────────────────────────────────
def test_mann_whitney_complete_separation_known_value():
    # a=[1,2,3,4], b=[5,6,7,8] → U=0; tie-free normal approx with continuity → p≈0.0304
    mw = A.mann_whitney_u([1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0])
    assert mw["U"] == pytest.approx(0.0)
    assert mw["median_delta"] == pytest.approx(4.0)
    assert mw["p"] == pytest.approx(0.0304, abs=2e-3)


def test_mann_whitney_identical_samples_not_significant():
    mw = A.mann_whitney_u([1.0, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0])
    assert mw["median_delta"] == pytest.approx(0.0)
    assert mw["p"] > 0.9                       # no difference → high p

def test_mann_whitney_empty_group():
    mw = A.mann_whitney_u([], [1.0, 2.0])
    assert mw["U"] is None and mw["p"] is None


# ── A/B compare + materiality ───────────────────────────────────────────────────────────────
def _records(pairs):
    """pairs = list of (lag, order_format) → records tagged with that order_format."""
    return [A.LagRecord(detect_lag_s=lag, detect_method="db", instrument="ES.v.0",
                        strategy_id="1", order_format=fmt, db_poll_count=3) for lag, fmt in pairs]


def test_compare_material_difference():
    recs = _records([(5.0 + 0.01 * i, "seq") for i in range(40)]
                    + [(1.0 + 0.01 * i, "atomic") for i in range(40)])
    res = A.compare(recs, "order_format", material_threshold=0.25)
    assert res["gate"] is False
    assert res["statistically_significant"] and res["practically_significant"]
    assert res["material"] is True


def test_compare_significant_but_not_practical_is_not_material():
    # tiny consistent shift (~0.10s < 0.25 threshold) over many samples → significant, not material
    recs = _records([(1.00 + 0.001 * i, "seq") for i in range(80)]
                    + [(1.10 + 0.001 * i, "atomic") for i in range(80)])
    res = A.compare(recs, "order_format", material_threshold=0.25)
    assert res["statistically_significant"] is True
    assert res["practically_significant"] is False
    assert res["material"] is False


def test_compare_single_order_format_gates():
    recs = A.parse_lines([_jline(1.0, method="db"), _jline(2.0, method="db")])[0]
    res = A.compare(recs, "order_format", material_threshold=0.25)
    assert res["gate"] is True and "no A/B possible" in res["reason"]


def test_compare_detect_method_available_today():
    recs = A.parse_lines([_jline(0.8, method="db"), _jline(0.9, method="db"),
                          _jline(3.5, method="ct_rest"), _jline(3.6, method="ct_rest")])[0]
    res = A.compare(recs, "detect_method", material_threshold=0.25)
    assert res["gate"] is False
    assert {res["group_a"], res["group_b"]} == {"db", "ct_rest"}


# ── report + render ─────────────────────────────────────────────────────────────────────────
def test_build_report_structure_and_gate_note():
    recs, malformed = A.parse_lines([_jline(0.8, method="db"), _jline(3.5, method="ct_rest")])
    report = A.build_report(recs, malformed, "order_format", 0.25, top_instruments=8)
    assert report["total_samples"] == 2
    assert report["order_format_present"] is False
    assert set(report["by_detect_method"]) == {"db", "ct_rest"}
    txt = A.render_text(report)
    assert "GATE" in txt and "no order_format tag" in txt


def test_render_material_verdict_present():
    recs = _records([(5.0, "seq")] * 30 + [(1.0, "atomic")] * 30)
    report = A.build_report(recs, 0, "order_format", 0.25, 8)
    txt = A.render_text(report)
    assert "MATERIAL" in txt and "Mann-Whitney" in txt


# ── main() CLI ──────────────────────────────────────────────────────────────────────────────
def test_main_file_not_found_returns_2(capsys):
    assert A.main(["/no/such/journal.log"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_main_empty_input_clean(tmp_path, capsys):
    f = tmp_path / "empty.log"
    f.write_text("")
    assert A.main([str(f)]) == 0
    assert "Total samples : 0" in capsys.readouterr().out


def test_main_json_output(tmp_path, capsys):
    f = tmp_path / "j.log"
    f.write_text("\n".join(_jline(x, method="db") for x in (0.8, 1.2, 0.9)) + "\n")
    assert A.main([str(f), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_samples"] == 3 and payload["overall"]["n"] == 3


def test_main_reads_stdin(monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(
        _jline(x, method="db") for x in (0.5, 0.6, 0.7)) + "\n"))
    assert A.main([]) == 0
    assert "Total samples : 3" in capsys.readouterr().out


def test_compare_excludes_dominant_unspecified_group():
    """A large 'unspecified' (older no-method) group must not be treated as a comparison
    group for detect_method — the A/B is between the real db/ct_rest groups."""
    recs = A.parse_lines(
        [_jline(9.9) for _ in range(50)]                      # 50 old lines, no detect_method
        + [_jline(0.8, method="db") for _ in range(10)]
        + [_jline(3.5, method="ct_rest") for _ in range(10)]
    )[0]
    res = A.compare(recs, "detect_method", material_threshold=0.25)
    assert res["gate"] is False
    assert {res["group_a"], res["group_b"]} == {"db", "ct_rest"}
