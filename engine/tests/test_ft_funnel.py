"""
Tests for scripts/ft_funnel.py (issue #489) — FT-pipeline daily funnel surface.

Pure-logic tests on classify/blocker/rank/render — no DB. Pollution-immune by construction
(no pandas / src.config / sqlalchemy import at module scope; load_seats is the only DB fn and
is not exercised here).
"""

import os
import sys
import importlib.util

import pytest


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "ft_funnel.py")
_spec = importlib.util.spec_from_file_location("ft_funnel_under_test", _MOD_PATH)
ff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ff)


def _seat(seat_id, status, matched=0, regimes=0, fail_reason=None, instrument="MNQ",
          role="bench", edge_status="edge_validated", t0=0, t1=0, t2=0, verified_at=None,
          bench_row_id=None, firm=None, forward_score_eval=None, sim_trade_count=None):
    return {
        "seat_id": seat_id, "execution_status": status, "matched_trades": matched,
        "regime_buckets_covered": regimes, "fail_reason": fail_reason, "instrument": instrument,
        "role": role, "edge_status": edge_status, "t0_count": t0, "t1_count": t1, "t2_count": t2,
        "execution_verified_at": verified_at, "bench_row_id": bench_row_id, "firm": firm,
        "forward_score_eval": forward_score_eval, "sim_trade_count": sim_trade_count,
    }


# ── classify ──────────────────────────────────────────────────────────────────

def test_classify_seat_mapping():
    assert ff.classify_seat("execution_verified") == ff._VERIFIED
    assert ff.classify_seat("pending") == ff._PENDING
    assert ff.classify_seat("verifying") == ff._PENDING
    assert ff.classify_seat("exec_failed") == ff._FAILED
    assert ff.classify_seat("quarantined") == ff._FAILED
    assert ff.classify_seat("grandfathered") == ff._GRANDFATHERED
    assert ff.classify_seat(None) == ff._OTHER
    assert ff.classify_seat("weird") == ff._OTHER


# ── pending blocker (concrete remaining) ────────────────────────────────────────

def test_pending_remaining_counts():
    assert ff.pending_remaining(_seat(1, "pending", matched=2, regimes=0), 20, 1) == (18, 1)
    assert ff.pending_remaining(_seat(1, "pending", matched=20, regimes=1), 20, 1) == (0, 0)
    assert ff.pending_remaining(_seat(1, "pending", matched=25, regimes=3), 20, 1) == (0, 0)  # clamped


def test_pending_blocker_trades_and_regimes():
    b = ff.pending_blocker(_seat(1, "pending", matched=2, regimes=0), 20, 1)
    assert "need 18 more matched trades" in b
    assert "need 1 more regime bucket" in b


def test_pending_blocker_singular_plural():
    assert "1 more matched trade" in ff.pending_blocker(_seat(1, "pending", matched=19, regimes=1), 20, 1)
    assert "more matched trades" in ff.pending_blocker(_seat(1, "pending", matched=5, regimes=1), 20, 1)


def test_pending_blocker_falls_back_to_fail_reason_when_counts_satisfied():
    # matched + regimes satisfied but still pending (e.g. sessions) -> persisted fail_reason.
    row = _seat(1, "verifying", matched=20, regimes=1, fail_reason="defer: sessions 2 below minimum 3")
    assert ff.pending_blocker(row, 20, 1) == "defer: sessions 2 below minimum 3"


def test_pending_blocker_default_when_never_scored():
    row = _seat(1, "pending", matched=20, regimes=1, fail_reason=None)
    assert ff.pending_blocker(row, 20, 1) == "awaiting first verify pass"


def test_failed_reason_surfaces_t0():
    row = _seat(9, "quarantined", fail_reason="T0 fatal: 3 trades exceeded band 8 ticks")
    assert "band 8 ticks" in ff.failed_reason(row)
    assert ff.failed_reason(_seat(9, "exec_failed", fail_reason=None)).startswith("(no reason")


# ── ranking (action-needed) ─────────────────────────────────────────────────────

def test_build_funnel_ranks_failed_first_verified_idle_demoted():
    rows = [
        _seat(1, "execution_verified", matched=25, regimes=2),   # verified -> demoted
        _seat(2, "pending", matched=18, regimes=1),              # pending, 2 remaining
        _seat(3, "exec_failed", fail_reason="T0 fatal"),         # failed -> top
        _seat(4, "grandfathered", role="live"),                  # grandfathered -> bottom
        _seat(5, "pending", matched=1, regimes=0),               # pending, 19 + 1 remaining
    ]
    f = ff.build_funnel(rows, 20, 1)
    order = [r["seat_id"] for r in f["rows"]]
    # failed(3) first; then pending closest-to-verify (2 before 5); then verified(1); then grandfathered(4)
    assert order == [3, 2, 5, 1, 4]
    assert f["counts"] == {ff._VERIFIED: 1, ff._PENDING: 2, ff._FAILED: 1,
                           ff._GRANDFATHERED: 1, ff._OTHER: 0, "total": 5}


def test_pending_subsort_closest_first():
    rows = [
        _seat(10, "pending", matched=5, regimes=1),    # 15 remaining
        _seat(11, "pending", matched=19, regimes=1),   # 1 remaining  -> first
        _seat(12, "pending", matched=10, regimes=1),   # 10 remaining
    ]
    f = ff.build_funnel(rows, 20, 1)
    assert [r["seat_id"] for r in f["rows"]] == [11, 12, 10]


