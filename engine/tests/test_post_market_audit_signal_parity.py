"""Regression tests for the issue #312 signal-emission parity dimension.

Coverage targets (#315 HIGH 5-7, pr-test-analyzer):
  1. compute_signal_parity arithmetic across all three buckets
     (matched, emitted_but_not_executed, expected_but_not_emitted).
  2. HARD-alert gate fires iff expected_but_not_emitted > 0 AND
     data_freshness == 'fresh' AND not bench.
  3. parse_executor_logs recognises EACH of the 7 real suppression
     markers AND the list-format startup_no_daily_loss_limit line.
  4. send_hard_telegram_alert with a stub transport — exercises the
     placeholder-cred refusal AND HTTP-status branching.

Tests load the script module via importlib (same pattern as
test_post_market_audit_classifier.py) since scripts/ is not a package.
"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ────────────────────────────────────────────────────────────────────────
# Fixture helpers
# ────────────────────────────────────────────────────────────────────────


def _strategy_tuple(sid: int, instrument: str = "ES.v.0"):
    """Match the load_live_data shape: (id, type, instrument, params_json,
    account, ...). compute_signal_parity reads index [0] (sid) and the
    `_is_data_fresh_for_strategy` helper reads [2] (instrument)."""
    return (sid, "orb", instrument, "{}", "SimCT-Test")


def _pos_map_with(sid: int, n: int) -> dict:
    return {sid: [{"action": "Buy"}] * n}


# ────────────────────────────────────────────────────────────────────────
# HIGH 5: compute_signal_parity buckets + arithmetic
# ────────────────────────────────────────────────────────────────────────


def test_compute_signal_parity_buckets_all_three():
    """Single strategy: 5 emitted, 3 executed, 7 backtest signals →
        matched = 3
        emitted_but_not_executed = 5 - 3 = 2
        expected_but_not_emitted = 7 - 5 = 2

    Exercises ALL three buckets in one record. Critical for #312 because
    the V4.1.24 silent-suppression case showed up specifically when
    expected_but_not_emitted > 0 but emitted_but_not_executed == 0
    (i.e. the suppression happens BEFORE emission).
    """
    mod = load_post_market_audit_module()

    strats = [_strategy_tuple(101)]
    pos_map = _pos_map_with(101, 3)
    log_info = {
        "signal_emit_by_strategy": {101: 5},
        "suppression_gates_by_strategy": {},
    }

    # Mock the freshness probe so test is hermetic (no parquet fs access).
    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=strats,
            pos_map=pos_map,
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=True,
            bt_entry_counts={101: 7},
        )

    assert len(records) == 1
    r = records[0]
    assert r["matched"] == 3
    assert r["emitted_but_not_executed"] == 2
    assert r["expected_but_not_emitted"] == 2
    assert r["signals_emitted_today"] == 5
    assert r["signals_executed_today"] == 3
    assert r["backtest_signals_today"] == 7


def test_compute_signal_parity_bucket_clamped_at_zero():
    """When live executor restart carried a stale signal across the
    watermark, executed CAN exceed emitted. max(...,0) clamp must hold.
    Otherwise emitted_but_not_executed reports as a negative number and
    confuses the printed table.
    """
    mod = load_post_market_audit_module()

    strats = [_strategy_tuple(102)]
    pos_map = _pos_map_with(102, 5)  # 5 executed
    log_info = {
        "signal_emit_by_strategy": {102: 2},  # 2 emitted (rare but real)
        "suppression_gates_by_strategy": {},
    }

    with mock.patch.object(
        mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")
    ):
        records = mod.compute_signal_parity(
            strats=strats,
            pos_map=pos_map,
            log_info=log_info,
            bench_strategy_ids=set(),
            target_date=date(2026, 5, 19),
            run_backtests=False,
            bt_entry_counts=None,
        )

    r = records[0]
    assert r["emitted_but_not_executed"] == 0  # clamped, not negative
    assert r["expected_but_not_emitted"] == 0  # bt is None → 0


# ────────────────────────────────────────────────────────────────────────
# HIGH 6: HARD-alert gating via explainable-derivation
# ────────────────────────────────────────────────────────────────────────


def test_render_signal_parity_hard_finding_on_fresh_unemitted():
    """HARD alert path: expected_but_not_emitted >= 1, data_fresh=True,
    non-bench. Should produce ONE I_SUPPRESSION_DIVERGENCE finding with
    subkind=expected_but_not_emitted.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 200,
            "is_bench": False,
            "signals_emitted_today": 2,
            "signals_executed_today": 2,
            "backtest_signals_today": 5,
            "matched": 2,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 3,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert len(findings) == 1
    assert findings[0]["subkind"] == "expected_but_not_emitted"
    assert findings[0]["count"] == 3
    assert findings[0]["strategy_id"] == 200


