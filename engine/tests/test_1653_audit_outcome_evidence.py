"""Focused regressions for #1653 receipts, audit decisions, and isolation."""
from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from src.live.signal_evidence import (
    MAX_SOURCE_BARS,
    build_candidate_decision_evidence,
    build_source_window_receipt,
    build_strategy_snapshot,
    persist_candidate_decision_evidence,
    source_bars_from_dataframe,
)


def _load_targeted_audit():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "audit_live_vs_backtest", root / "scripts" / "audit_live_vs_backtest.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _load_post_market():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "post_market_audit", root / "scripts" / "post_market_audit.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _strategy():
    return {
        "id": 913, "strategy_name": "micro_scalp", "instrument_id": "GC.v.0",
        "account": "SimCT-Bulenox-2", "contract_size": 1,
    }


def _bars(count=40):
    return [
        {"timestamp": datetime(2026, 8, 26, 14, 0, tzinfo=timezone.utc) + timedelta(minutes=minute),
         "Open": 2350 + minute, "High": 2351 + minute, "Low": 2349 + minute,
         "Close": 2350.5 + minute, "Volume": 10 + minute}
        for minute in range(count)
    ]


def _receipt():
    return build_candidate_decision_evidence(
        live_strategy_id=913,
        candidate_time=datetime(2026, 8, 26, 14, 39, tzinfo=timezone.utc),
        action="Sell", reason="entry_short", source_bars=_bars(),
        strategy_parameters={"fast_ema": 9, "slow_ema": 33}, base_timeframe="1m",
    )


def test_discarded_zero_position_is_not_clean_no_trade():
    audit = _load_targeted_audit()
    report = audit.compare_trades(
        _strategy(), None, [], [{"status": "Discarded", "avg_fill_price": None}]
    )
    assert report["unverified_attempt_count"] == 1
    assert report["attempted_order_outcomes"] == ["attempted_confirmed_no_fill"]
    assert report["discrepancies"]
    assert not any("No trades in backtest or live" in note for note in report["notes"])


def test_fill_and_confirmed_flat_outcomes_remain_distinct():
    audit = _load_targeted_audit()
    assert audit.classify_attempted_order_outcomes([
        {"status": "Discarded", "avg_fill_price": 2350.5},
        {"status": "Discarded", "avg_fill_price": None},
    ]) == ["verified_broker_fill", "attempted_confirmed_no_fill"]


def test_unknown_outcome_is_not_clean_when_no_candidate_is_replayed():
    audit = _load_targeted_audit()
    report = audit.compare_trades(
        _strategy(), None, [], [{"status": "Unknown", "avg_fill_price": None}]
    )
    assert report["attempted_order_outcomes"] == ["attempted_unverified"]
    assert report["discrepancies"]


def test_post_market_outcome_evidence_is_degraded_not_clean():
    post_market = _load_post_market()
    unknown_at = datetime(2026, 8, 26, 14, 0)
    kind, detail = post_market.classify_order_outcome_evidence(913, {
        "order_outcome_unknown_events_by_strategy": {913: [(unknown_at, "ReadTimeout")]},
        "ct_fill_discarded_events_by_strategy": {913: [unknown_at]},
    })
    assert kind == "attempted_confirmed_no_fill"
    assert "confirmed flat/no-fill" in detail
    assert "G_EXECUTION_OUTCOME_DEGRADED" in post_market.NEEDS_REVIEW_CATS


def test_full_source_fingerprint_and_parameter_snapshot_are_deterministic_and_bounded():
    first, second = _receipt(), _receipt()
    assert first == second
    assert first["source_window"]["count"] == 40
    assert first["source_window"]["start"].endswith("Z")
    assert first["source_window"]["end"].endswith("Z")
    assert len(first["source_window"]["fingerprint"]) == 64
    assert len(first["strategy_snapshot"]["fingerprint"]) == 64
    assert len(first["source_bars"]) == min(first["source_window"]["count"], MAX_SOURCE_BARS)


def test_audit_reconstruction_uses_the_executor_raw_frame_shape():
    bars = _bars()
    frame = pd.DataFrame(
        [{key: value for key, value in bar.items() if key != "timestamp"} for bar in bars],
        index=pd.DatetimeIndex([bar["timestamp"] for bar in bars]),
    )
    executor_receipt = build_source_window_receipt(bars)
    audit_receipt = build_source_window_receipt(source_bars_from_dataframe(frame))

    assert audit_receipt == executor_receipt

    changed_frame = frame.copy()
    changed_frame.iloc[0, changed_frame.columns.get_loc("Close")] += 1
    assert (
        build_source_window_receipt(source_bars_from_dataframe(changed_frame))["fingerprint"]
        != executor_receipt["fingerprint"]
    )