def test_empty_cohort_is_benign():
    f = ff.build_funnel([], 20, 1)
    assert f["counts"]["total"] == 0
    assert "no FT-pipeline seats" in ff.render_telegram(f)
    assert ff.summary_line(f) == "SUMMARY verified=0 pending=0 failed=0 grandfathered=0 other=0 total=0"


# ── rendering ────────────────────────────────────────────────────────────────

def test_render_telegram_shows_failed_full_and_pending_blockers():
    rows = [
        _seat(3, "exec_failed", instrument="GC", fail_reason="T0 fatal: opening basis mismatch"),
        _seat(2, "pending", instrument="ES", matched=18, regimes=1),
    ]
    msg = ff.render_telegram(ff.build_funnel(rows, 20, 1))
    assert "seat#3 GC" in msg and "opening basis mismatch" in msg     # failed reason shown
    assert "seat#2 ES" in msg and "need 2 more matched trades" in msg  # pending blocker shown
    assert "verified 0" in msg and "failed 1" in msg                   # header counts


def test_failed_rows_render_bench_context_stdout_and_telegram():
    row = _seat(3, "exec_failed", instrument="GC", fail_reason="T0 fatal: basis",
                bench_row_id=258, firm="apex", forward_score_eval=87.5, sim_trade_count=24)
    funnel = ff.build_funnel([row], 20, 1)
    rec = funnel["rows"][0]
    assert rec["bench_row_id"] == 258
    assert rec["firm"] == "apex"
    assert rec["forward_score_eval"] == 87.5
    assert rec["sim_trade_count"] == 24
    assert rec["bench_context"] == {
        "bench_row_id": 258,
        "firm": "apex",
        "forward_score_eval": 87.5,
        "sim_trade_count": 24,
    }
    out = ff.render_stdout(funnel)
    msg = ff.render_telegram(funnel)
    assert "bench#258 · apex · eval=87.5 · sim_trades=24" in out
    assert "bench#258 · apex · eval=87.5 · sim_trades=24" in msg


def test_render_telegram_caps_pending_and_notes_overflow():
    rows = [_seat(100 + i, "pending", matched=i, regimes=1) for i in range(10)]
    msg = ff.render_telegram(ff.build_funnel(rows, 20, 1), max_pending=3)
    assert "and 7 more pending" in msg


def test_render_telegram_escapes_dynamic_text():
    row = _seat(3, "exec_failed", instrument="A&B", fail_reason="bad <tag> & stuff",
                bench_row_id=44, firm="apex <main>", forward_score_eval="8 < 9",
                sim_trade_count=12)
    msg = ff.render_telegram(ff.build_funnel([row], 20, 1))
    assert "&amp;" in msg and "&lt;tag&gt;" in msg
    assert "<tag>" not in msg          # raw angle brackets must be escaped
    assert "apex &lt;main&gt;" in msg and "8 &lt; 9" in msg
    assert "apex <main>" not in msg and "8 < 9" not in msg


def test_summary_line_counts():
    rows = [_seat(1, "execution_verified"), _seat(2, "pending", matched=1),
            _seat(3, "quarantined"), _seat(4, "grandfathered", role="live")]
    assert ff.summary_line(ff.build_funnel(rows, 20, 1)) == \
        "SUMMARY verified=1 pending=1 failed=1 grandfathered=1 other=0 total=4"


# ── defensive _g (Row / attribute access) ──────────────────────────────────────

def test_g_reads_dict_and_object():
    class _Obj:
        def __init__(self):
            self.seat_id = 7
    assert ff._g({"seat_id": 5}, "seat_id") == 5
    assert ff._g(_Obj(), "seat_id") == 7
    assert ff._g({}, "missing", "dflt") == "dflt"


def test_enrich_row_never_raises_on_sparse_row():
    rec = ff.enrich_row({"execution_status": "pending"}, 20, 1)
    assert rec["bucket"] == ff._PENDING
    assert rec["matched_remaining"] == 20      # missing matched_trades -> 0 -> 20 remaining
    assert "blocker" in rec


def test_render_stdout_buckets_and_edge_status():
    rows = [
        _seat(3, "exec_failed", instrument="GC", fail_reason="T0 fatal: basis"),
        _seat(2, "pending", instrument="ES", matched=18, regimes=1),
        _seat(1, "execution_verified", instrument="MNQ", edge_status="edge_validated"),
        _seat(4, "execution_verified", instrument="NQ", edge_status="discovered"),  # else branch of ternary
        _seat(5, "grandfathered", instrument="SI", role="live"),
    ]
    out = ff.render_stdout(ff.build_funnel(rows, 20, 1))
    assert "[failed" in out and "T0: T0 fatal: basis" in out
    assert "[pending" in out and "need 2 more matched trades" in out
    assert "verified-idle (edge_validated)" in out          # promotable verified
    assert "verified-idle (edge=discovered)" in out         # the ternary else branch
    assert "[grandfathered" in out


def test_funnel_json_roundtrips():
    # The --json branch emits json.dumps(funnel, default=str); the dashboard data-source
    # contract must round-trip (datetimes/None coerced by default=str).
    import json
    rows = [_seat(3, "exec_failed", fail_reason="T0"), _seat(2, "pending", matched=5),
            _seat(1, "execution_verified", verified_at="2026-06-05T00:00:00")]
    funnel = ff.build_funnel(rows, 20, 1)
    parsed = json.loads(json.dumps(funnel, default=str))
    assert parsed["counts"]["total"] == 3
    assert parsed["counts"]["failed"] == 1
    assert {r["bucket"] for r in parsed["rows"]} == {"failed", "pending", "verified"}
    assert parsed["rows"][0]["bucket"] == "failed"          # ranking preserved through JSON


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