def test_render_signal_parity_no_hard_when_data_stale():
    """When data_fresh is False (the legacy bool — tri-state 'stale' or
    'unknown' both collapse to False here), expected_but_not_emitted
    must NOT generate a Category I finding. Category G covers the data
    layer; a separate HARD alert would be a false-positive.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 201,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 0,
            "backtest_signals_today": 5,
            "matched": 0,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 5,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": False,
            "data_freshness": "stale",
            "data_fresh_reason": "BT_DATA_STALE:ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    # No expected_but_not_emitted finding — gate held.
    assert not any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    )


def test_render_signal_parity_bench_excluded():
    """Bench cohort (forward-test paper trades) must NEVER produce
    Category I findings, even when expected_but_not_emitted > 0.
    Per Forward-Test Pipeline F6 / Audit.md Step 2.5.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 999,
            "is_bench": True,
            "signals_emitted_today": 1,
            "signals_executed_today": 0,
            "backtest_signals_today": 4,
            "matched": 0,
            "emitted_but_not_executed": 1,
            "expected_but_not_emitted": 3,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert findings == [], "Bench strategy must not produce Category I findings"


# ────────────────────────────────────────────────────────────────────────
# Issue #384: execution cross-check suppresses the emission-counter artifact
# ────────────────────────────────────────────────────────────────────────


def test_render_signal_parity_suppresses_when_executed_near_backtest():
    """Issue #384 — false-positive Category I HARD alert.

    Real production signature: the `signals_emitted_today` counter reads 0
    (broken telemetry) but the strategy EXECUTED near its backtest count.
    This is sid 189 from the 2026-05-27 recurrence: emit=0, exec=7, BT=8.
    The fill is ground truth — the strategy demonstrably emitted and acted on
    its signals. The audit must NOT raise a Category I HARD alert; the only
    thing reading zero is the counter, not the trading path.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 189,
            "is_bench": False,
            "signals_emitted_today": 0,      # broken counter
            "signals_executed_today": 7,     # actual broker fills (ground truth)
            "backtest_signals_today": 8,     # within timing-drift band of 7
            "matched": 7,
            "emitted_but_not_executed": 0,   # max(0 - 7, 0) clamps to 0
            "expected_but_not_emitted": 8,   # max(8 - 0, 0) — the broken read
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    lines, findings = mod.render_signal_parity(records)
    assert not any(
        f["subkind"] == "expected_but_not_emitted" for f in findings
    ), "executed-near-backtest strategy must NOT raise Category I (counter artifact)"
    # And the suppression must be observable in the operator-facing output.
    assert any("#384 suppressed Category I" in ln for ln in lines)


def test_render_signal_parity_still_alerts_when_not_executed():
    """Issue #384 anti-criterion — the cross-check must NOT mask a REAL
    non-emission. BT signals exist, emitter read 0, AND the strategy executed
    nothing. This is the genuine V4.1.24 silent-suppression signature the
    HARD alert was built for, so the finding MUST still fire.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 190,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 0,     # nothing reached the broker
            "backtest_signals_today": 4,
            "matched": 0,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 4,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    expected = [
        f for f in findings if f["subkind"] == "expected_but_not_emitted"
    ]
    assert len(expected) == 1, "real non-emission (0 fills) must still raise Category I"
    assert expected[0]["strategy_id"] == 190
    assert expected[0]["count"] == 4