def test_full_window_fingerprint_detects_change_before_bounded_tail():
    original = _bars(80)
    altered = [dict(bar) for bar in original]
    altered[0]["Close"] += 1  # outside the persisted 64-bar inspection tail
    receipt = build_candidate_decision_evidence(
        live_strategy_id=913, candidate_time=original[-1]["timestamp"], action="Sell",
        reason="entry_short", source_bars=original,
        strategy_parameters={"slow_ema": 33}, base_timeframe="1m",
    )
    assert len(receipt["source_bars"]) == MAX_SOURCE_BARS
    assert receipt["source_window"]["fingerprint"] != build_source_window_receipt(altered)["fingerprint"]


def test_evidence_persistence_exception_is_isolated(caplog):
    class BrokenSession:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def execute(self, *_args, **_kwargs):
            raise RuntimeError("migration missing")
        def commit(self):
            raise AssertionError("must not commit after execute failure")

    assert not persist_candidate_decision_evidence(lambda: BrokenSession(), _receipt())
    assert "candidate_decision_evidence_persist_failed" in caplog.text


@pytest.mark.parametrize("drifted_input", ("source", "parameters"))
def test_post_market_marks_input_drift_before_candidate_comparison(drifted_input):
    post_market = _load_post_market()
    receipt = _receipt()
    changed_window = dict(receipt["source_window"])
    changed_params = dict(receipt["strategy_snapshot"])
    if drifted_input == "source":
        changed_window["fingerprint"] = "f" * 64
    else:
        changed_params = build_strategy_snapshot(
            {"fast_ema": 10, "slow_ema": 33}, "1m"
        )
    status, detail = post_market.assess_candidate_decision_replay(
        [receipt], [{"time": receipt["candidate"]["candidate_time"], "action": "Sell"}],
        [{"source_window": changed_window, "strategy_snapshot": changed_params}],
    )
    assert status == "decision_input_drift"
    assert "reconstruction mismatch" in detail


def test_post_market_only_calls_replay_match_with_identical_inputs():
    post_market = _load_post_market()
    receipt = _receipt()
    stored_record = {
        **receipt,
        "candidate_time": receipt["candidate"]["candidate_time"],
        "action": receipt["candidate"]["action"],
    }
    status, _detail = post_market.assess_candidate_decision_replay(
        [stored_record],
        [{"time": receipt["candidate"]["candidate_time"], "action": "Sell"}],
        [{"source_window": receipt["source_window"], "strategy_snapshot": receipt["strategy_snapshot"]}],
    )
    assert status == "decision_replay_match"


def test_post_market_legacy_receipt_is_historical_reconstruction_gap():
    post_market = _load_post_market()
    status, _detail = post_market.assess_candidate_decision_replay(
        [{"candidate_time": datetime(2026, 8, 26, 14), "action": "Sell"}], [], [{}]
    )
    assert status == "historical_reconstruction_gap"


def _executor_module():
    pytest.importorskip("ib_async")
    from src.live import executor

    return executor


def _runtime_candidate(executor):
    newest = pd.Timestamp.now(tz="UTC").tz_localize(None).floor("min") - pd.Timedelta(minutes=1)
    index = pd.date_range(end=newest, periods=60, freq="min")
    frame = pd.DataFrame(
        {
            "Open": range(100, 160),
            "High": range(101, 161),
            "Low": range(99, 159),
            "Close": [value + 0.5 for value in range(100, 160)],
            "Volume": range(10, 70),
        },
        index=index,
    )
    signals = pd.DataFrame(
        {"entry_long": False, "entry_short": False},
        index=index,
    )
    candidate_time = index[-2]
    signals.loc[candidate_time, "entry_long"] = True

    class Feed:
        @staticmethod
        def is_ready(_instrument_id):
            return True

        @staticmethod
        def get_bars(_instrument_id, *, limit):
            assert limit >= len(frame)
            return frame

    module = SimpleNamespace(
        generate_signals=lambda data, _parameters: signals,
    )
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject.md_feed = Feed()
    subject._get_strategy_module = lambda _strategy_type_id: module
    strategy = SimpleNamespace(
        id=913,
        current_position=0,
        warmup_position=0,
        strategy_type_id="micro_scalp",
        instrument_id="GC.v.0",
        parameters={"base_timeframe": "1m", "sl_ticks": 0, "tp_ticks": 0},
        tick_size=0.1,
        _last_evaluated_bar_time=None,
        _last_entry_bar_time=None,
    )
    return subject, strategy, frame, candidate_time