def test_render_signal_parity_still_alerts_when_execution_far_below_backtest():
    """Partial-execution boundary: BT=8 but only 1 fill reached the broker
    (sid 227 from the tracker had exec=1 vs BT=3 — within band — but a wider
    miss must still page). abs(8 - 1) = 7 > tolerance, so the strategy did
    NOT execute its signals and the alert MUST fire.
    """
    mod = load_post_market_audit_module()

    records = [
        {
            "strategy_id": 191,
            "is_bench": False,
            "signals_emitted_today": 0,
            "signals_executed_today": 1,     # far below backtest
            "backtest_signals_today": 8,
            "matched": 1,
            "emitted_but_not_executed": 0,
            "expected_but_not_emitted": 8,
            "suppression_gates_fired": {},
            "top_gate": None,
            "data_fresh": True,
            "data_freshness": "fresh",
            "data_fresh_reason": "ok",
            "explainable": False,
        }
    ]
    _lines, findings = mod.render_signal_parity(records)
    assert any(
        f["subkind"] == "expected_but_not_emitted" and f["strategy_id"] == 191
        for f in findings
    ), "execution far below backtest must still raise Category I"


# ────────────────────────────────────────────────────────────────────────
# HIGH 5: parse_executor_logs marker recognition
# ────────────────────────────────────────────────────────────────────────


_MARKER_FIXTURE = """\
2026-05-19 14:30:01,123 INFO src.live.executor signal_emit: strategy_id=10 instrument=ES.v.0 action=Buy
2026-05-19 14:31:02,456 INFO src.live.executor sl_bar_overlap_observed: strategy_id=10 instrument=ES.v.0 action=Buy bar=2026-05-19T14:31:00Z
2026-05-19 14:35:00,000 INFO src.live.executor bulenox_news_lockout_suppressed strategy_id=11 follower=BX-M103090052061 window=14:30-14:45
2026-05-19 14:40:00,000 INFO src.live.executor zero_quantity: strategy_id=12 contract_size=0.0 — skipping
2026-05-19 14:45:00,000 INFO src.live.executor failure_pause_activated: strategy_id=13 instrument=ES.v.0 failures=3 paused_until=2026-05-19T15:00:00Z
2026-05-19 14:50:00,000 INFO src.live.executor daily_loss_limit_unrealized_hit: strategy_id=14 unrealized=-500
2026-05-19 13:00:00,000 INFO src.live.executor startup_no_daily_loss_limit: strategy_ids=[15, 16, 17] — daily_loss_limit is NULL or ≤0, no DLL check will run
2026-05-19 14:55:00,000 DEBUG src.live.executor entry_price_estimate_failed: strategy_id=18 err=NoQuoteAvailable
"""


def test_parse_executor_logs_all_seven_real_markers(tmp_path, monkeypatch):
    """Fixture exercises every gate the audit knows about. After parse
    each marker should land in suppression_gates_by_strategy under the
    correct gate key. Regression guard against a phantom (e.g.
    entry_skipped) sneaking back in.
    """
    mod = load_post_market_audit_module()

    log_path = tmp_path / "live-executor.log"
    log_path.write_text(_MARKER_FIXTURE, encoding="utf-8")
    monkeypatch.setattr(
        mod.os.path, "expanduser",
        lambda p: str(log_path) if "live-executor.log" in p else p,
    )

    patterns = mod.parse_executor_logs("2026-05-19")
    gates = patterns["suppression_gates_by_strategy"]

    assert patterns["signal_emit_by_strategy"][10] == 1
    assert gates[10]["sl_bar_overlap"] == 1
    assert gates[11]["news_lockout"] == 1
    assert gates[12]["zero_quantity"] == 1
    assert gates[13]["failure_pause"] == 1
    assert gates[14]["daily_loss_limit"] == 1
    # startup_no_daily_loss_limit emits a strategy_ids=[a,b,c] list —
    # parser must distribute the count across all three IDs.
    assert gates[15]["startup_no_daily_loss_limit"] == 1
    assert gates[16]["startup_no_daily_loss_limit"] == 1
    assert gates[17]["startup_no_daily_loss_limit"] == 1
    assert gates[18]["entry_price_estimate_failed"] == 1