def _zero_quantity_strategy():
    return SimpleNamespace(id=913, live_quantity=0, contract_size=0)


def test_generate_signal_attaches_receipt_from_exact_raw_frame():
    executor = _executor_module()
    subject, strategy, frame, candidate_time = _runtime_candidate(executor)

    signal = asyncio.run(subject.generate_signal(strategy))

    expected = build_candidate_decision_evidence(
        live_strategy_id=913,
        candidate_time=candidate_time,
        action="Buy",
        reason="entry_long (bars_ago=1)",
        source_bars=source_bars_from_dataframe(frame),
        strategy_parameters=dict(strategy.parameters),
        base_timeframe="1m",
    )
    assert signal == {
        "action": "Buy",
        "reason": "entry_long (bars_ago=1)",
        "_bar_time": candidate_time,
        "_candidate_decision_evidence": expected,
    }
    assert expected["candidate"]["candidate_time"] != expected["source_window"]["end"]


def test_generate_signal_evidence_build_failure_returns_normal_candidate(monkeypatch, caplog):
    executor = _executor_module()
    subject, strategy, _frame, candidate_time = _runtime_candidate(executor)
    monkeypatch.setattr(
        executor,
        "build_candidate_decision_evidence",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("receipt boom")),
    )

    signal = asyncio.run(subject.generate_signal(strategy))

    assert signal == {
        "action": "Buy",
        "reason": "entry_long (bars_ago=1)",
        "_bar_time": candidate_time,
    }
    assert "candidate_decision_evidence_build_failed" in caplog.text
    assert "strategy_id=913" in caplog.text
    assert "candidate_time=" in caplog.text
    assert "action=Buy" in caplog.text


def test_send_order_now_persists_prebuilt_receipt_before_other_gates(monkeypatch):
    executor = _executor_module()
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: False
    evidence = _receipt()
    signal = {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": evidence,
    }
    calls = []

    def persist(factory, candidate_evidence, *, logger):
        calls.append((factory, candidate_evidence, logger))
        return True

    monkeypatch.setattr(executor, "persist_candidate_decision_evidence", persist)

    asyncio.run(subject._send_order_now(_zero_quantity_strategy(), signal))

    assert calls == [(executor.candidate_evidence_session_factory, evidence, executor.log)]
    assert "_candidate_decision_evidence" not in signal


def test_send_order_now_isolates_unexpected_persistence_failure(monkeypatch, caplog):
    executor = _executor_module()
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: False
    signal = {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": _receipt(),
    }
    monkeypatch.setattr(
        executor,
        "persist_candidate_decision_evidence",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("session seam boom")),
    )

    asyncio.run(subject._send_order_now(_zero_quantity_strategy(), signal))

    assert "candidate_decision_evidence_persist_unexpected_failure" in caplog.text
    assert "zero_quantity" in caplog.text


def test_send_order_now_does_not_persist_cme_halt_refusal(monkeypatch):
    executor = _executor_module()
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: True
    evidence = _receipt()
    signal = {
        "action": "Sell",
        "reason": "entry_short",
        "_candidate_decision_evidence": evidence,
    }
    monkeypatch.setattr(
        executor,
        "persist_candidate_decision_evidence",
        lambda *_args, **_kwargs: pytest.fail("CME-halt refusal persisted evidence"),
    )

    asyncio.run(subject._send_order_now(_zero_quantity_strategy(), signal))

    assert signal["_candidate_decision_evidence"] is evidence


def test_send_order_now_logs_missing_source_frame(caplog):
    executor = _executor_module()
    subject = executor.StrategyExecutor.__new__(executor.StrategyExecutor)
    subject._in_cme_maintenance_halt = lambda: False

    asyncio.run(
        subject._send_order_now(
            _zero_quantity_strategy(),
            {"action": "Sell", "reason": "entry_short"},
        )
    )

    assert "candidate_decision_evidence_missing_source_frame" in caplog.text


def test_executor_integrates_evidence_without_runtime_method_or_feed_mutation():
    root = Path(__file__).resolve().parents[2]
    source = (root / "engine" / "src" / "live" / "executor.py").read_text()

    assert "StrategyExecutor.generate_signal =" not in source
    assert "StrategyExecutor._send_order_now =" not in source
    assert "self.md_feed.get_bars =" not in source
    assert "source_bars_from_dataframe(df)" in source
    assert 'candidate["_candidate_decision_evidence"]' in source
    assert "persist_candidate_decision_evidence(" in source