def test_parse_executor_logs_rejects_phantom_entry_skipped(tmp_path, monkeypatch):
    """A log line containing literal `entry_skipped` should NOT be
    routed to any gate bucket — the marker was removed in #315 BLOCKER 1.
    Regression test against the phantom re-appearing.
    """
    mod = load_post_market_audit_module()

    log_path = tmp_path / "live-executor.log"
    log_path.write_text(
        "2026-05-19 14:30:01 INFO src.live.executor entry_skipped: strategy_id=99 reason=fake\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        mod.os.path, "expanduser",
        lambda p: str(log_path) if "live-executor.log" in p else p,
    )

    patterns = mod.parse_executor_logs("2026-05-19")
    # 99 should NOT appear in any gate bucket — the line is unmatched.
    assert 99 not in patterns["suppression_gates_by_strategy"], (
        "entry_skipped marker is a phantom and should NEVER match"
    )


# ────────────────────────────────────────────────────────────────────────
# HIGH 7: send_hard_telegram_alert with stub transport
# ────────────────────────────────────────────────────────────────────────


class _StubResponse:
    def __init__(self, status: int, body: bytes = b"ok"):
        self.status = status
        self._body = body

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n > 0 else self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_send_hard_telegram_alert_refuses_placeholder_creds(monkeypatch, capsys):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "your_bot_token_here")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")

    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    def _fail_transport(*_a, **_kw):
        raise AssertionError("Transport must NOT be called on placeholder creds")

    result = mod.send_hard_telegram_alert(
        findings, date(2026, 5, 19), transport=_fail_transport
    )
    assert result is False
    err = capsys.readouterr().err
    assert "placeholder" in err.lower() or "your_" in err.lower()


def test_send_hard_telegram_alert_returns_true_on_http_200(monkeypatch):
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")

    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    def _ok_transport(_req, timeout=None):
        return _StubResponse(status=200, body=b"{}")

    result = mod.send_hard_telegram_alert(
        findings, date(2026, 5, 19), transport=_ok_transport
    )
    assert result is True


def test_send_hard_telegram_alert_returns_false_on_http_429(monkeypatch, capsys):
    """HTTP 429 (rate limit) is the canonical curl-silent failure
    (feedback_curl_silent_telegram_failure.md). Must surface as False,
    not be swallowed."""
    mod = load_post_market_audit_module()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real_bot_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")

    findings = [{"subkind": "expected_but_not_emitted", "strategy_id": 1,
                 "count": 1, "detail": "x"}]

    def _rate_limit(_req, timeout=None):
        return _StubResponse(status=429, body=b'{"description":"Too Many Requests"}')

    result = mod.send_hard_telegram_alert(
        findings, date(2026, 5, 19), transport=_rate_limit
    )
    assert result is False
    err = capsys.readouterr().err
    assert "429" in err


def test_send_hard_telegram_alert_no_findings_returns_false():
    """Empty findings list → no HARD alert due → return False.
    Caller distinguishes (returned False, due=False) from
    (returned False, due=True) via the `any(f.subkind==...)` check
    in main(), so this is operationally correct."""
    mod = load_post_market_audit_module()
    result = mod.send_hard_telegram_alert(
        [], date(2026, 5, 19), transport=lambda *a, **kw: None
    )
    assert result is False
